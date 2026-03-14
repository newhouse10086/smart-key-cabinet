from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import Body, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from shared.db import SQLiteDB
from shared.http import post_json
from shared.tasks import DEVICE_BIZ_FAILED, DEVICE_BIZ_SUCCESS, DEVICE_BIZ_UNKNOWN, STATUS_FAILED, STATUS_PENDING, STATUS_SUCCESS, TASK_FETCH_DEVICE_INFO, TASK_GRANT_USER, TASK_LOCK_LOCKER, TASK_OPEN_LOCK, TASK_REVOKE_USER, TASK_SEND_SID, TASK_SYNC_TIME
from shared.timeutils import iso_now, parse_iso, to_device_time, to_iso

BASE_DIR = Path(__file__).resolve().parent
DB = SQLiteDB(os.getenv("GATEWAY_DB_PATH", BASE_DIR / "gateway.db"))


class LocalConfigPayload(BaseModel):
    cloud_base_url: str = ""
    agent_code: str = "AGENT_001"
    site_code: str = "MAIN"


class LocalDevicePayload(BaseModel):
    device_code: str
    local_ip: str
    mac: str = ""
    sid: str = ""


def init_db() -> None:
    DB.execute_script(
        """
        CREATE TABLE IF NOT EXISTS gateway_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_code TEXT,
            site_code TEXT,
            cloud_base_url TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS managed_devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_code TEXT UNIQUE,
            device_name TEXT,
            local_ip TEXT,
            mac TEXT,
            sid TEXT,
            status TEXT,
            last_heartbeat_at TEXT,
            last_sync_time TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS task_exec_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            task_type TEXT,
            device_code TEXT,
            request_json TEXT,
            response_json TEXT,
            exec_status TEXT,
            retry_count INTEGER DEFAULT 0,
            started_at TEXT,
            finished_at TEXT,
            error_message TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS face_grants_local (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reservation_id TEXT,
            device_code TEXT,
            locker_no TEXT,
            teacher_no TEXT,
            teacher_name TEXT,
            device_user_no TEXT,
            grant_status TEXT,
            grant_start_at TEXT,
            grant_end_at TEXT,
            last_sync_result TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS device_callback_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            callback_type TEXT,
            device_code TEXT,
            raw_json TEXT,
            received_at TEXT
        );
        CREATE TABLE IF NOT EXISTS open_lock_records_local (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id TEXT,
            device_code TEXT,
            locker_no TEXT,
            user_no TEXT,
            operator_type INTEGER,
            open_type TEXT,
            record_source TEXT,
            record_time TEXT,
            synced_to_cloud INTEGER DEFAULT 0,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS outbox_cloud (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            outbox_type TEXT,
            related_id TEXT,
            payload_json TEXT,
            send_status TEXT,
            retry_count INTEGER DEFAULT 0,
            last_retry_at TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS gateway_sync_state (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cloud_event_cursor INTEGER DEFAULT 0,
            last_poll_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS cloud_event_inbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER UNIQUE,
            event_type TEXT,
            entity_id TEXT,
            payload_json TEXT,
            received_at TEXT
        );
        """
    )
    if not DB.query_one("SELECT * FROM gateway_config LIMIT 1"):
        DB.execute(
            "INSERT INTO gateway_config (agent_code, site_code, cloud_base_url, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("AGENT_001", "MAIN", os.getenv("CLOUD_BASE_URL", "http://127.0.0.1:8000"), iso_now(), iso_now()),
        )
    if not DB.query_one("SELECT * FROM gateway_sync_state LIMIT 1"):
        DB.execute(
            "INSERT INTO gateway_sync_state (cloud_event_cursor, last_poll_at, updated_at) VALUES (?, ?, ?)",
            (0, '', iso_now()),
        )


def get_config() -> dict:
    return DB.query_one("SELECT * FROM gateway_config LIMIT 1") or {}


def get_sync_state() -> dict:
    return DB.query_one("SELECT * FROM gateway_sync_state LIMIT 1") or {"cloud_event_cursor": 0}


def get_device(device_code: str) -> dict | None:
    if not str(device_code or "").strip():
        return None
    return DB.query_one("SELECT * FROM managed_devices WHERE device_code = ?", (device_code,))


def device_recently_online(device: dict, timeout_seconds: int = 20) -> bool:
    last_heartbeat = parse_iso(device.get("last_heartbeat_at", ""))
    now = parse_iso(iso_now())
    if not last_heartbeat or not now:
        return False
    return (now - last_heartbeat).total_seconds() <= timeout_seconds


def normalize_device_base(local_ip: str) -> str:
    value = (local_ip or "").strip().rstrip("/")
    if not value:
        raise ValueError("device local_ip missing")
    if not value.startswith(("http://", "https://")):
        value = "http://" + value
    parsed = urlsplit(value)
    scheme = parsed.scheme or "http"
    netloc = parsed.netloc or parsed.path
    if not netloc:
        raise ValueError("device local_ip invalid")
    if ":" not in netloc:
        netloc = f"{netloc}:{os.getenv('DEVICE_DEFAULT_PORT', '8091')}"
    return urlunsplit((scheme, netloc, "", "", "")).rstrip("/")


def register_with_cloud() -> dict:
    config = get_config()
    if not config.get("cloud_base_url"):
        return {"ok": False, "message": "cloud_base_url missing"}
    return post_json(
        config["cloud_base_url"].rstrip("/") + "/api/agent/register",
        {"agent_code": config["agent_code"], "site_code": config["site_code"], "version": "v1", "ip": "127.0.0.1", "hostname": os.getenv("COMPUTERNAME", "gateway")},
    )


def post_task_result(task_id: str, exec_status: str, result_code: str, result_msg: str, response_json: str = "") -> None:
    config = get_config()
    payload = {
        "agent_code": config.get("agent_code", "AGENT_001"),
        "exec_status": exec_status,
        "result_code": result_code,
        "result_msg": result_msg,
        "response_json": response_json,
    }
    try:
        post_json(config["cloud_base_url"].rstrip("/") + f"/api/agent/tasks/{task_id}/result", payload)
    except Exception:
        DB.execute(
            "INSERT INTO outbox_cloud (outbox_type, related_id, payload_json, send_status, created_at) VALUES (?, ?, ?, ?, ?)",
            ('TASK_RESULT', task_id, json.dumps(payload, ensure_ascii=False), STATUS_PENDING, iso_now()),
        )


def post_device_events(events: list[dict]) -> None:
    if not events:
        return
    config = get_config()
    if not config.get("cloud_base_url"):
        return
    try:
        post_json(
            config["cloud_base_url"].rstrip("/") + "/api/agent/device-events/batch",
            {"agent_code": config.get("agent_code", "AGENT_001"), "events": events},
        )
    except Exception:
        DB.execute(
            "INSERT INTO outbox_cloud (outbox_type, related_id, payload_json, send_status, created_at) VALUES (?, ?, ?, ?, ?)",
            ('DEVICE_EVENTS', '', json.dumps(events, ensure_ascii=False), STATUS_PENDING, iso_now()),
        )


def flush_outbox_to_cloud() -> None:
    config = get_config()
    rows = DB.query_all("SELECT * FROM outbox_cloud WHERE send_status = ? ORDER BY id LIMIT 50", (STATUS_PENDING,))
    for row in rows:
        try:
            if row["outbox_type"] == 'TASK_RESULT':
                post_json(config["cloud_base_url"].rstrip("/") + f"/api/agent/tasks/{row['related_id']}/result", json.loads(row["payload_json"] or "{}"))
            elif row["outbox_type"] == 'DEVICE_EVENTS':
                post_json(
                    config["cloud_base_url"].rstrip("/") + "/api/agent/device-events/batch",
                    {"agent_code": config.get("agent_code", "AGENT_001"), "events": json.loads(row["payload_json"] or "[]")},
                )
            else:
                continue
            DB.execute("DELETE FROM outbox_cloud WHERE id = ?", (row["id"],))
        except Exception:
            DB.execute("UPDATE outbox_cloud SET retry_count = retry_count + 1, last_retry_at = ? WHERE id = ?", (iso_now(), row["id"]))


def save_cloud_events(events: list[dict], next_cursor: int) -> None:
    for item in events:
        DB.execute(
            "INSERT OR IGNORE INTO cloud_event_inbox (event_id, event_type, entity_id, payload_json, received_at) VALUES (?, ?, ?, ?, ?)",
            (int(item.get("eventId", 0) or 0), item.get("eventType", ""), item.get("entityId", ""), json.dumps(item.get("payload", {}), ensure_ascii=False), iso_now()),
        )
    state = get_sync_state()
    DB.execute(
        "UPDATE gateway_sync_state SET cloud_event_cursor = ?, last_poll_at = ?, updated_at = ? WHERE id = ?",
        (next_cursor, iso_now(), iso_now(), state.get("id", 1)),
    )


def flush_records_to_cloud() -> None:
    config = get_config()
    rows = DB.query_all("SELECT * FROM open_lock_records_local WHERE synced_to_cloud = 0 ORDER BY id LIMIT 50")
    if not rows:
        return
    payload = {
        "agent_code": config.get("agent_code", "AGENT_001"),
        "records": [
            {
                "record_id": row["record_id"],
                "device_code": row["device_code"],
                "locker_no": row["locker_no"],
                "user_no": row["user_no"],
                "operator_type": row["operator_type"],
                "open_type": row["open_type"],
                "record_source": row["record_source"],
                "record_time": row["record_time"],
            }
            for row in rows
        ],
    }
    try:
        post_json(config["cloud_base_url"].rstrip("/") + "/api/agent/device-records/batch", payload)
        for row in rows:
            DB.execute("UPDATE open_lock_records_local SET synced_to_cloud = 1 WHERE id = ?", (row["id"],))
    except Exception:
        pass


def call_device(device: dict, path: str, payload: dict) -> dict:
    base = normalize_device_base(device.get("local_ip", ""))
    return post_json(base + path, payload)


def execute_task(task: dict) -> None:
    started_at = iso_now()
    device = get_device(task.get("device_code", ""))
    if not device:
        DB.execute(
            "INSERT INTO task_exec_log (task_id, task_type, device_code, request_json, response_json, exec_status, started_at, finished_at, error_message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task["task_id"], task["task_type"], task.get("device_code", ""), task.get("payload_json", "{}"), "", STATUS_FAILED, started_at, iso_now(), "device not found", iso_now()),
        )
        post_task_result(task["task_id"], STATUS_FAILED, DEVICE_BIZ_FAILED, "device not found")
        return
    if not device_recently_online(device):
        DB.execute(
            "INSERT INTO task_exec_log (task_id, task_type, device_code, request_json, response_json, exec_status, started_at, finished_at, error_message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task["task_id"], task["task_type"], task.get("device_code", ""), task.get("payload_json", "{}"), "", STATUS_PENDING, started_at, iso_now(), "device offline or heartbeat stale", iso_now()),
        )
        post_task_result(task["task_id"], STATUS_PENDING, DEVICE_BIZ_UNKNOWN, "device offline or heartbeat stale")
        return
    payload = json.loads(task.get("payload_json") or "{}")
    path = ""
    device_payload: dict[str, Any] = {}
    if task["task_type"] == TASK_OPEN_LOCK:
        path = "/cabinet/openLock"
        device_payload = {"lockNo": task["locker_no"]}
    elif task["task_type"] == TASK_SEND_SID:
        path = "/cabinet/sendSID"
        device_payload = {"SID": payload.get("SID", "")}
    elif task["task_type"] == TASK_FETCH_DEVICE_INFO:
        path = "/cabinet/getDeviceInfo"
        device_payload = {"SID": payload.get("SID", "")}
    elif task["task_type"] == TASK_SYNC_TIME:
        path = "/cabinet/synTime"
        device_payload = {"serviceTime": to_device_time(payload.get("serviceTime", iso_now()))}
    elif task["task_type"] == TASK_LOCK_LOCKER:
        path = "/cabinet/invalidLock"
        device_payload = {"lockNo": task["locker_no"], "state": int(payload.get("state", 0))}
    elif task["task_type"] == TASK_GRANT_USER:
        path = "/cabinet/addNormalUser"
        device_payload = {
            "id": abs(hash(payload.get("borrowerNo", ""))) % 1000000,
            "name": payload.get("borrowerName", payload.get("borrowerNo", "")),
            "no": payload.get("borrowerNo", ""),
            "faceImage": payload.get("faceImageBase64", ""),
            "userType": "0",
            "department": payload.get("department", ""),
            "lockNo": task["locker_no"],
            "updateTime": to_device_time(),
            "note": [],
        }
    elif task["task_type"] == TASK_REVOKE_USER:
        path = "/cabinet/deleteNormalUser"
        device_payload = {"userNo": payload.get("borrowerNo", ""), "lockNo": task["locker_no"]}
    else:
        DB.execute(
            "INSERT INTO task_exec_log (task_id, task_type, device_code, request_json, response_json, exec_status, started_at, finished_at, error_message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task["task_id"], task["task_type"], task.get("device_code", ""), task.get("payload_json", "{}"), "", STATUS_FAILED, started_at, iso_now(), "unsupported task type", iso_now()),
        )
        post_task_result(task["task_id"], STATUS_FAILED, DEVICE_BIZ_FAILED, "unsupported task type")
        return
    try:
        response = call_device(device, path, device_payload)
        biz_code = response.get("bizCode", DEVICE_BIZ_SUCCESS)
        exec_status = STATUS_SUCCESS if biz_code == DEVICE_BIZ_SUCCESS else STATUS_FAILED
        if task["task_type"] == TASK_GRANT_USER and exec_status == STATUS_SUCCESS:
            DB.execute(
                "INSERT INTO face_grants_local (reservation_id, device_code, locker_no, teacher_no, teacher_name, device_user_no, grant_status, grant_start_at, grant_end_at, last_sync_result, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task.get("reservation_id", ""), task["device_code"], task["locker_no"], payload.get("borrowerNo", ""), payload.get("borrowerName", ""), payload.get("borrowerNo", ""), 'ACTIVE', payload.get("startTime", ""), payload.get("endTime", ""), json.dumps(response, ensure_ascii=False), iso_now(), iso_now()),
            )
        if task["task_type"] == TASK_REVOKE_USER and exec_status == STATUS_SUCCESS:
            DB.execute("UPDATE face_grants_local SET grant_status = ?, updated_at = ? WHERE reservation_id = ?", ('REVOKED', iso_now(), task.get("reservation_id", "")))
        DB.execute(
            "INSERT INTO task_exec_log (task_id, task_type, device_code, request_json, response_json, exec_status, started_at, finished_at, error_message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task["task_id"], task["task_type"], task.get("device_code", ""), json.dumps(device_payload, ensure_ascii=False), json.dumps(response, ensure_ascii=False), exec_status, started_at, iso_now(), response.get("bizMsg", ""), iso_now()),
        )
        post_task_result(task["task_id"], exec_status, biz_code, response.get("bizMsg", ""), json.dumps(response, ensure_ascii=False))
    except Exception as exc:
        retryable_message = str(exc)
        DB.execute(
            "INSERT INTO task_exec_log (task_id, task_type, device_code, request_json, response_json, exec_status, started_at, finished_at, error_message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task["task_id"], task["task_type"], task.get("device_code", ""), json.dumps(device_payload, ensure_ascii=False), "", STATUS_PENDING, started_at, iso_now(), retryable_message, iso_now()),
        )
        post_task_result(task["task_id"], STATUS_PENDING, DEVICE_BIZ_UNKNOWN, retryable_message)


def pull_tasks(task_types: list[str]) -> list[dict]:
    config = get_config()
    if not config.get("cloud_base_url"):
        return []
    result = post_json(
        config["cloud_base_url"].rstrip("/") + "/api/agent/tasks/pull",
        {"agent_code": config["agent_code"], "site_code": config["site_code"], "capabilities": task_types, "task_types": task_types, "max_tasks": 10},
    )
    return result.get("items", [])


def sync_pull(task_types: list[str]) -> dict:
    config = get_config()
    if not config.get("cloud_base_url"):
        return {"events": [], "tasks": [], "nextCursor": get_sync_state().get("cloud_event_cursor", 0)}
    state = get_sync_state()
    result = post_json(
        config["cloud_base_url"].rstrip("/") + "/api/agent/sync/pull",
        {
            "agent_code": config["agent_code"],
            "site_code": config["site_code"],
            "cursor": int(state.get("cloud_event_cursor", 0) or 0),
            "task_types": task_types,
            "max_events": 100,
            "max_tasks": 50,
        },
    )
    save_cloud_events(result.get("events", []) or [], int(result.get("nextCursor", state.get("cloud_event_cursor", 0)) or 0))
    return result


def fetch_cloud_page(path: str, page_no: int) -> dict:
    config = get_config()
    if not config.get("cloud_base_url"):
        return {"bizContent": {}}
    return post_json(config["cloud_base_url"].rstrip("/") + path, {"pageNo": page_no})


async def heartbeat_loop() -> None:
    while True:
        try:
            config = get_config()
            if config.get("cloud_base_url"):
                post_json(
                    config["cloud_base_url"].rstrip("/") + "/api/agent/heartbeat",
                    {"agent_code": config["agent_code"], "status": "ONLINE", "managed_devices": DB.query_all("SELECT * FROM managed_devices"), "last_poll_time": iso_now()},
                )
        except Exception:
            pass
        await asyncio.sleep(10)


async def cloud_sync_loop() -> None:
    while True:
        try:
            result = sync_pull([TASK_OPEN_LOCK, TASK_GRANT_USER, TASK_REVOKE_USER, TASK_SEND_SID, TASK_FETCH_DEVICE_INFO, TASK_SYNC_TIME, TASK_LOCK_LOCKER])
            for task in result.get("tasks", []) or []:
                execute_task(task)
            flush_records_to_cloud()
            flush_outbox_to_cloud()
        except Exception:
            pass
        await asyncio.sleep(3)


app = FastAPI(title="Gateway")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.on_event("startup")
async def startup() -> None:
    init_db()
    app.state.heartbeat_task = asyncio.create_task(heartbeat_loop())
    app.state.cloud_sync_task = asyncio.create_task(cloud_sync_loop())


@app.on_event("shutdown")
async def shutdown() -> None:
    for name in ("heartbeat_task", "cloud_sync_task"):
        task = getattr(app.state, name, None)
        if task:
            task.cancel()


@app.get("/")
def root() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "pages" / "index.html")


@app.get("/health")
def health() -> dict:
    return {"ok": True, "now": iso_now()}


@app.post("/api/local/config")
def save_local_config(payload: LocalConfigPayload) -> dict:
    current = get_config()
    if current:
        DB.execute("UPDATE gateway_config SET agent_code = ?, site_code = ?, cloud_base_url = ?, updated_at = ? WHERE id = ?", (payload.agent_code, payload.site_code, payload.cloud_base_url, iso_now(), current["id"]))
    else:
        DB.execute("INSERT INTO gateway_config (agent_code, site_code, cloud_base_url, created_at, updated_at) VALUES (?, ?, ?, ?, ?)", (payload.agent_code, payload.site_code, payload.cloud_base_url, iso_now(), iso_now()))
    return {"ok": True, "item": get_config()}


@app.post("/api/local/devices")
def save_local_device(payload: LocalDevicePayload) -> dict:
    normalized_local_ip = normalize_device_base(payload.local_ip)
    DB.execute(
        "INSERT INTO managed_devices (device_code, device_name, local_ip, mac, sid, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(device_code) DO UPDATE SET local_ip=excluded.local_ip, mac=excluded.mac, sid=excluded.sid, updated_at=excluded.updated_at",
        (payload.device_code, payload.device_code, normalized_local_ip, payload.mac, payload.sid, 'ACTIVE', iso_now(), iso_now()),
    )
    return {"ok": True}


@app.get("/api/local/devices")
def list_local_devices() -> dict:
    return {"items": DB.query_all("SELECT * FROM managed_devices ORDER BY device_code")}


@app.get("/api/local/task-logs")
def list_task_logs() -> dict:
    return {"items": DB.query_all("SELECT * FROM task_exec_log ORDER BY created_at DESC LIMIT 200")}


@app.get("/api/local/cloud-events")
def list_cloud_events() -> dict:
    return {"items": DB.query_all("SELECT * FROM cloud_event_inbox ORDER BY event_id DESC LIMIT 200"), "syncState": get_sync_state()}


@app.post("/api/local/register-now")
def register_now() -> dict:
    return register_with_cloud()


@app.post("/api/local/pull-now")
def pull_now() -> dict:
    result = sync_pull([TASK_OPEN_LOCK, TASK_GRANT_USER, TASK_REVOKE_USER, TASK_SEND_SID, TASK_FETCH_DEVICE_INFO, TASK_SYNC_TIME, TASK_LOCK_LOCKER])
    tasks = result.get("tasks", []) or []
    for task in tasks:
        execute_task(task)
    flush_records_to_cloud()
    flush_outbox_to_cloud()
    return {"ok": True, "count": len(tasks), "eventCount": len(result.get("events", []) or []), "nextCursor": result.get("nextCursor", get_sync_state().get("cloud_event_cursor", 0))}


def response_success(msg: str, content: dict | None = None) -> dict:
    return {"bizCode": DEVICE_BIZ_SUCCESS, "bizMsg": msg, "returnTime": to_device_time(), "receiverTime": to_device_time(), "bizContent": content or {}}


@app.post("/cabinet/uploadDeviceInfo")
def upload_device_info(payload: dict = Body(...)) -> dict:
    device_code = payload.get("deviceName") or payload.get("device_code") or payload.get("mac") or "UNKNOWN"
    normalized_local_ip = normalize_device_base(payload.get("ip", ""))
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('uploadDeviceInfo', device_code, json.dumps(payload, ensure_ascii=False), iso_now()))
    DB.execute(
        "INSERT INTO managed_devices (device_code, device_name, local_ip, mac, sid, status, last_heartbeat_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(device_code) DO UPDATE SET local_ip=excluded.local_ip, mac=excluded.mac, status=excluded.status, last_heartbeat_at=excluded.last_heartbeat_at, updated_at=excluded.updated_at",
        (device_code, device_code, normalized_local_ip, payload.get("mac", ""), payload.get("SID", ""), 'ONLINE', iso_now(), iso_now(), iso_now()),
    )
    return response_success('/cabinet/uploadDeviceInfo success')


@app.post("/cabinet/heartbeat")
def heartbeat(payload: dict = Body(...)) -> dict:
    device_code = payload.get("deviceName") or payload.get("device_code") or payload.get("mac") or "UNKNOWN"
    normalized_local_ip = normalize_device_base(payload.get("ip", ""))
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('heartbeat', device_code, json.dumps(payload, ensure_ascii=False), iso_now()))
    DB.execute(
        "INSERT INTO managed_devices (device_code, device_name, local_ip, mac, sid, status, last_heartbeat_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(device_code) DO UPDATE SET device_name=excluded.device_name, local_ip=excluded.local_ip, mac=excluded.mac, sid=COALESCE(managed_devices.sid, excluded.sid), status=excluded.status, last_heartbeat_at=excluded.last_heartbeat_at, updated_at=excluded.updated_at",
        (device_code, payload.get("deviceName", device_code), normalized_local_ip, payload.get("mac", ""), payload.get("SID", ""), 'ONLINE', iso_now(), iso_now(), iso_now()),
    )
    return response_success('/cabinet/heartbeat success', {"timestamp": to_device_time(), "showInfo": ""})


@app.post("/cabinet/uploadRecord")
def upload_record(payload: dict = Body(...)) -> dict:
    device_code = payload.get("deviceName") or payload.get("device_code") or payload.get("mac") or "UNKNOWN"
    locker_no = payload.get("openLockNo") or payload.get("lockNo") or ""
    user_no = payload.get("userNo") or payload.get("user_no") or ""
    operator_type = int(payload.get("operatorType", payload.get("operator_type", 0)))
    record_id = str(payload.get("recordId") or payload.get("record_id") or f"rec_{os.urandom(4).hex()}")
    record_time = to_iso(payload.get("regTime") or payload.get("record_time") or iso_now())
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('uploadRecord', device_code, json.dumps(payload, ensure_ascii=False), iso_now()))
    exists = DB.query_one("SELECT id FROM open_lock_records_local WHERE record_id = ? LIMIT 1", (record_id,))
    if exists:
        return response_success('/cabinet/uploadRecord success')
    DB.execute(
        "INSERT INTO open_lock_records_local (record_id, device_code, locker_no, user_no, operator_type, open_type, record_source, record_time, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (record_id, device_code, locker_no, user_no, operator_type, str(payload.get("openType", "0")), 'DEVICE', record_time, iso_now()),
    )
    return response_success('/cabinet/uploadRecord success')


@app.post("/cabinet/syncAddManager")
def sync_add_manager(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('syncAddManager', payload.get('mac', ''), json.dumps(payload, ensure_ascii=False), iso_now()))
    post_device_events([{"event_type": "syncAddManager", "payload": payload}])
    return response_success('/cabinet/syncAddManager success')


@app.post("/cabinet/syncDeleteManager")
def sync_delete_manager(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('syncDeleteManager', payload.get('mac', ''), json.dumps(payload, ensure_ascii=False), iso_now()))
    post_device_events([{"event_type": "syncDeleteManager", "payload": payload}])
    return response_success('/cabinet/syncDeleteManager success')


@app.post("/cabinet/getAllManagers")
def get_all_managers(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('getAllManagers', payload.get('mac', ''), json.dumps(payload, ensure_ascii=False), iso_now()))
    page_no = int(payload.get('pageNo', 1) or 1)
    response = fetch_cloud_page('/api/agent/managers/list', page_no)
    content = response.get("bizContent") or {}
    return response_success('/cabinet/getAllManagers success', {"managerList": content.get("managerList", []), "pageCount": content.get("pageCount", 1)})


@app.post("/cabinet/syncAddNormalUser")
def sync_add_normal_user(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('syncAddNormalUser', payload.get('mac', ''), json.dumps(payload, ensure_ascii=False), iso_now()))
    post_device_events([{"event_type": "syncAddNormalUser", "payload": payload}])
    return response_success('/cabinet/syncAddNormalUser success')


@app.post("/cabinet/syncDeleteNormalUser")
def sync_delete_normal_user(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('syncDeleteNormalUser', payload.get('mac', ''), json.dumps(payload, ensure_ascii=False), iso_now()))
    post_device_events([{"event_type": "syncDeleteNormalUser", "payload": payload}])
    return response_success('/cabinet/syncDeleteNormalUser success')


@app.post("/cabinet/syncDeleteAllNormalUser")
def sync_delete_all_normal_user(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('syncDeleteAllNormalUser', payload.get('mac', ''), json.dumps(payload, ensure_ascii=False), iso_now()))
    post_device_events([{"event_type": "syncDeleteAllNormalUser", "payload": payload}])
    return response_success('/cabinet/syncDeleteAllNormalUser success')


@app.post("/cabinet/getAllNormalUsers")
def get_all_normal_users(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('getAllNormalUsers', payload.get('mac', ''), json.dumps(payload, ensure_ascii=False), iso_now()))
    page_no = int(payload.get('pageNo', 1) or 1)
    response = fetch_cloud_page('/api/agent/normal-users/list', page_no)
    content = response.get("bizContent") or {}
    return response_success('/cabinet/getAllNormalUsers success', {"userList": content.get("userList", []), "pageCount": content.get("pageCount", 1)})


@app.post("/cabinet/syncLockLock")
def sync_lock_lock(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_callback_log (callback_type, device_code, raw_json, received_at) VALUES (?, ?, ?, ?)", ('syncLockLock', payload.get('mac', ''), json.dumps(payload, ensure_ascii=False), iso_now()))
    post_device_events([{"event_type": "syncLockLock", "payload": payload}])
    return response_success('/cabinet/syncLockLock success')
