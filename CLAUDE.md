# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Smart key cabinet management system (多媒体钥匙柜) for a university. Three FastAPI apps in a single repo manage reservation, face-recognition authorization, remote lock/unlock, and return reminders for keys stored in hardware cabinets.

## Running the Services

```bash
pip install -r requirements.txt

python run_cloud.py        # Cloud server on :8000
python run_gateway.py      # Local API gateway on :8092
python run_sim_device.py   # Device simulator on :8091
```

All three must be running for end-to-end testing. There is no test suite — validation is done through manual three-service integration testing.

## Architecture

Three-tier polling architecture where the cloud server cannot directly reach campus LAN devices:

```
User Browser → Cloud (:8000)    ← Gateway (:8092) polls every 3s →    Device (:8091)
                 │                        │                                │
           SQLite cloud.db          SQLite gateway.db              SQLite device_sim.db
```

- **Cloud** (`apps/cloud/main.py`): Public-facing server. Manages users, cabinets, reservations, approvals, task creation, reminders, and record keeping. Serves admin (`/`), student (`/student`), and teacher (`/teacher`) pages.
- **Gateway** (`apps/gateway/main.py`): Deployed on campus LAN. Polls cloud for tasks via `/api/agent/sync/pull`, translates them into device protocol calls, receives device callbacks, and relays results/records back to cloud. Has outbox pattern for retry on cloud unreachability.
- **Sim Device** (`apps/sim_device/main.py`): Simulates real hardware cabinet. Implements vendor protocol endpoints (`/cabinet/*`), auto-sends heartbeat to gateway, manages locker state and user face grants locally.
- **Shared** (`shared/`): `db.py` (SQLite wrapper), `http.py` (urllib POST helper), `tasks.py` (task type/status/role constants), `timeutils.py` (Asia/Shanghai timezone, ISO and device-format time), `csv_utils.py`.

### Communication Flow

1. Cloud creates tasks (PENDING) → Gateway pulls them → Cloud marks CLAIMED
2. Gateway translates task to vendor protocol call on device (e.g., `OPEN_LOCK` → `POST /cabinet/openLock`)
3. Device executes and returns vendor-format response (`bizCode`/`bizMsg`/`bizContent`)
4. Gateway reports result back to cloud → Cloud marks SUCCESS/FAILED
5. Device proactively sends heartbeat and upload records to gateway → Gateway relays to cloud

### Key Task Types (from `shared/tasks.py`)

`OPEN_LOCK`, `GRANT_USER`, `REVOKE_USER`, `SEND_SID`, `FETCH_DEVICE_INFO`, `SYNC_TIME`, `LOCK_LOCKER`, `FULL_SYNC_USERS`

### Background Loops

- Cloud: reminder scan loop (email/outbox)
- Gateway: heartbeat loop (10s), cloud sync loop (3s) — pulls tasks + events, executes, flushes records/outbox
- Sim Device: heartbeat loop (configurable, default 10s)

## Critical Constraints

### Vendor Protocol is Immutable

`api_to_device_doc.md` and `device_to_api_doc.md` define the real hardware protocol. These are the authoritative specification — code must conform to them, not the other way around.

**Do not change:**
- `/cabinet/*` endpoint paths
- Vendor field names or casing (e.g., `bizCode`, `lockNo`, `SID`, `deviceName`)
- Response envelope structure (`bizCode`/`bizMsg`/`returnTime`/`receiverTime`/`bizContent`)
- Device time format: `"%Y%m%d %H:%M:%S"` (defined in `shared/timeutils.py` as `DEVICE_FMT`)

**After modifying `apps/gateway/main.py` or `apps/sim_device/main.py`, verify all `/cabinet/*` endpoints still match the vendor docs.**

### Business Rules

- Same locker + same time slot allows multiple reservations; lock eligibility depends on whether the specific user has an active reservation
- Student reservations auto-approve; teacher reservations require admin approval
- Face grants (`GRANT_USER`) must not be sent before reservation `start_time`
- `REVOKE_USER` fires after reservation ends
- Device record write-back to reservations must match by time window, not just "most recent"
- Teachers/admins can remote-unlock without an active reservation; students cannot

## Environment Variables

| Variable | Default | Used by |
|---|---|---|
| `CLOUD_DB_PATH` | `apps/cloud/cloud.db` | Cloud |
| `GATEWAY_DB_PATH` | `apps/gateway/gateway.db` | Gateway |
| `SIM_DEVICE_DB_PATH` | `apps/sim_device/device_sim.db` | Sim Device |
| `SMTP_HOST/PORT/USER/PASS/FROM` | (unset = file outbox) | Cloud email |

## Code Conventions

- All times use `Asia/Shanghai` timezone. Use `shared/timeutils` helpers (`iso_now()`, `to_device_time()`, `parse_iso()`).
- Each app has its own `init_db()` with `CREATE TABLE IF NOT EXISTS` schema — no migrations framework.
- Frontend is plain HTML/CSS/JS served from `apps/*/static/pages/`. No build step.
- No auth framework — current login is prototype-only (user_no + phone/email match).
- HTTP between services uses `shared/http.post_json()` (stdlib urllib, no requests/httpx).

## Update Priority

1. Hardware protocol compatibility first
2. Business flow correctness second
3. UI/UX improvements third
4. Internal refactoring last
