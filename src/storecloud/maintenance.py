"""Approval of maintenance requests from service technicians (docs/store-api.md).

A freezer forwards every request to this service. The request is approved only when its
technician pass verifies and the request itself is well formed and in range; otherwise it
is rejected. Every request is decided on its own: a bad one never stops the others.
"""
import hashlib
import logging
import math
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, NamedTuple

import jwt
from pydantic import ValidationError

from storecloud.db import Database, MaintenanceDecision
from storecloud.storeapi import MaintenanceRequest, PassKey, StoreApi, StoreApiError

log = logging.getLogger(__name__)

ALGORITHM = "EdDSA"
REQUIRED_CLAIMS = ("iss", "aud", "sub", "iat", "exp", "jti")
# Seconds a pass may be expired (or issued in the future) and still be accepted. Covers
# the small clock difference between the service desk and this service, and nothing more.
CLOCK_LEEWAY_SECONDS = 60
# The key is fetched again when a pass does not verify, at most this often, and at least
# this often in any case, so that a rotated key does not lock technicians out.
KEY_REFETCH_SECONDS = 60
KEY_MAX_AGE_SECONDS = 600
SUBJECT_MAX_LENGTH = 64
# Pass ids remembered for the reuse log; the oldest are forgotten beyond this.
JTI_MEMORY = 10_000

PASS_REJECTED = "technician pass not accepted"
CHECK_FAILED = "request could not be checked"
MALFORMED = "malformed request"


class Rejected(Exception):
    """The request must not be carried out; the message is the reason given to the store."""


class BadSignature(Rejected):
    """The pass does not verify with the key in use. The key may have been rotated."""


class Parameter(NamedTuple):
    name: str
    low: float
    high: float
    whole: bool   # the value must be a whole number


# action -> the one parameter it takes, with its allowed range (both ends inclusive)
ACTIONS: dict[str, Parameter] = {
    "set_setpoint": Parameter("setpoint_c", -30.0, -12.0, whole=False),
    "defrost": Parameter("duration_minutes", 5, 60, whole=True),
}


class PassChecker:
    """Checks technician passes (JSON Web Tokens issued by the service desk)."""

    def __init__(self, key: PassKey):
        self.key = key

    def claims(self, token: str) -> dict[str, Any]:
        """The verified claims. The algorithm, issuer and audience come from the key, never from the token."""
        if self.key.algorithm != ALGORITHM:
            raise Rejected(PASS_REJECTED)
        try:
            claims = jwt.decode(
                token, self.key.public_key_pem,
                algorithms=[self.key.algorithm],
                issuer=self.key.issuer,
                audience=self.key.audience,
                leeway=CLOCK_LEEWAY_SECONDS,
                options={"require": list(REQUIRED_CLAIMS)},
            )
        except jwt.InvalidSignatureError as error:
            raise BadSignature(PASS_REJECTED) from error
        except jwt.PyJWTError as error:
            raise Rejected(PASS_REJECTED) from error
        subject, jti = claims["sub"], claims["jti"]
        if not isinstance(subject, str) or not 1 <= len(subject) <= SUBJECT_MAX_LENGTH:
            raise Rejected("technician pass has no valid technician")
        if not isinstance(jti, str) or not jti:
            raise Rejected(PASS_REJECTED)
        return claims


def _number(value: Any, whole: bool) -> int | float:
    """A finite real number (a whole float becomes an int when `whole`), or Rejected."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise Rejected("parameter is not a number")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise Rejected("parameter is not a finite number")
        if whole:
            if not value.is_integer():
                raise Rejected("parameter must be a whole number")
            return int(value)
    return value


def check_action(request: MaintenanceRequest, freezer_ids: set[str]) -> None:
    """The request names a known freezer and action, and carries exactly the one parameter
    of that action, within its range."""
    if request.freezer_id not in freezer_ids:
        raise Rejected("unknown freezer")
    parameter = ACTIONS.get(request.action)
    if parameter is None:
        raise Rejected("unknown action")
    if set(request.params) != {parameter.name}:
        raise Rejected(f"{request.action} takes only {parameter.name}")
    value = _number(request.params[parameter.name], parameter.whole)
    if not parameter.low <= value <= parameter.high:
        raise Rejected(f"{parameter.name} is out of range for {request.action}")


def _text(item: dict[str, Any], key: str, limit: int) -> str:
    value = item.get(key)
    return value[:limit] if isinstance(value, str) else ""


class Approver:
    """Decides the pending maintenance requests of the store."""

    def __init__(self, api: StoreApi, db: Database, clock: Callable[[], float]):
        self.api, self.db, self.clock = api, db, clock
        self._checker: PassChecker | None = None
        self._key_fetched_at = float("-inf")
        self._seen_jti: OrderedDict[str, None] = OrderedDict()

    def checker(self) -> PassChecker:
        if self._checker is None or self.clock() - self._key_fetched_at > KEY_MAX_AGE_SECONDS:
            self._checker = PassChecker(self.api.technician_pass_key())
            self._key_fetched_at = self.clock()
        return self._checker

    def _claims(self, token: str) -> dict[str, Any]:
        try:
            claims = self.checker().claims(token)
        except BadSignature:
            if self.clock() - self._key_fetched_at < KEY_REFETCH_SECONDS:
                raise
            self._checker = None   # the key may have been rotated: fetch it once more
            claims = self.checker().claims(token)
        self._note_reuse(claims)
        return claims

    def _note_reuse(self, claims: dict[str, Any]) -> None:
        """Passes may be used for several requests, so a reuse is logged, not refused.
        Only a hash of the pass id is logged."""
        digest = hashlib.sha256(claims["jti"].encode()).hexdigest()[:16]
        if digest in self._seen_jti:
            log.info("technician pass of %s used again (jti %s)", claims["sub"], digest)
            self._seen_jti.move_to_end(digest)
        self._seen_jti[digest] = None
        while len(self._seen_jti) > JTI_MEMORY:
            self._seen_jti.popitem(last=False)

    def decide(self, item: Any, freezer_ids: set[str]) -> MaintenanceDecision | None:
        """The decision for one request as the store sent it. Never raises for a bad request:
        anything not proven valid is rejected. None when the item has no id to answer.
        A failure to fetch the key is raised, so that the request stays pending for the next pass."""
        request_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(request_id, str) or not request_id:
            log.warning("maintenance request without an id skipped")
            return None
        try:
            request = MaintenanceRequest.model_validate(item)
        except ValidationError:
            return self._decision(request_id, _text(item, "freezer_id", 64), _text(item, "action", 32), {},
                                  None, "reject", MALFORMED)
        technician, decision, reason = None, "reject", CHECK_FAILED
        try:
            technician = self._claims(request.technician_pass)["sub"]
            check_action(request, freezer_ids)
            decision, reason = "approve", None
        except Rejected as rejected:
            decision, reason = "reject", str(rejected)
        except StoreApiError:
            raise
        except Exception as error:  # noqa: BLE001 - one bad request must not stop the batch; the default is reject
            log.warning("request %s could not be checked: %s", request_id, type(error).__name__)
        return self._decision(request.id, request.freezer_id[:64], request.action[:32], request.params,
                              technician, decision, reason)

    def _decision(self, request_id: str, freezer_id: str, action: str, params: dict[str, Any],
                  technician: str | None, decision: str, reason: str | None) -> MaintenanceDecision:
        return MaintenanceDecision(
            request_id=request_id, freezer_id=freezer_id, action=action, params=params,
            technician=technician, decision=decision, reason=reason, decided_at=self.clock(),
        )

    def run_once(self) -> int:
        """Decides every pending request. Returns how many were decided."""
        items = self.api.maintenance_request_items("pending")
        if not items:
            return 0
        freezer_ids = {freezer.id for freezer in self.api.freezers()}
        decided = 0
        for item in items:
            request_id = item.get("id") if isinstance(item, dict) else None
            try:
                decision = self.decide(item, freezer_ids)
                if decision is None:
                    continue
                request_id = decision.request_id
                self.api.decide(decision.request_id, decision.decision, decision.reason)
                self.db.save_decision(decision)
            except StoreApiError as error:
                if error.code != "already_decided":   # expired or decided meanwhile: nothing to do
                    log.warning("maintenance request %s not decided: %s", request_id, error.code)
                continue
            except Exception as error:  # noqa: BLE001 - the rest of the batch must still be decided
                log.warning("maintenance request %s not decided: %s", request_id, type(error).__name__)
                continue
            log.info("maintenance request %s on %s: %s %s (technician %s)", decision.request_id,
                     decision.freezer_id, decision.decision, decision.reason or "", decision.technician)
            decided += 1
        return decided
