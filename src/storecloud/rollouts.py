"""Software rollouts: one version brought to a set of freezers (docs/features/remote-software-installation.md).

Rollout state lives in memory (`Rollouts`), shared by the HTTP API and the background worker
of one app instance. `advance_rollouts` is one worker step: it asks the store API for each
freezer that is not finished yet and moves it on.

A freezer that the store refuses or that fails to install is tried again on a later step,
up to `MAX_ATTEMPTS` times; then it is `failed`, so a rollout cannot wait for it forever.
"""
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from storecloud.storeapi import StoreApi, StoreApiError

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
# A freezer that has not reached `installed` this long after its install was sent counts as failed.
INSTALL_TIMEOUT_SECONDS = 900.0

TERMINAL = ("installed", "failed")


class Conflict(Exception):
    """Another rollout is still running."""


@dataclass
class RolloutFreezer:
    freezer_id: str
    state: str = "pending"        # pending | sent | downloading | installing | installed | failed
    attempts: int = 0
    error: str | None = None
    sent_at: float | None = None


@dataclass
class Rollout:
    id: int
    version: str
    created_at: float
    state: str = "running"        # running | completed | failed
    finished_at: float | None = None
    freezers: list[RolloutFreezer] = field(default_factory=list)


class Rollouts:
    """The rollouts of this app instance. Safe to use from the API and the worker thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rollouts: list[Rollout] = []   # oldest first
        self._next_id = 1

    def start(self, version: str, freezer_ids: list[str], now: float) -> Rollout:
        with self._lock:
            if any(r.state == "running" for r in self._rollouts):
                raise Conflict("another rollout is running")
            rollout = Rollout(id=self._next_id, version=version, created_at=now,
                              freezers=[RolloutFreezer(fid) for fid in freezer_ids])
            self._next_id += 1
            self._rollouts.append(rollout)
            self._finish_if_done(rollout, now)
            return _copy(rollout)

    def get(self, rollout_id: int) -> Rollout | None:
        with self._lock:
            rollout = next((r for r in self._rollouts if r.id == rollout_id), None)
            return _copy(rollout) if rollout else None

    def all(self) -> list[Rollout]:
        """Newest first."""
        with self._lock:
            return [_copy(r) for r in reversed(self._rollouts)]

    def running(self) -> list[Rollout]:
        with self._lock:
            return [_copy(r) for r in self._rollouts if r.state == "running"]

    def update(self, rollout_id: int, freezer_id: str, now: float, **changes) -> None:
        """Changes one freezer of a rollout and completes the rollout when every freezer is done."""
        with self._lock:
            rollout = next(r for r in self._rollouts if r.id == rollout_id)
            freezer = next(f for f in rollout.freezers if f.freezer_id == freezer_id)
            for name, value in changes.items():
                setattr(freezer, name, value)
            self._finish_if_done(rollout, now)

    @staticmethod
    def _finish_if_done(rollout: Rollout, now: float) -> None:
        if rollout.state != "running" or any(f.state not in TERMINAL for f in rollout.freezers):
            return
        rollout.state = "completed" if all(f.state == "installed" for f in rollout.freezers) else "failed"
        rollout.finished_at = now


def _copy(rollout: Rollout) -> Rollout:
    return Rollout(id=rollout.id, version=rollout.version, created_at=rollout.created_at, state=rollout.state,
                   finished_at=rollout.finished_at,
                   freezers=[RolloutFreezer(**vars(f)) for f in rollout.freezers])


def advance_rollouts(api: StoreApi, rollouts: Rollouts, clock: Callable[[], float]) -> None:
    """One step: every freezer of every running rollout that is not finished moves on."""
    for rollout in rollouts.running():
        for freezer in rollout.freezers:
            if freezer.state in TERMINAL:
                continue
            try:
                _advance_freezer(api, rollouts, clock, rollout, freezer)
            except (StoreApiError, httpx.HTTPError) as error:
                log.warning("rollout %s, %s: %s", rollout.id, freezer.freezer_id, error)
                rollouts.update(rollout.id, freezer.freezer_id, clock(), error=str(error))


def _advance_freezer(api: StoreApi, rollouts: Rollouts, clock: Callable[[], float],
                     rollout: Rollout, freezer: RolloutFreezer) -> None:
    now = clock()
    fid, version = freezer.freezer_id, rollout.version

    if freezer.state == "pending":
        try:
            api.install(fid, version)
        except StoreApiError as error:
            if error.code == "already_installed":
                rollouts.update(rollout.id, fid, now, state="installed", error=None)
            elif error.code == "install_in_progress":   # busy with something else: try again later
                rollouts.update(rollout.id, fid, now, error=str(error))
            else:
                _attempt_failed(rollouts, rollout, freezer, now, str(error))
            return
        rollouts.update(rollout.id, fid, now, state="sent", sent_at=now, error=None)
        return

    state = api.freezer(fid)
    install = state.install
    if install is not None and install.version == version:
        if install.state == "installed":
            rollouts.update(rollout.id, fid, now, state="installed", error=None)
        elif install.state == "failed":
            _attempt_failed(rollouts, rollout, freezer, now, install.error or "install failed")
        elif freezer.sent_at is not None and now - freezer.sent_at > INSTALL_TIMEOUT_SECONDS:
            _attempt_failed(rollouts, rollout, freezer, now, "install did not finish in time")
        else:
            rollouts.update(rollout.id, fid, now, state=install.state)
        return
    if state.software_version == version:
        rollouts.update(rollout.id, fid, now, state="installed", error=None)
    elif freezer.sent_at is not None and now - freezer.sent_at > INSTALL_TIMEOUT_SECONDS:
        _attempt_failed(rollouts, rollout, freezer, now, "install did not finish in time")


def _attempt_failed(rollouts: Rollouts, rollout: Rollout, freezer: RolloutFreezer, now: float, error: str) -> None:
    attempts = freezer.attempts + 1
    state = "failed" if attempts >= MAX_ATTEMPTS else "pending"
    rollouts.update(rollout.id, freezer.freezer_id, now, state=state, attempts=attempts, error=error, sent_at=None)
