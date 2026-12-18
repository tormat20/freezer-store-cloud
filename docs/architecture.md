# Architecture

## Parts

| Part | Role |
|---|---|
| Freezers | Ten freezers in the store. They measure temperature, install software and carry out maintenance. |
| Store API | The only way to reach the freezers (`docs/store-api.md`). Hosted elsewhere; not ours to change. |
| Store cloud (`storecloud`) | This service. Reads the freezers through the store API, keeps their history, decides maintenance requests, serves an HTTP API and a dashboard. |
| SQLite | Freezers, readings and maintenance decisions. |
| Fake store (`storecloud.fakestore`) | A stand-in for freezers and store API, for development and tests. |

The service only makes outgoing calls to the store API. Nothing calls the service
except its own users, so it can run on a laptop.

## Modules

| Module | Content |
|---|---|
| `config.py` | Settings from the environment. |
| `storeapi.py` | Data shapes of the store API and `StoreApi`, one method per call. |
| `db.py` | Tables and `Database`, the only code that touches SQLAlchemy sessions. |
| `sync.py` | Copies freezer states and new readings from the store API to the database. |
| `maintenance.py` | Decides pending maintenance requests: checks the technician pass and the request, one item at a time. See [Maintenance approval](#maintenance-approval). |
| `rollouts.py` | Software rollouts: `Rollouts` keeps them in memory and `advance_rollouts` is one worker step that moves each freezer on through `pending` → `sent` → `downloading` → `installing` → `installed` (or `failed`). |
| `app.py` | `create_app`, the HTTP API, the dashboard and `Worker`, the background loop. |
| `static/index.html` | The dashboard: one page that reads the HTTP API. |
| `fakestore/world.py` | `FakeStore`: the ten freezers and their behaviour. |
| `fakestore/app.py` | The store API served from a `FakeStore`; `in_process_api` for tests. |

## Flow

Every `POLL_INTERVAL_SECONDS` the `Worker` does one pass:

1. `sync_freezers`: fetch all freezer states and new readings before opening a
   write transaction. Commit them together so readers see a complete snapshot.
   If a fetch fails, the previous snapshot stays intact.
2. `Approver.run_once`: fetch the pending maintenance requests, decide each one,
   send the decision to the store API and record it.
3. `advance_rollouts`: move each freezer of the running rollout one step on (install
   sent, progress read from the store API). A refused or failed install is tried
   again on a later pass, up to `MAX_ATTEMPTS` (3) attempts, then the freezer is
   `failed`. An install sent more than `INSTALL_TIMEOUT_SECONDS` (900 s) ago without
   reaching `installed` counts as a failed attempt. A `running` rollout becomes
   `completed` when every freezer is `installed`, or `failed` when any freezer is `failed`.

A failed pass is logged and shown as `sync_error` in `GET /summary`; the next pass
tries again.

A freezer is **offline** when the store API says so or when its `last_seen` is more
than `OFFLINE_AFTER_SECONDS` old. It has an **alarm** when it is warmer than
`ALARM_ABOVE_C`; while it defrosts the limit is `DEFROST_ALARM_ABOVE_C`, because a
defrost warms it a little. Both are computed when the API is asked.

## HTTP API of the service

| Call | Returns |
|---|---|
| `GET /health` | `{"status": "ok"}` |
| `GET /freezers?status=online\|offline` | Freezers with status, temperature, setpoint, door, defrost, software version, alarm |
| `GET /freezers/{id}` | One freezer |
| `GET /freezers/{id}/readings?limit=` | Readings, newest first |
| `GET /summary` | Counts, software versions in use, time and error of the last pass |
| `GET /software` | Installable software, as listed by the store API |
| `POST /rollouts` | Starts a rollout of `{version, freezer_ids?}`: `201`, `404` version not installable, `422` unknown freezer, `409` another rollout running |
| `GET /rollouts` | Rollouts, newest first, with each freezer's state (in memory; empty after a restart) |
| `GET /rollouts/{id}` | One rollout |
| `GET /maintenance-requests?limit=` | Decided maintenance requests, newest first |
| `GET /` | Dashboard |

## Rollout view

The dashboard (`static/index.html`) has a Rollouts section. It has a form that starts a
rollout: pick a version from `GET /software` and one or more freezers (none selected
means the default set, which leaves out freezers already on the version). Below the
form, a table lists the rollouts from `GET /rollouts`, newest first. Selecting one shows
its detail: every freezer with its state and progress, from `GET /rollouts/{id}`. A
refused start (`409`, `422`, `404`) is shown in the form's error box.

## The fake store

`FakeStore` follows `docs/store-api.md`. Its state moves with a clock that is passed
in, so unit tests control time. Its freezers are well behaved: they are reachable and
an install command succeeds.

Hooks for tests: `enqueue_request` (a technician asks for maintenance) and
`mint_pass`.

## Maintenance approval

`Approver.run_once` fetches the pending requests as raw items, reads the freezer ids once,
then decides each item on its own. Each decision defaults to reject; approve is set only
after every check passes. A failing item (bad shape, unexpected error, store error) is
rejected or skipped and the rest of the batch is still decided.

Pass checks (`PassChecker`, PyJWT with explicit options): the algorithm, issuer and audience
come from the service desk key endpoint, never from the token. The signature is required,
`iss, aud, sub, iat, exp, jti` must all be present, `exp` and `iat` have `CLOCK_LEEWAY_SECONDS`
(60 s) of leeway, `sub` is a string of 1 to 64 characters. The key is cached for
`KEY_MAX_AGE_SECONDS` (600 s); a pass that fails its signature triggers one key refetch
at most every `KEY_REFETCH_SECONDS` (60 s), then is checked again. A pass `jti` seen
before is logged by subject and a hash of the id, and is still accepted; the memory of ids holds the last `JTI_MEMORY` (10 000) ids.

Request checks: the freezer is known, the action is `set_setpoint` (`setpoint_c`, -30.0 to
-12.0) or `defrost` (`duration_minutes`, whole number 5 to 60), and `params` holds exactly
that one key. Booleans, non-finite numbers and non-integer durations are rejected.

The store receives a short fixed reason (for example `technician pass not accepted`).
Details go to the service log, never the pass or its token.

## Design rules

- Only `storeapi.py` knows HTTP details of the store API; only `db.py` opens sessions.
- Logic takes its clock and its `StoreApi` as parameters, so tests need no network
  and no waiting.
- Background work starts in the lifespan of the app and stops with it.
- Keep freezer records, readings and maintenance decisions in the database so
  they survive a service restart.
- [Software rollouts](features/remote-software-installation.md#rollout-state) are
  the exception. Prefer in-memory state shared by the API and background worker
  within one app instance. No rollout tables or restart recovery are required.
- `create_app(settings, store_api=...)` is how the acceptance tests start the
  service; keep that signature.
- Timestamps are stored as Unix seconds in UTC and returned as ISO 8601.

## Limits

One process, no user accounts on the service itself, an unbounded readings table.
