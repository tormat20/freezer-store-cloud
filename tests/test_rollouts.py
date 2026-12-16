"""Rollouts: the worker step and the in-memory rollout state, on the fake store and a controlled clock."""
import httpx
import pytest

from storecloud.fakestore.app import in_process_api
from storecloud.fakestore.world import FakeStore, Refused, Timings
from storecloud.rollouts import INSTALL_TIMEOUT_SECONDS, MAX_ATTEMPTS, Conflict, Rollouts, advance_rollouts
from storecloud.storeapi import StoreApi

TIMINGS = Timings(download=10, install=5, reading_interval=5)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(clock) -> FakeStore:
    return FakeStore(clock=clock, timings=TIMINGS)


@pytest.fixture
def api(store) -> StoreApi:
    return in_process_api(store)


@pytest.fixture
def rollouts() -> Rollouts:
    return Rollouts()


def step(api, rollouts, clock) -> None:
    advance_rollouts(api, rollouts, clock)


def states(rollouts: Rollouts, rollout_id: int = 1) -> dict[str, str]:
    return {f.freezer_id: f.state for f in rollouts.get(rollout_id).freezers}


def test_start_creates_a_running_rollout_with_pending_freezers(rollouts, clock):
    rollout = rollouts.start("2.0.0", ["frys-01", "frys-02"], clock())
    assert (rollout.id, rollout.version, rollout.state) == (1, "2.0.0", "running")
    assert states(rollouts) == {"frys-01": "pending", "frys-02": "pending"}


def test_only_one_rollout_runs_at_a_time(rollouts, clock):
    rollouts.start("2.0.0", ["frys-01"], clock())
    with pytest.raises(Conflict):
        rollouts.start("2.0.0", ["frys-02"], clock())


def test_a_freezer_moves_through_sent_downloading_installing_to_installed(api, store, rollouts, clock):
    rollouts.start("2.0.0", ["frys-01"], clock())
    step(api, rollouts, clock)
    assert states(rollouts) == {"frys-01": "sent"}
    assert store.freezer_state("frys-01").install.version == "2.0.0"

    clock.advance(1)
    step(api, rollouts, clock)
    assert states(rollouts) == {"frys-01": "downloading"}

    clock.advance(TIMINGS.download)
    step(api, rollouts, clock)
    assert states(rollouts) == {"frys-01": "installing"}

    clock.advance(TIMINGS.install)
    step(api, rollouts, clock)
    assert states(rollouts) == {"frys-01": "installed"}
    assert store.freezer_state("frys-01").software_version == "2.0.0"


def test_rollout_completes_when_every_freezer_is_installed(api, rollouts, clock):
    rollout = rollouts.start("2.0.0", ["frys-01", "frys-02"], clock())
    for _ in range(3):
        clock.advance(TIMINGS.download + TIMINGS.install)
        step(api, rollouts, clock)
    done = rollouts.get(rollout.id)
    assert done.state == "completed"
    assert done.finished_at is not None


def test_freezer_already_on_the_version_counts_as_installed(api, rollouts, clock):
    rollouts.start("1.4.2", ["frys-01"], clock())
    step(api, rollouts, clock)
    assert states(rollouts) == {"frys-01": "installed"}


def test_install_in_progress_is_retried_without_counting_as_an_attempt(api, store, rollouts, clock):
    store.start_install("frys-01", "2.0.0")   # someone else's install
    rollouts.start("2.0.0", ["frys-01"], clock())
    step(api, rollouts, clock)
    freezer = rollouts.get(1).freezers[0]
    assert (freezer.state, freezer.attempts) == ("pending", 0)
    assert "install_in_progress" in freezer.error


def test_refused_install_is_tried_again_and_then_fails_the_rollout(api, store, rollouts, clock, monkeypatch):
    def refuse(*args, **kwargs):
        raise Refused(404, "unknown_version", "nope")
    rollouts.start("2.0.0", ["frys-01"], clock())
    monkeypatch.setattr(store, "start_install", refuse)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        step(api, rollouts, clock)
        freezer = rollouts.get(1).freezers[0]
        assert freezer.attempts == attempt
    assert (freezer.state, rollouts.get(1).state) == ("failed", "failed")
    assert rollouts.get(1).finished_at == clock()


def test_failed_install_is_retried_on_the_freezer(api, store, rollouts, clock):
    rollouts.start("2.0.0", ["frys-01"], clock())
    step(api, rollouts, clock)
    store.freezers["frys-01"].install.state = "failed"
    store.freezers["frys-01"].install.error = "disk full"
    step(api, rollouts, clock)
    freezer = rollouts.get(1).freezers[0]
    assert (freezer.state, freezer.attempts, freezer.error) == ("pending", 1, "disk full")


def test_store_errors_do_not_stop_the_worker_and_are_retried(clock, rollouts):
    class Down:
        def install(self, *args):
            raise httpx.ConnectError("store unreachable")
    rollouts.start("2.0.0", ["frys-01"], clock())
    step(Down(), rollouts, clock)
    freezer = rollouts.get(1).freezers[0]
    assert (freezer.state, freezer.attempts) == ("pending", 0)
    assert "unreachable" in freezer.error


def test_a_stuck_install_times_out(store, rollouts, clock):
    """The freezer never leaves `downloading`: after the timeout the attempt counts as failed."""
    class Stuck:
        def install(self, freezer_id, version):
            return store.start_install(freezer_id, version)

        def freezer(self, freezer_id):
            state = store.freezer_state(freezer_id)
            state.install.state = "downloading"
            return state

    stuck = Stuck()
    rollouts.start("2.0.0", ["frys-01"], clock())
    step(stuck, rollouts, clock)
    clock.advance(INSTALL_TIMEOUT_SECONDS - 1)
    step(stuck, rollouts, clock)
    assert rollouts.get(1).freezers[0].attempts == 0
    clock.advance(2)
    step(stuck, rollouts, clock)
    freezer = rollouts.get(1).freezers[0]
    assert (freezer.attempts, freezer.error) == (1, "install did not finish in time")


def test_finished_rollouts_are_kept_newest_first(api, rollouts, clock):
    rollouts.start("2.0.0", ["frys-01"], clock())
    for _ in range(2):
        clock.advance(TIMINGS.download + TIMINGS.install)
        step(api, rollouts, clock)
    rollouts.start("2.0.0", ["frys-02"], clock())
    assert [r.id for r in rollouts.all()] == [2, 1]
    assert rollouts.get(1).state == "completed"
