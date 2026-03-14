from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from shared.db import SQLiteDB
from shared.http import post_json
from shared.tasks import DEVICE_BIZ_FAILED, DEVICE_BIZ_SUCCESS
from shared.timeutils import iso_now, to_device_time

BASE_DIR = Path(__file__).resolve().parent
DB = SQLiteDB(os.getenv("SIM_DEVICE_DB_PATH", BASE_DIR / "device_sim.db"))


def init_db() -> None:
    DB.execute_script(
        """
        CREATE TABLE IF NOT EXISTS device_profile (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_code TEXT,
            device_name TEXT,
            device_model TEXT,
            device_version TEXT,
            device_version_code INTEGER,
            ip TEXT,
            mac TEXT,
            sid TEXT,
            cabinet_use_type INTEGER,
            verify_mode INTEGER,
            total_lock_num INTEGER,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS locker_state (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lock_no TEXT UNIQUE,
            lock_state TEXT,
            assigned_user_no TEXT,
            is_locked INTEGER,
            last_open_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS device_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            user_no TEXT UNIQUE,
            user_name TEXT,
            user_type TEXT,
            department TEXT,
            face_image_base64 TEXT,
            lock_no_raw TEXT,
            card_no TEXT,
            finger_index TEXT,
            open_password TEXT,
            update_time_raw TEXT,
            is_active INTEGER,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS open_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id TEXT,
            user_no TEXT,
            lock_no TEXT,
            operator_type INTEGER,
            open_type TEXT,
            record_source TEXT,
            reg_image_base64 TEXT,
            reg_time TEXT,
            uploaded_to_api INTEGER DEFAULT 0,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS sim_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            api_base_url TEXT,
            auto_heartbeat_enabled INTEGER DEFAULT 1,
            heartbeat_interval_seconds INTEGER DEFAULT 10,
            auto_upload_device_info_enabled INTEGER DEFAULT 0,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS device_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT,
            payload_json TEXT,
            created_at TEXT
        );
        """
    )
    if not DB.query_one("SELECT * FROM device_profile LIMIT 1"):
        DB.execute(
            "INSERT INTO device_profile (device_code, device_name, device_model, device_version, device_version_code, ip, mac, sid, cabinet_use_type, verify_mode, total_lock_num, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ('CABINET_DEMO_01', 'CABINET_DEMO_01', 'sim_normal_907', 'v1.0.0', 1, os.getenv("DEVICE_LOCAL_IP", "127.0.0.1"), '52:8E:56:F9:79:91', '', 1, 0, 12, iso_now(), iso_now()),
        )
    if not DB.query_one("SELECT * FROM sim_config LIMIT 1"):
        DB.execute("INSERT INTO sim_config (api_base_url, auto_heartbeat_enabled, heartbeat_interval_seconds, auto_upload_device_info_enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)", (os.getenv("GATEWAY_BASE_URL", "http://127.0.0.1:8092"), 1, 10, 1, iso_now(), iso_now()))
    for index in range(1, 13):
        lock_no = f"{index:02d}"
        DB.execute("INSERT OR IGNORE INTO locker_state (lock_no, lock_state, assigned_user_no, is_locked, updated_at) VALUES (?, ?, ?, ?, ?)", (lock_no, '1', '', 0, iso_now()))


def profile() -> dict:
    return DB.query_one("SELECT * FROM device_profile LIMIT 1") or {}


def config() -> dict:
    return DB.query_one("SELECT * FROM sim_config LIMIT 1") or {}


def device_response(msg: str, content: dict | None = None, ok: bool = True) -> dict:
    return {
        "bizCode": DEVICE_BIZ_SUCCESS if ok else DEVICE_BIZ_FAILED,
        "bizMsg": msg,
        "returnTime": to_device_time(),
        "receiverTime": to_device_time(),
        "bizContent": content or {},
    }


def upload_device_info() -> dict:
    cfg = config()
    if not cfg.get("api_base_url"):
        raise RuntimeError("api_base_url missing")
    p = profile()
    payload = {
        "deviceName": p["device_name"],
        "deviceModel": p["device_model"],
        "deviceVersion": p["device_version"],
        "deviceCode": p["device_version_code"],
        "ip": p["ip"],
        "mac": p["mac"],
        "gear": 1,
        "baseLockNum": 12,
        "totalLockNum": p["total_lock_num"],
        "enableLockNum": len([x for x in DB.query_all("SELECT * FROM locker_state") if not x['assigned_user_no'] and not x['is_locked']]),
        "lockType": 1,
        "cabinetUseType": p["cabinet_use_type"],
        "halfGet": 0,
        "verifyMode": p["verify_mode"],
        "SID": p["sid"],
    }
    return post_json(cfg["api_base_url"].rstrip('/') + '/cabinet/uploadDeviceInfo', payload)


def send_heartbeat() -> dict:
    cfg = config()
    if not cfg.get("api_base_url"):
        raise RuntimeError("api_base_url missing")
    p = profile()
    lockers = DB.query_all("SELECT * FROM locker_state ORDER BY lock_no")
    payload = {
        "SID": p["sid"],
        "deviceName": p["device_name"],
        "deviceModel": p["device_model"],
        "deviceVersion": p["device_version"],
        "deviceCode": p["device_version_code"],
        "ip": p["ip"],
        "mac": p["mac"],
        "freeLockNumber": len([x for x in lockers if not x['assigned_user_no'] and not x['is_locked']]),
        "takenLockNumber": len([x for x in lockers if x['assigned_user_no']]),
        "disperseList": [
            {
                "lockNo": item["lock_no"],
                "no": item["assigned_user_no"],
                "lockState": '2' if item['is_locked'] else ('0' if item['assigned_user_no'] else '1'),
                "disperseTime": to_device_time(),
            }
            for item in lockers
        ],
    }
    result = post_json(cfg["api_base_url"].rstrip('/') + '/cabinet/heartbeat', payload)
    if (result or {}).get("bizCode") == DEVICE_BIZ_SUCCESS:
        flush_pending_records()
    return result


def upload_record(record: dict) -> dict | None:
    cfg = config()
    if not cfg.get("api_base_url"):
        return None
    p = profile()
    payload = {
        "recordId": record["record_id"],
        "openLockNo": record["lock_no"],
        "regImage": record.get("reg_image_base64", ""),
        "SID": p["sid"],
        "mac": p["mac"],
        "operatorType": record["operator_type"],
        "userNo": record["user_no"],
        "openType": record["open_type"],
        "deviceName": p["device_name"],
        "regTime": to_device_time(record["reg_time"]),
    }
    return post_json(cfg["api_base_url"].rstrip('/') + '/cabinet/uploadRecord', payload)


def flush_pending_records() -> int:
    rows = DB.query_all("SELECT * FROM open_records WHERE uploaded_to_api = 0 ORDER BY id LIMIT 50")
    count = 0
    for row in rows:
        try:
            result = upload_record(
                {
                    "record_id": row.get("record_id", ""),
                    "user_no": row.get("user_no", ""),
                    "lock_no": row.get("lock_no", ""),
                    "operator_type": int(row.get("operator_type", 0)),
                    "open_type": row.get("open_type", "0"),
                    "record_source": row.get("record_source", "DEVICE"),
                    "reg_time": row.get("reg_time", iso_now()),
                    "reg_image_base64": row.get("reg_image_base64", ""),
                }
            )
            if (result or {}).get("bizCode") == DEVICE_BIZ_SUCCESS:
                DB.execute("UPDATE open_records SET uploaded_to_api = 1 WHERE id = ?", (row["id"],))
                count += 1
        except Exception:
            pass
    return count


def user_has_lock(user_row: dict, lock_no: str) -> bool:
    return lock_no in (user_row.get("lock_no_raw") or '').split('-')


def locker_users(locker_row: dict) -> list[str]:
    return [item for item in str(locker_row.get("assigned_user_no", "") or '').split(',') if item]


def save_locker_users(lock_no: str, users: list[str]) -> None:
    ordered: list[str] = []
    for item in users:
        if item and item not in ordered:
            ordered.append(item)
    DB.execute("UPDATE locker_state SET assigned_user_no = ?, updated_at = ? WHERE lock_no = ?", (','.join(ordered), iso_now(), lock_no))


def fetch_all_users(path: str, list_key: str) -> list[dict]:
    cfg = config()
    p = profile()
    page_no = 1
    result: list[dict] = []
    while True:
        response = post_json(
            cfg["api_base_url"].rstrip('/') + path,
            {"deviceName": p["device_name"], "mac": p["mac"], "pageNo": page_no},
        )
        content = response.get("bizContent") or {}
        result.extend(content.get(list_key, []))
        page_count = int(content.get("pageCount", 1) or 1)
        if page_no >= page_count:
            break
        page_no += 1
    return result


def replace_users(users: list[dict], user_type: str) -> None:
    DB.execute("DELETE FROM device_users WHERE user_type = ?", (user_type,))
    if user_type == '0':
        DB.execute("UPDATE locker_state SET assigned_user_no = '', updated_at = ?", (iso_now(),))
    for item in users:
        DB.execute(
            "INSERT INTO device_users (user_id, user_no, user_name, user_type, department, face_image_base64, lock_no_raw, card_no, finger_index, open_password, update_time_raw, is_active, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (item.get("id", 0), item.get("no", ""), item.get("name", ""), item.get("userType", user_type), item.get("department", ""), item.get("faceImage", ""), item.get("lockNo", ""), item.get("cardNo", ""), item.get("fingerIndex", ""), item.get("openPassword", ""), item.get("updateTime", to_device_time()), 1, iso_now(), iso_now()),
        )
        if user_type == '0':
            for lock_no in [value for value in (item.get("lockNo", "") or '').split('-') if value]:
                locker = DB.query_one("SELECT * FROM locker_state WHERE lock_no = ?", (lock_no,)) or {}
                current_users = locker_users(locker)
                current_users.append(item.get("no", ""))
                save_locker_users(lock_no, current_users)


async def heartbeat_loop() -> None:
    while True:
        try:
            cfg = config()
            if int(cfg.get("auto_upload_device_info_enabled", 0)):
                try:
                    upload_device_info()
                except Exception:
                    pass
            if int(cfg.get("auto_heartbeat_enabled", 0)):
                send_heartbeat()
        except Exception:
            pass
        cfg = config()
        await asyncio.sleep(int(cfg.get("heartbeat_interval_seconds", 10) or 10))


app = FastAPI(title="Sim Device")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.on_event("startup")
async def startup() -> None:
    init_db()
    try:
        upload_device_info()
    except Exception:
        pass
    app.state.heartbeat_task = asyncio.create_task(heartbeat_loop())


@app.on_event("shutdown")
async def shutdown() -> None:
    task = getattr(app.state, "heartbeat_task", None)
    if task:
        task.cancel()


@app.get("/")
def root() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "pages" / "index.html")


@app.get("/health")
def health() -> dict:
    return {"ok": True, "now": iso_now()}


@app.post("/cabinet/getDeviceInfo")
def get_device_info(payload: dict = Body(default={})) -> dict:
    p = profile()
    return device_response('/cabinet/getDeviceInfo success', {
        "deviceName": p["device_name"],
        "deviceModel": p["device_model"],
        "deviceVersion": p["device_version"],
        "deviceCode": p["device_version_code"],
        "ip": p["ip"],
        "mac": p["mac"],
        "totalLockNum": p["total_lock_num"],
        "cabinetUseType": p["cabinet_use_type"],
        "verifyMode": p["verify_mode"],
        "SID": p["sid"],
    })


@app.post("/cabinet/synTime")
def syn_time(payload: dict = Body(...)) -> dict:
    return device_response('/cabinet/synTime success', {"serviceTime": payload.get("serviceTime", to_device_time())})


@app.post("/cabinet/openLock")
def open_lock(payload: dict = Body(...)) -> dict:
    lock_no = payload.get("lockNo", "")
    locker = DB.query_one("SELECT * FROM locker_state WHERE lock_no = ?", (lock_no,))
    if not locker:
        return device_response('/cabinet/openLock locker missing', ok=False)
    if int(locker.get("is_locked", 0)):
        return device_response('/cabinet/openLock locker locked', ok=False)
    DB.execute("UPDATE locker_state SET last_open_at = ?, updated_at = ? WHERE lock_no = ?", (iso_now(), iso_now(), lock_no))
    record_id = f"rec_{uuid.uuid4().hex[:10]}"
    record = {
        "record_id": record_id,
        "user_no": (locker_users(locker)[0] if locker_users(locker) else "REMOTE"),
        "lock_no": lock_no,
        "operator_type": 2,
        "open_type": 'remote',
        "record_source": 'REMOTE_COMMAND',
        "reg_time": iso_now(),
        "reg_image_base64": '',
    }
    DB.execute(
        "INSERT INTO open_records (record_id, user_no, lock_no, operator_type, open_type, record_source, reg_time, uploaded_to_api, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (record["record_id"], record["user_no"], record["lock_no"], record["operator_type"], record["open_type"], record["record_source"], record["reg_time"], 0, iso_now()),
    )
    return device_response('/cabinet/openLock success')


@app.post("/cabinet/clearLocks")
def clear_locks(payload: dict = Body(default={})) -> dict:
    DB.execute("UPDATE locker_state SET assigned_user_no = '', lock_state = '1', updated_at = ?", (iso_now(),))
    return device_response('/cabinet/clearLocks success')


@app.post("/cabinet/invalidLock")
def invalid_lock(payload: dict = Body(...)) -> dict:
    lock_no = payload.get("lockNo", "")
    state = int(payload.get("state", 0))
    locker = DB.query_one("SELECT * FROM locker_state WHERE lock_no = ?", (lock_no,))
    if not locker:
        return device_response('/cabinet/invalidLock locker missing', ok=False)
    if state == 0 and locker.get("assigned_user_no"):
        return device_response('/cabinet/invalidLock occupied locker cannot lock', ok=False)
    DB.execute("UPDATE locker_state SET is_locked = ?, updated_at = ? WHERE lock_no = ?", (1 if state == 0 else 0, iso_now(), lock_no))
    return device_response('/cabinet/invalidLock success')


@app.post("/cabinet/addManager")
def add_manager(payload: dict = Body(...)) -> dict:
    DB.execute(
        "INSERT INTO device_users (user_id, user_no, user_name, user_type, department, face_image_base64, lock_no_raw, update_time_raw, is_active, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_no) DO UPDATE SET user_name=excluded.user_name, user_type=excluded.user_type, department=excluded.department, face_image_base64=excluded.face_image_base64, lock_no_raw=excluded.lock_no_raw, update_time_raw=excluded.update_time_raw, updated_at=excluded.updated_at",
        (payload.get("id", 0), payload.get("no", ""), payload.get("name", ""), '1', payload.get("department", ""), payload.get("faceImage", ""), payload.get("lockNo", ""), payload.get("updateTime", to_device_time()), 1, iso_now(), iso_now()),
    )
    return device_response('/cabinet/addManager success')


@app.post("/cabinet/deleteManager")
def delete_manager(payload: dict = Body(...)) -> dict:
    manager_no = payload.get("managerNo", "")
    DB.execute("DELETE FROM device_users WHERE user_no = ? AND user_type = '1'", (manager_no,))
    return device_response('/cabinet/deleteManager success')


@app.post("/cabinet/updateManagers")
def update_managers(payload: dict = Body(default={})) -> dict:
    users = fetch_all_users('/cabinet/getAllManagers', 'managerList')
    replace_users(users, '1')
    return device_response('/cabinet/updateManagers success')


@app.post("/cabinet/addNormalUser")
def add_normal_user(payload: dict = Body(...)) -> dict:
    user_no = payload.get("no", "")
    lock_no_raw = payload.get("lockNo", "")
    if not user_no:
        return device_response('/cabinet/addNormalUser user missing', ok=False)
    DB.execute(
        "INSERT INTO device_users (user_id, user_no, user_name, user_type, department, face_image_base64, lock_no_raw, card_no, finger_index, open_password, update_time_raw, is_active, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_no) DO UPDATE SET user_name=excluded.user_name, user_type=excluded.user_type, department=excluded.department, face_image_base64=excluded.face_image_base64, lock_no_raw=excluded.lock_no_raw, card_no=excluded.card_no, finger_index=excluded.finger_index, open_password=excluded.open_password, update_time_raw=excluded.update_time_raw, is_active=excluded.is_active, updated_at=excluded.updated_at",
        (payload.get("id", 0), user_no, payload.get("name", ""), payload.get("userType", '0'), payload.get("department", ""), payload.get("faceImage", ""), lock_no_raw, payload.get("cardNo", ""), payload.get("fingerIndex", ""), payload.get("openPassword", ""), payload.get("updateTime", to_device_time()), 1, iso_now(), iso_now()),
    )
    for lock_no in [item for item in lock_no_raw.split('-') if item]:
        locker = DB.query_one("SELECT * FROM locker_state WHERE lock_no = ?", (lock_no,)) or {}
        current_users = locker_users(locker)
        current_users.append(user_no)
        save_locker_users(lock_no, current_users)
    return device_response('/cabinet/addNormalUser success')


@app.post("/cabinet/deleteNormalUser")
def delete_normal_user(payload: dict = Body(...)) -> dict:
    user_no = payload.get("userNo", "")
    lock_no_raw = payload.get("lockNo", "")
    user = DB.query_one("SELECT * FROM device_users WHERE user_no = ?", (user_no,))
    if not user:
        return device_response('/cabinet/deleteNormalUser user missing', ok=False)
    if not lock_no_raw:
        for lock_no in [item for item in (user.get("lock_no_raw") or '').split('-') if item]:
            locker = DB.query_one("SELECT * FROM locker_state WHERE lock_no = ?", (lock_no,)) or {}
            remaining_users = [item for item in locker_users(locker) if item != user_no]
            save_locker_users(lock_no, remaining_users)
        DB.execute("DELETE FROM device_users WHERE user_no = ?", (user_no,))
    else:
        remaining = [item for item in (user.get("lock_no_raw") or '').split('-') if item and item not in lock_no_raw.split('-')]
        for lock_no in lock_no_raw.split('-'):
            if lock_no:
                locker = DB.query_one("SELECT * FROM locker_state WHERE lock_no = ?", (lock_no,)) or {}
                remaining_users = [item for item in locker_users(locker) if item != user_no]
                save_locker_users(lock_no, remaining_users)
        if remaining:
            DB.execute("UPDATE device_users SET lock_no_raw = ?, updated_at = ? WHERE user_no = ?", ('-'.join(remaining), iso_now(), user_no))
        else:
            DB.execute("DELETE FROM device_users WHERE user_no = ?", (user_no,))
    return device_response('/cabinet/deleteNormalUser success')


@app.post("/cabinet/updateNormalUsers")
def update_normal_users(payload: dict = Body(default={})) -> dict:
    users = fetch_all_users('/cabinet/getAllNormalUsers', 'userList')
    replace_users(users, '0')
    return device_response('/cabinet/updateNormalUsers success')


@app.post("/cabinet/reboot")
def reboot(payload: dict = Body(default={})) -> dict:
    return device_response('/cabinet/reboot success')


@app.post("/cabinet/recovery")
def recovery(payload: dict = Body(default={})) -> dict:
    DB.execute("DELETE FROM device_users")
    DB.execute("DELETE FROM open_records")
    DB.execute("UPDATE locker_state SET assigned_user_no = '', is_locked = 0, updated_at = ?", (iso_now(),))
    DB.execute("UPDATE device_profile SET sid = ?, updated_at = ?", ('', iso_now()))
    DB.execute("INSERT INTO device_events (event_type, payload_json, created_at) VALUES (?, ?, ?)", ('recovery', '{}', iso_now()))
    return device_response('/cabinet/recovery success')


@app.post("/cabinet/update")
def update(payload: dict = Body(default={})) -> dict:
    if not payload.get("version") or not payload.get("uploadUrl"):
        return device_response('/cabinet/update parameter missing', ok=False)
    DB.execute(
        "INSERT INTO device_events (event_type, payload_json, created_at) VALUES (?, ?, ?)",
        ('update', str({"version": payload.get("version", ""), "uploadUrl": payload.get("uploadUrl", "")}), iso_now()),
    )
    return device_response('/cabinet/update success')


@app.post("/cabinet/sendSID")
def send_sid(payload: dict = Body(...)) -> dict:
    DB.execute("UPDATE device_profile SET sid = ?, updated_at = ?", (payload.get("SID", ""), iso_now()))
    return device_response('/cabinet/sendSID success')


@app.get("/sim/state")
def sim_state() -> dict:
    return {
        "profile": profile(),
        "config": config(),
        "lockers": DB.query_all("SELECT * FROM locker_state ORDER BY lock_no"),
        "users": DB.query_all("SELECT * FROM device_users ORDER BY user_no"),
        "records": DB.query_all("SELECT * FROM open_records ORDER BY id DESC LIMIT 50"),
    }


@app.post("/sim/config")
def sim_config(payload: dict = Body(...)) -> dict:
    current = config()
    DB.execute(
        "UPDATE sim_config SET api_base_url = ?, auto_heartbeat_enabled = ?, heartbeat_interval_seconds = ?, auto_upload_device_info_enabled = ?, updated_at = ? WHERE id = ?",
        (
            payload.get("api_base_url", current.get("api_base_url", "")),
            int(payload.get("auto_heartbeat_enabled", current.get("auto_heartbeat_enabled", 0))),
            int(payload.get("heartbeat_interval_seconds", current.get("heartbeat_interval_seconds", 10))),
            int(payload.get("auto_upload_device_info_enabled", current.get("auto_upload_device_info_enabled", 0))),
            iso_now(),
            current["id"],
        ),
    )
    return {"ok": True, "config": config()}


@app.post("/sim/face-open")
def sim_face_open(payload: dict = Body(...)) -> dict:
    user_no = payload.get("userNo", "")
    lock_no = payload.get("lockNo", "")
    operator_type = int(payload.get("operatorType", 0))
    user = DB.query_one("SELECT * FROM device_users WHERE user_no = ?", (user_no,))
    if not user:
        raise HTTPException(status_code=404, detail="user not found")
    if not user_has_lock(user, lock_no):
        raise HTTPException(status_code=400, detail="user not bound to locker")
    record = {
        "record_id": f"rec_{uuid.uuid4().hex[:10]}",
        "user_no": user_no,
        "lock_no": lock_no,
        "operator_type": operator_type,
        "open_type": str(payload.get("openType", '0')),
        "record_source": 'FACE',
        "reg_time": iso_now(),
        "reg_image_base64": '',
    }
    DB.execute(
        "INSERT INTO open_records (record_id, user_no, lock_no, operator_type, open_type, record_source, reg_image_base64, reg_time, uploaded_to_api, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (record["record_id"], user_no, lock_no, operator_type, record["open_type"], record["record_source"], '', record["reg_time"], 0, iso_now()),
    )
    return {"ok": True, "record": record, "upload": "PENDING_HEARTBEAT"}


@app.post("/sim/heartbeat-now")
def sim_heartbeat_now() -> dict:
    return {"ok": True, "result": send_heartbeat()}


@app.post("/sim/upload-device-info-now")
def sim_upload_device_info_now() -> dict:
    return {"ok": True, "result": upload_device_info()}


@app.post("/sim/reset")
def sim_reset(payload: dict = Body(default={})) -> dict:
    DB.execute("DELETE FROM device_users")
    DB.execute("DELETE FROM open_records")
    DB.execute("UPDATE locker_state SET assigned_user_no = '', is_locked = 0, updated_at = ?", (iso_now(),))
    return {"ok": True}
