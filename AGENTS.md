# Repository Guidelines

## Project Structure & Module Organization
This repository contains three FastAPI services and a shared utility package:

- `apps/cloud/`: public cloud service for reservations, approvals, reminders, exports, and admin/student/teacher pages.
- `apps/gateway/`: campus-side gateway that polls the cloud, translates tasks, and relays device events.
- `apps/sim_device/`: hardware simulator implementing the vendor `/cabinet/*` protocol.
- `shared/`: common helpers such as `db.py`, `http.py`, `tasks.py`, `timeutils.py`, and `csv_utils.py`.

Entrypoints live at the repo root as `run_cloud.py`, `run_gateway.py`, and `run_sim_device.py`. Protocol and business docs are kept in the root `spec_*.md` and `*_doc.md` files.

## Build, Test, and Development Commands
- `pip install -r requirements.txt`: install FastAPI, Uvicorn, dotenv, and SMS dependencies.
- `python run_cloud.py`: start the cloud service on `:8000`.
- `python run_gateway.py`: start the gateway on `:8092`.
- `python run_sim_device.py`: start the simulator on `:8091`.
- `python -m compileall apps shared`: quick syntax check before opening a PR.

Run all three services for end-to-end development; the gateway and simulator are required to validate task flow.

## Coding Style & Naming Conventions
Use 4-space indentation, type hints, and `snake_case` for functions, variables, and route helpers. Keep constants in `UPPER_CASE`. Follow existing patterns: each service keeps its FastAPI app and schema setup in `main.py`, while reusable logic belongs in `shared/`.

Use `shared/timeutils.py` for all timestamps and keep everything in `Asia/Shanghai`. For service-to-service HTTP, prefer `shared/http.py`. Do not rename or reshape vendor protocol fields such as `bizCode`, `lockNo`, or `SID`.

## Testing Guidelines
There is no automated test suite yet; validation is currently manual integration testing. Start all three services, then exercise the UI pages and sync flow across cloud, gateway, and simulator.

If you add automated tests, place them under a new top-level `tests/` directory, mirror the app structure, and use `test_<feature>.py` names.

## Commit & Pull Request Guidelines
This snapshot does not include `.git` history, so no repository-specific commit style can be inferred. Use short imperative messages with a scope prefix, for example `gateway: fix device callback retry`.

PRs should include: a short summary, affected services, config or schema changes, manual verification steps, and screenshots for `static/pages/` UI updates.

## Security & Configuration Tips
Keep secrets in `.env` and never commit real credentials or production SQLite data. Treat `api_to_device_doc.md` and `device_to_api_doc.md` as authoritative: preserve endpoint paths, field names, and device time format.
