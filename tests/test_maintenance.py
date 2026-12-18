"""Approval of maintenance requests: technician passes, the request itself, and the batch around it."""
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from storecloud import maintenance

REQUIRED = ["iss", "aud", "sub", "iat", "exp", "jti"]


def make_pass(store, drop=(), **claims):
    """A pass signed by the store's service desk, valid now, with `claims` overriding and `drop` removing claims."""
    now = int(time.time())
    payload = {"iss": "service-desk", "aud": store.id, "sub": "tech-0417", "iat": now - 30,
               "exp": now + 900, "jti": uuid.uuid4().hex} | claims
    for name in drop:
        payload.pop(name)
    return store.sign_pass(payload)


def raw_token(header: dict, payload: dict, signature: bytes = b"x") -> str:
    def part(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    return ".".join([part(json.dumps(header).encode()), part(json.dumps(payload).encode()), part(signature)])


def decision_of(client, request_id):
    return next(d for d in client.get("/maintenance-requests").json() if d["request_id"] == request_id)


def rejected_reason(client, request_id):
    decision = decision_of(client, request_id)
    assert decision["decision"] == "reject"
    return decision["reason"]


# -- existing behaviour -----------------------------------------------------------------------

def test_request_with_a_good_pass_is_approved_and_carried_out(worker, client, store):
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0})
    worker.run_once()
    assert store.maintenance_requests("approved")[0].id == request.id
    assert store.freezers["frys-01"].setpoint_c == -21.0
    (decision,) = client.get("/maintenance-requests").json()
    assert (decision["request_id"], decision["decision"], decision["technician"], decision["reason"]) == (
        request.id, "approve", "tech-0417", None)


def test_defrost_request_is_approved(worker, store):
    store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert store.freezer_state("frys-02").defrosting is True


def test_pass_signed_by_someone_else_is_rejected(worker, client, store):
    forged = jwt.encode({"iss": "service-desk", "aud": store.id, "sub": "tech-0001", "exp": int(store.clock()) + 900},
                        Ed25519PrivateKey.generate(), algorithm="EdDSA")
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=forged)
    worker.run_once()
    assert store.maintenance_requests("rejected") and store.freezers["frys-01"].setpoint_c == -18.0
    (decision,) = client.get("/maintenance-requests").json()
    assert decision["decision"] == "reject" and "pass" in decision["reason"]


def test_pass_from_another_issuer_or_garbage_is_rejected(worker, store):
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=store.mint_pass(iss="x"))
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass="not-a-pass")
    worker.run_once()
    assert len(store.maintenance_requests("rejected")) == 2


def test_malformed_request_is_rejected(worker, store):
    store.enqueue_request("frys-01", "open_door", {})
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": "cold"})
    store.enqueue_request("frys-01", "defrost", {})
    worker.run_once()
    assert len(store.maintenance_requests("rejected")) == 3


def test_each_request_is_decided_once(worker, client, store):
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    worker.run_once()
    assert len(client.get("/maintenance-requests").json()) == 1


# -- 1: unsigned passes ------------------------------------------------------------------------

def test_unsigned_pass_rejected(worker, client, store):
    token = raw_token({"alg": "none"}, {"iss": "service-desk", "aud": store.id, "sub": "tech-0417",
                                        "iat": int(time.time()) - 30, "exp": int(time.time()) + 900,
                                        "jti": "x"}, b"")
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert rejected_reason(client, request.id)
    assert store.freezers["frys-01"].setpoint_c == -18.0


# -- 2: algorithm is pinned -------------------------------------------------------------------

def test_hs256_pass_signed_with_public_key_rejected(worker, client, store):
    """Key confusion: the public key PEM used as an HMAC secret."""
    secret = store.pass_key().public_key_pem.encode()
    signing_input = raw_token({"alg": "HS256"}, {"iss": "service-desk", "aud": store.id, "sub": "tech-0417",
                              "iat": int(time.time()) - 30, "exp": int(time.time()) + 900, "jti": "x"},
                              b"").rsplit(".", 1)[0]
    mac = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    token = f"{signing_input}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert rejected_reason(client, request.id)
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_pass_with_other_alg_header_rejected(worker, client, store):
    payload = {"iss": "service-desk", "aud": store.id, "sub": "tech-0417",
               "iat": int(time.time()) - 30, "exp": int(time.time()) + 900, "jti": "x"}
    token = raw_token({"alg": "ES256"}, payload, b"garbage")
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=token)
    worker.run_once()
    assert rejected_reason(client, request.id)


# -- 3: expiry and issue time with leeway -----------------------------------------------------

def test_expired_pass_rejected(worker, client, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, exp=int(time.time()) - 300))
    worker.run_once()
    assert rejected_reason(client, request.id)


def test_pass_expired_within_leeway_accepted(worker, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, exp=int(time.time()) - 10))
    worker.run_once()
    assert store.maintenance_requests("approved")[0].id == request.id


def test_pass_expired_exactly_at_leeway_edge_accepted(worker, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, exp=int(time.time()) - 59))
    worker.run_once()
    assert store.maintenance_requests("approved")[0].id == request.id


def test_pass_expired_beyond_leeway_rejected(worker, client, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, exp=int(time.time()) - 61))
    worker.run_once()
    assert rejected_reason(client, request.id)


def test_future_iat_beyond_leeway_rejected(worker, client, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, iat=int(time.time()) + 120))
    worker.run_once()
    assert rejected_reason(client, request.id)


def test_future_iat_within_leeway_accepted(worker, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, iat=int(time.time()) + 10))
    worker.run_once()
    assert store.maintenance_requests("approved")[0].id == request.id


# -- 4: audience is the store ------------------------------------------------------------------

def test_pass_for_other_store_rejected(worker, client, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, aud="ica-other"))
    worker.run_once()
    assert rejected_reason(client, request.id)


def test_pass_without_aud_rejected(worker, client, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, drop=["aud"]))
    worker.run_once()
    assert rejected_reason(client, request.id)


# -- 5: request values ------------------------------------------------------------------------

@pytest.mark.parametrize("value", [500, -90, -30.1, -11.9, 1e308, float("nan"), float("inf"), float("-inf"),
                                   True, "cold", None, [-20]])
def test_setpoint_out_of_range_or_wrong_type_rejected(worker, client, store, value):
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": value})
    worker.run_once()
    assert rejected_reason(client, request.id)
    assert store.freezers["frys-01"].setpoint_c == -18.0


@pytest.mark.parametrize("value", [0, 4, 61, 100000, -5, 20.5, float("nan"), float("inf"), True, "20", None])
def test_defrost_out_of_range_or_wrong_type_rejected(worker, client, store, value):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": value})
    worker.run_once()
    assert rejected_reason(client, request.id)
    assert store.freezer_state("frys-01").defrosting is False


@pytest.mark.parametrize("params", [{"setpoint_c": -20.0, "extra": 1}, {},
                                    {"setpoint_c": -20.0, "duration_minutes": 5}])
def test_set_setpoint_with_extra_or_missing_params_rejected(worker, client, store, params):
    request = store.enqueue_request("frys-01", "set_setpoint", params)
    worker.run_once()
    assert rejected_reason(client, request.id)


def test_setpoint_boundaries_accepted(worker, store):
    low = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -30.0})
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -30.0
    high = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -12.0})
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -12.0
    assert {r.id for r in store.maintenance_requests("approved")} == {low.id, high.id}


def test_defrost_boundaries_accepted(worker, store):
    short = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 5})
    long = store.enqueue_request("frys-02", "defrost", {"duration_minutes": 60})
    worker.run_once()
    assert {r.id for r in store.maintenance_requests("approved")} == {short.id, long.id}
    assert store.freezer_state("frys-01").defrosting and store.freezer_state("frys-02").defrosting


def test_whole_float_defrost_accepted(worker, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20.0})
    worker.run_once()
    assert store.maintenance_requests("approved")[0].id == request.id


# -- 6: required claims, subject --------------------------------------------------------------

@pytest.mark.parametrize("claim", REQUIRED)
def test_pass_missing_claim_rejected(worker, client, store, claim):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, drop=[claim]))
    worker.run_once()
    assert rejected_reason(client, request.id)


def test_sub_not_string_rejected(worker, client, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, sub=1234))
    worker.run_once()
    assert rejected_reason(client, request.id)


@pytest.mark.parametrize("sub", ["", "x" * 65])
def test_sub_empty_or_too_long_rejected(worker, client, store, sub):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20},
                                    technician_pass=make_pass(store, sub=sub))
    worker.run_once()
    assert rejected_reason(client, request.id)


# -- 7: jti reuse is accepted and logged by subject and hashed jti ----------------------------

def test_same_pass_two_requests_both_approved(worker, store, caplog):
    token = make_pass(store, jti="pass-one")
    first = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    second = store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20}, technician_pass=token)
    with caplog.at_level(logging.INFO, logger="storecloud.maintenance"):
        worker.run_once()
    assert {r.id for r in store.maintenance_requests("approved")} == {first.id, second.id}
    assert "pass-one" not in caplog.text
    assert "tech-0417" in caplog.text


def test_pass_id_memory_is_bounded(store, api, clock, monkeypatch):
    """Reuse is only logged, so the memory of pass ids has a cap and does not grow with traffic."""
    monkeypatch.setattr(maintenance, "JTI_MEMORY", 5)
    approver = maintenance.Approver(api, None, clock)
    for number in range(12):
        approver._claims(make_pass(store, jti=f"pass-{number}"))
    assert len(approver._seen_jti) == 5


# -- 8: a bad item never stops the batch -------------------------------------------------------

def test_params_not_object_does_not_block_batch(worker, store, api, monkeypatch):
    """A malformed item the store sent is answered with a rejection; the good one is still approved."""
    good = store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20})
    malformed = {"id": "mr-bad", "freezer_id": "frys-01", "action": "defrost", "params": "x",
                 "pass": "p", "status": "pending", "created_at": "2026-01-01T00:00:00Z",
                 "expires_at": "2026-01-01T00:01:00Z"}
    decided = []
    real_decide = api.decide
    real_items = api.maintenance_request_items
    monkeypatch.setattr(api, "maintenance_request_items", lambda status=None: [malformed, *real_items(status)])
    monkeypatch.setattr(api, "decide", lambda rid, dec, reason=None: (decided.append((rid, dec, reason)),
                                                                     real_decide(rid, dec, reason))[1]
                        if rid != "mr-bad" else decided.append((rid, dec, reason)))
    worker.run_once()
    assert store.maintenance_requests("approved")[0].id == good.id
    assert decided[0] == ("mr-bad", "reject", "malformed request")


def test_batch_good_and_bad_good_approved(worker, store):
    good_one = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0})
    store.enqueue_request("frys-02", "set_setpoint", {"setpoint_c": 500})
    store.enqueue_request("frys-03", "defrost", {"duration_minutes": 20}, technician_pass="garbage")
    good_two = store.enqueue_request("frys-04", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert {r.id for r in store.maintenance_requests("approved")} == {good_one.id, good_two.id}
    assert len(store.maintenance_requests("rejected")) == 2


def test_unexpected_exception_rejects_item_and_continues(worker, client, store, monkeypatch):
    real_check = maintenance.check_action

    def broken_for_one(request, *args):
        if request.freezer_id == "frys-01":
            raise RuntimeError("internal detail")
        return real_check(request, *args)

    monkeypatch.setattr(maintenance, "check_action", broken_for_one)
    broken = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    good = store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert store.maintenance_requests("approved")[0].id == good.id
    assert rejected_reason(client, broken.id) == "request could not be checked"


def test_default_is_reject_on_unexpected_error(worker, client, store, monkeypatch):
    def explode(request, *args):
        raise RuntimeError("boom")

    monkeypatch.setattr(maintenance, "check_action", explode)
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0})
    worker.run_once()
    assert store.maintenance_requests("approved") == []
    assert rejected_reason(client, request.id)
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_decide_error_does_not_stop_other_requests(worker, store, api, monkeypatch):
    real_decide = api.decide
    first = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    second = store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20})

    def fail_first(request_id, decision, reason=None):
        if request_id == first.id:
            raise RuntimeError("store unreachable")
        return real_decide(request_id, decision, reason)

    monkeypatch.setattr(api, "decide", fail_first)
    worker.run_once()
    assert [r.id for r in store.maintenance_requests("approved")] == [second.id]
    assert store.maintenance_requests("pending")[0].id == first.id


def test_unknown_freezer_rejected(worker, client, store):
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    store.requests[-1].freezer_id = "frys-99"
    worker.run_once()
    assert rejected_reason(client, request.id)


# -- 9: key rotation --------------------------------------------------------------------------

def approve_one(worker, store) -> None:
    """Approves one good request, so that the key is fetched and cached."""
    store.enqueue_request("frys-03", "defrost", {"duration_minutes": 20})
    worker.run_once()


def test_key_rotation_refetches(worker, store, clock):
    approve_one(worker, store)   # the key is now cached with the old key
    assert len(store.maintenance_requests("approved")) == 1
    store.rotate_pass_key()
    clock.advance(maintenance.KEY_REFETCH_SECONDS + 1)
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert store.maintenance_requests("approved")[-1].id == request.id


def test_rotation_within_refetch_limit_still_rejected(worker, client, store, clock):
    """Within KEY_REFETCH_SECONDS of the last fetch the key is not fetched again: a pass signed with
    the new key is rejected until the limit has passed, then accepted."""
    approve_one(worker, store)
    store.rotate_pass_key()
    clock.advance(maintenance.KEY_REFETCH_SECONDS - 10)
    early = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert rejected_reason(client, early.id)
    clock.advance(20)
    late = store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert store.maintenance_requests("approved")[-1].id == late.id


def test_bad_signature_refetch_still_rejects(worker, client, store, clock):
    approve_one(worker, store)   # cached key
    clock.advance(maintenance.KEY_REFETCH_SECONDS + 1)
    forged = jwt.encode({"iss": "service-desk", "aud": store.id, "sub": "tech-0001",
                         "iat": int(time.time()) - 30, "exp": int(time.time()) + 900, "jti": "x"},
                        Ed25519PrivateKey.generate(), algorithm="EdDSA")
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=forged)
    worker.run_once()
    assert rejected_reason(client, request.id)


def test_key_with_other_algorithm_is_rejected(store, api, clock, monkeypatch):
    """The key endpoint must name EdDSA; any other algorithm rejects every pass."""
    real_key = api.technician_pass_key
    monkeypatch.setattr(api, "technician_pass_key",
                        lambda: real_key().model_copy(update={"algorithm": "HS256"}))
    checker = maintenance.Approver(api, None, clock).checker()
    with pytest.raises(maintenance.Rejected):
        checker.claims(store.mint_pass())


# -- 12: fixed reasons, no token in the store or the log --------------------------------------

def test_reason_does_not_contain_token(worker, client, store):
    token = make_pass(store, aud="ica-other")
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=token)
    worker.run_once()
    reason = rejected_reason(client, request.id)
    assert token not in reason and len(reason) < 200
