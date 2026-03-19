from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import smtplib
import ssl
import uuid
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from shared.csv_utils import dicts_to_csv_bytes
from shared.db import SQLiteDB
from shared.tasks import (
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_SUCCESS,
    STATUS_SKIPPED,
    TASK_GRANT_USER,
    TASK_SEND_SID,
    TASK_FETCH_DEVICE_INFO,
    TASK_OPEN_LOCK,
    TASK_REVOKE_USER,
    TASK_SYNC_TIME,
)
from shared.timeutils import iso_now, now_local, parse_iso, to_iso

BASE_DIR = Path(__file__).resolve().parent
DB = SQLiteDB(os.getenv("CLOUD_DB_PATH", BASE_DIR / "cloud.db"))
OUTBOX_DIR = BASE_DIR / "outbox_emails"
OUTBOX_DIR.mkdir(parents=True, exist_ok=True)

# --------------- SMS verification code ---------------

def _create_sms_client():
    """Create Aliyun Dypnsapi client from env vars."""
    ak_id = os.getenv("ALIYUN_SMS_ACCESS_KEY_ID", "")
    ak_secret = os.getenv("ALIYUN_SMS_ACCESS_KEY_SECRET", "")
    if not ak_id or not ak_secret:
        raise HTTPException(status_code=500, detail="SMS not configured")

    from alibabacloud_dypnsapi20170525.client import Client as DypnsapiClient
    from alibabacloud_tea_openapi import models as open_api_models

    config = open_api_models.Config(access_key_id=ak_id, access_key_secret=ak_secret)
    config.endpoint = "dypnsapi.aliyuncs.com"
    return DypnsapiClient(config)


def _sms_runtime():
    from alibabacloud_tea_util import models as util_models
    rt = util_models.RuntimeOptions()
    rt.read_timeout = 30000
    rt.connect_timeout = 30000
    return rt


def send_sms_verify_code(phone_number: str) -> dict:
    """Send a verification code via Aliyun Dypnsapi."""
    sign_name = os.getenv("ALIYUN_SMS_SIGN_NAME", "")
    template_code = os.getenv("ALIYUN_SMS_TEMPLATE_CODE", "")
    if not sign_name or not template_code:
        raise HTTPException(status_code=500, detail="SMS not configured")

    from alibabacloud_dypnsapi20170525 import models as dypnsapi_models

    client = _create_sms_client()
    req = dypnsapi_models.SendSmsVerifyCodeRequest(
        sign_name=sign_name,
        phone_number=phone_number,
        template_code=template_code,
        template_param='{"code":"##code##","min":"5"}',
    )
    resp = client.send_sms_verify_code_with_options(req, _sms_runtime())
    body = resp.body
    if body.code != "OK":
        raise HTTPException(status_code=502, detail=f"SMS send failed: {body.message}")
    return {"code": body.code, "message": body.message}


def check_sms_verify_code(phone_number: str, code: str) -> bool:
    """Verify code via Aliyun CheckSmsVerifyCode API."""
    from alibabacloud_dypnsapi20170525 import models as dypnsapi_models

    client = _create_sms_client()
    req = dypnsapi_models.CheckSmsVerifyCodeRequest(
        phone_number=phone_number,
        verify_code=code,
    )
    try:
        resp = client.check_sms_verify_code_with_options(req, _sms_runtime())
        return resp.body.code == "OK"
    except Exception:
        return False


def ensure_sms_code_valid(phone: str, code: str) -> None:
    if not check_sms_verify_code(phone, code):
        raise HTTPException(status_code=400, detail="verification code invalid or expired")


class UserCreate(BaseModel):
    user_no: str
    user_name: str
    role: str = Field(default="teacher")
    email: str = ""
    phone: str = ""
    department: str = ""
    face_image_base64: str = ""
    password: str = ""


class StudentRegisterPayload(BaseModel):
    student_no: str
    student_name: str
    email: str
    phone: str
    department: str = ""
    face_image_base64: str
    password: str
    sms_code: str


class StudentRegisterSendCodePayload(BaseModel):
    student_no: str = ""
    phone: str


class StudentProfileUpdatePayload(BaseModel):
    student_name: str | None = None
    email: str | None = None
    phone: str | None = None
    department: str | None = None
    face_image_base64: str | None = None


class StudentLoginPayload(BaseModel):
    identifier: str = ""
    password: str
    student_no: str = ""
    contact: str = ""


class UserLoginPayload(BaseModel):
    identifier: str = ""
    password: str
    user_no: str = ""
    contact: str = ""


class PasswordResetSendCodePayload(BaseModel):
    identifier: str
    phone: str


class PasswordResetPayload(BaseModel):
    identifier: str
    phone: str
    code: str
    new_password: str


class UserProfileUpdatePayload(BaseModel):
    user_name: str | None = None
    email: str | None = None
    phone: str | None = None
    department: str | None = None
    face_image_base64: str | None = None


class CabinetCreate(BaseModel):
    device_code: str
    device_name: str
    campus: str = ""
    building: str = ""
    room_no: str = ""
    local_ip: str = ""
    locker_count: int = 12


class ReservationCreate(BaseModel):
    borrower_no: str
    device_code: str
    locker_no: str
    start_time: str
    end_time: str
    purpose: str = ""


class UnlockRequestCreate(BaseModel):
    borrower_no: str
    device_code: str
    locker_no: str
    force: bool = False
    operator_role: str = "borrower"


class BlackoutPeriodCreate(BaseModel):
    device_code: str = ""
    locker_no: str = ""
    start_time: str
    end_time: str
    reason: str = ""
    created_by: str = ""


class AgentRegister(BaseModel):
    agent_code: str
    site_code: str = "MAIN"
    version: str = "dev"
    ip: str = ""
    hostname: str = ""
    trace_id: str = ""


class AgentHeartbeat(BaseModel):
    agent_code: str
    status: str = "ONLINE"
    managed_devices: list[dict] = Field(default_factory=list)
    last_poll_time: str = ""
    trace_id: str = ""


class TaskPullRequest(BaseModel):
    agent_code: str
    site_code: str = "MAIN"
    capabilities: list[str] = Field(default_factory=list)
    task_types: list[str] = Field(default_factory=list)
    max_tasks: int = 10
    trace_id: str = ""


class AgentSyncPullRequest(BaseModel):
    agent_code: str
    site_code: str = "MAIN"
    cursor: int = 0
    task_types: list[str] = Field(default_factory=list)
    max_events: int = 100
    max_tasks: int = 50
    trace_id: str = ""


class TaskResultPayload(BaseModel):
    agent_code: str
    exec_status: str
    result_code: str = ""
    result_msg: str = ""
    response_json: str = ""
    trace_id: str = ""


class DeviceRecordsBatch(BaseModel):
    agent_code: str
    records: list[dict] = Field(default_factory=list)


class NotificationTemplatePayload(BaseModel):
    template_code: str
    channel_type: str = "EMAIL"
    template_name: str
    subject_template: str = "钥匙归还提醒"
    content_template: str = "您好，您的钥匙预约即将结束，请尽快归还。"
    is_enabled: int = 1


class NotificationSettingsPayload(BaseModel):
    email_enabled: int = 1
    sms_enabled: int = 0
    default_remind_minutes_before_end: int = 15
    retry_policy_json: str = '{"max_retries": 1}'


def init_db() -> None:
    DB.execute_script(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_no TEXT UNIQUE,
            user_name TEXT NOT NULL,
            role TEXT NOT NULL,
            email TEXT,
            phone TEXT,
            department TEXT,
            face_image_base64 TEXT,
            status TEXT DEFAULT 'ACTIVE',
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS cabinets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_code TEXT UNIQUE,
            device_name TEXT,
            campus TEXT,
            building TEXT,
            room_no TEXT,
            local_ip TEXT,
            sid TEXT,
            status TEXT DEFAULT 'NEW',
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS lockers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_code TEXT,
            locker_no TEXT,
            locker_status TEXT DEFAULT 'AVAILABLE',
            created_at TEXT,
            updated_at TEXT,
            UNIQUE(device_code, locker_no)
        );
        CREATE TABLE IF NOT EXISTS reservations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reservation_id TEXT UNIQUE,
            borrower_no TEXT,
            borrower_name TEXT,
            borrower_role TEXT,
            device_code TEXT,
            locker_no TEXT,
            start_time TEXT,
            end_time TEXT,
            purpose TEXT,
            reservation_status TEXT,
            approved_by TEXT,
            approved_at TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS reservation_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reservation_id TEXT,
            action_type TEXT,
            operator_no TEXT,
            remark TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS device_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT UNIQUE,
            task_type TEXT,
            device_code TEXT,
            locker_no TEXT,
            reservation_id TEXT,
            unlock_request_id TEXT,
            payload_json TEXT,
            status TEXT,
            priority TEXT,
            execute_after TEXT,
            claimed_by TEXT,
            claimed_at TEXT,
            finished_at TEXT,
            result_code TEXT,
            result_msg TEXT,
            trace_id TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS unlock_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            unlock_request_id TEXT UNIQUE,
            borrower_no TEXT,
            device_code TEXT,
            locker_no TEXT,
            request_status TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS open_lock_records_cloud (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id TEXT,
            device_code TEXT,
            locker_no TEXT,
            user_no TEXT,
            operator_type INTEGER,
            open_type TEXT,
            record_source TEXT,
            record_time TEXT,
            received_at TEXT
        );
        CREATE TABLE IF NOT EXISTS reservation_reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reservation_id TEXT,
            teacher_no TEXT,
            device_code TEXT,
            locker_no TEXT,
            channel_type TEXT,
            trigger_at TEXT,
            send_status TEXT,
            sent_at TEXT,
            retry_count INTEGER DEFAULT 0,
            failure_reason TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS notification_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            template_code TEXT UNIQUE,
            channel_type TEXT,
            template_name TEXT,
            subject_template TEXT,
            content_template TEXT,
            is_enabled INTEGER,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS notification_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reservation_id TEXT,
            teacher_no TEXT,
            channel_type TEXT,
            receiver TEXT,
            template_code TEXT,
            send_status TEXT,
            provider_message_id TEXT,
            failure_reason TEXT,
            payload_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS notification_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sms_enabled INTEGER,
            email_enabled INTEGER,
            default_remind_minutes_before_end INTEGER,
            retry_policy_json TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS agent_registry (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_code TEXT UNIQUE,
            site_code TEXT,
            version TEXT,
            ip TEXT,
            hostname TEXT,
            status TEXT,
            last_heartbeat_at TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS agent_heartbeats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_code TEXT,
            payload_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS device_record_inbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_code TEXT,
            record_type TEXT,
            payload_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS device_status_inbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_code TEXT,
            payload_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS device_event_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_code TEXT,
            event_type TEXT,
            payload_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS cloud_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT,
            entity_id TEXT,
            payload_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operator_role TEXT,
            operator_no TEXT,
            action_type TEXT,
            target_id TEXT,
            detail_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS blackout_periods (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_code TEXT DEFAULT '',
            locker_no TEXT DEFAULT '',
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            reason TEXT DEFAULT '',
            created_by TEXT DEFAULT '',
            created_at TEXT
        );
        """
    )
    try:
        DB.execute("ALTER TABLE cabinets ADD COLUMN sid TEXT")
    except Exception:
        pass
    user_columns = {row.get("name", "") for row in DB.query_all("PRAGMA table_info(users)")}
    if "password_hash" not in user_columns:
        DB.execute("ALTER TABLE users ADD COLUMN password_hash TEXT DEFAULT ''")
    if not DB.query_one("SELECT * FROM notification_settings LIMIT 1"):
        DB.execute(
            "INSERT INTO notification_settings (sms_enabled, email_enabled, default_remind_minutes_before_end, retry_policy_json, updated_at) VALUES (?, ?, ?, ?, ?)",
            (0, 1, 15, '{"max_retries":1}', iso_now()),
        )
    _default_templates = [
        ("RETURN_REMINDER_EMAIL", "EMAIL", "归还提醒",
         "钥匙即将到期提醒",
         "您好 {user_name}，您预约的 {device_code}-{locker_no} 即将于 {end_time} 结束，请尽快归还钥匙。"),
    ]
    for code, ch, name, subj, content in _default_templates:
        if not DB.query_one("SELECT * FROM notification_templates WHERE template_code = ?", (code,)):
            DB.execute(
                "INSERT INTO notification_templates (template_code, channel_type, template_name, subject_template, content_template, is_enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (code, ch, name, subj, content, 1, iso_now(), iso_now()),
            )


def normalize_base64_image(value: str) -> str:
    raw = (value or "").strip()
    if raw.startswith("data:") and "," in raw:
        return raw.split(",", 1)[1].strip()
    return raw


def emit_cloud_event(event_type: str, entity_id: str, payload: dict[str, Any]) -> int:
    return DB.execute(
        "INSERT INTO cloud_events (event_type, entity_id, payload_json, created_at) VALUES (?, ?, ?, ?)",
        (event_type, entity_id, json.dumps(payload, ensure_ascii=False), iso_now()),
    )


def serialize_task_row(task: dict | None) -> dict | None:
    if not task:
        return None
    result = dict(task)
    result["payload"] = json.loads(result.get("payload_json") or "{}")
    return result


def get_user_by_no(user_no: str) -> dict | None:
    return DB.query_one("SELECT * FROM users WHERE user_no = ?", (user_no,))


def public_user(item: dict | None) -> dict | None:
    if not item:
        return None
    sanitized = dict(item)
    sanitized.pop("password_hash", None)
    return sanitized


def public_users(items: list[dict]) -> list[dict]:
    return [public_user(item) or {} for item in items]


def normalize_email(value: str) -> str:
    return value.strip().lower()


def normalize_phone(value: str) -> str:
    return value.strip()


def normalize_user_no(value: str) -> str:
    return value.strip()


def ensure_password_valid(password: str) -> None:
    if len(password.strip()) < 6:
        raise HTTPException(status_code=400, detail="password must be at least 6 characters")


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    resolved_salt = salt_hex or os.urandom(16).hex()
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(resolved_salt), 120000)
    return f"pbkdf2_sha256$120000${resolved_salt}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, rounds_text, salt_hex, expected_hex = encoded.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        rounds = int(rounds_text)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), rounds).hex()
        return hmac.compare_digest(actual, expected_hex)
    except Exception:
        return False


def ensure_unique_login_fields(*, user_no: str, email: str = "", phone: str = "") -> None:
    normalized_email = normalize_email(email)
    normalized_phone = normalize_phone(phone)
    if normalized_email:
        existing = DB.query_one("SELECT user_no FROM users WHERE lower(email) = ? AND user_no != ?", (normalized_email, user_no))
        if existing:
            raise HTTPException(status_code=400, detail="email already in use")
    if normalized_phone:
        existing = DB.query_one("SELECT user_no FROM users WHERE phone = ? AND user_no != ?", (normalized_phone, user_no))
        if existing:
            raise HTTPException(status_code=400, detail="phone already in use")


def find_user_by_identifier(identifier: str) -> dict:
    normalized = identifier.strip()
    if not normalized:
        raise HTTPException(status_code=400, detail="identifier required")
    email_key = normalized.lower()
    candidates = DB.query_all(
        "SELECT * FROM users WHERE user_no = ? OR phone = ? OR lower(email) = ? ORDER BY id LIMIT 5",
        (normalized, normalized, email_key),
    )
    if not candidates:
        raise HTTPException(status_code=404, detail="user not found")
    user_no_matches = [item for item in candidates if item.get("user_no", "") == normalized]
    if user_no_matches:
        return user_no_matches[0]
    phone_matches = [item for item in candidates if item.get("phone", "") == normalized]
    if len(phone_matches) == 1:
        return phone_matches[0]
    if len(phone_matches) > 1:
        raise HTTPException(status_code=400, detail="phone matches multiple users")
    email_matches = [item for item in candidates if normalize_email(str(item.get("email", ""))) == email_key]
    if len(email_matches) == 1:
        return email_matches[0]
    if len(email_matches) > 1:
        raise HTTPException(status_code=400, detail="email matches multiple users")
    raise HTTPException(status_code=404, detail="user not found")


def resolve_login_identifier(identifier: str = "", user_no: str = "", contact: str = "") -> str:
    if identifier.strip():
        return identifier.strip()
    if user_no.strip():
        return user_no.strip()
    if contact.strip():
        return contact.strip()
    raise HTTPException(status_code=400, detail="identifier required")


def validate_user_login(identifier: str, password: str, *, allowed_roles: set[str] | None = None) -> dict:
    item = find_user_by_identifier(identifier)
    if not item:
        raise HTTPException(status_code=404, detail="user not found")
    if allowed_roles and item.get("role") not in allowed_roles:
        raise HTTPException(status_code=403, detail="role not allowed")
    if not password:
        raise HTTPException(status_code=400, detail="password required")
    if not verify_password(password, str(item.get("password_hash", ""))):
        raise HTTPException(status_code=403, detail="invalid login credential")
    return item


def upsert_user(*, user_no: str, user_name: str, role: str, email: str = "", phone: str = "", department: str = "", face_image_base64: str = "", password: str | None = None) -> dict:
    now = iso_now()
    normalized_user_no = normalize_user_no(user_no)
    normalized_email = normalize_email(email)
    normalized_phone = normalize_phone(phone)
    ensure_unique_login_fields(user_no=normalized_user_no, email=normalized_email, phone=normalized_phone)
    password_hash = hash_password(password) if password else ""
    DB.execute(
        "INSERT INTO users (user_no, user_name, role, email, phone, department, face_image_base64, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_no) DO UPDATE SET user_name=excluded.user_name, role=excluded.role, email=excluded.email, phone=excluded.phone, department=excluded.department, face_image_base64=excluded.face_image_base64, password_hash=CASE WHEN excluded.password_hash != '' THEN excluded.password_hash ELSE users.password_hash END, updated_at=excluded.updated_at",
        (normalized_user_no, user_name, role, normalized_email, normalized_phone, department, normalize_base64_image(face_image_base64), password_hash, now, now),
    )
    return get_user_by_no(normalized_user_no) or {}


def ensure_borrower_has_face(user_row: dict) -> None:
    if not (user_row.get("face_image_base64") or "").strip():
        raise HTTPException(status_code=400, detail="borrower portrait missing; register or update profile first")


def ensure_student_registration_payload(email: str, phone: str, face_image_base64: str) -> None:
    if not email.strip():
        raise HTTPException(status_code=400, detail="email required")
    if not phone.strip():
        raise HTTPException(status_code=400, detail="phone required")
    if not normalize_base64_image(face_image_base64):
        raise HTTPException(status_code=400, detail="portrait image required")


def create_task(task_type: str, device_code: str, locker_no: str, payload: dict[str, Any], *, reservation_id: str = "", unlock_request_id: str = "", priority: str = "NORMAL", execute_after: str | None = None) -> str:
    task_id = f"tsk_{uuid.uuid4().hex[:12]}"
    now = iso_now()
    DB.execute(
        "INSERT INTO device_tasks (task_id, task_type, device_code, locker_no, reservation_id, unlock_request_id, payload_json, status, priority, execute_after, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, task_type, device_code, locker_no, reservation_id, unlock_request_id, json.dumps(payload, ensure_ascii=False), STATUS_PENDING, priority, execute_after or now, now, now),
    )
    emit_cloud_event("DEVICE_TASK_CREATED", task_id, {
        "taskId": task_id,
        "taskType": task_type,
        "deviceCode": device_code,
        "lockerNo": locker_no,
        "reservationId": reservation_id,
        "unlockRequestId": unlock_request_id,
        "priority": priority,
        "executeAfter": execute_after or now,
    })
    return task_id


def latest_reservation_task(reservation_id: str, task_type: str) -> dict | None:
    return DB.query_one(
        "SELECT * FROM device_tasks WHERE reservation_id = ? AND task_type = ? ORDER BY id DESC LIMIT 1",
        (reservation_id, task_type),
    )


def reservation_is_active_window(item: dict, now_dt=None) -> bool:
    current = now_dt or parse_iso(iso_now()) or now_local()
    start_dt = parse_iso(item.get("start_time", ""))
    end_dt = parse_iso(item.get("end_time", ""))
    if not start_dt or not end_dt:
        return False
    return start_dt <= current <= end_dt


def reconcile_reservation_device_tasks() -> None:
    now_iso = iso_now()
    now_dt = parse_iso(now_iso) or now_local()
    rows = DB.query_all(
        "SELECT * FROM reservations WHERE reservation_status IN ('APPROVED', 'IN_USE') ORDER BY created_at DESC LIMIT 500"
    )
    for item in rows:
        start_dt = parse_iso(item.get("start_time", ""))
        end_dt = parse_iso(item.get("end_time", ""))
        if not start_dt or not end_dt:
            continue
        borrower = DB.query_one("SELECT * FROM users WHERE user_no = ?", (item["borrower_no"],)) or {}
        grant_payload = {
            "reservationId": item["reservation_id"],
            "borrowerNo": item["borrower_no"],
            "borrowerName": item["borrower_name"],
            "borrowerRole": item["borrower_role"],
            "department": borrower.get("department", ""),
            "faceImageBase64": borrower.get("face_image_base64", ""),
            "startTime": item["start_time"],
            "endTime": item["end_time"],
        }
        grant_execute_after = to_iso(start_dt)
        grant_task = latest_reservation_task(item["reservation_id"], TASK_GRANT_USER)
        if not grant_task:
            create_task(TASK_GRANT_USER, item["device_code"], item["locker_no"], grant_payload, reservation_id=item["reservation_id"], priority='NORMAL', execute_after=grant_execute_after)
        elif grant_task["status"] in (STATUS_PENDING, STATUS_CLAIMED) and now_dt < start_dt:
            current_execute_after = parse_iso(grant_task.get("execute_after", ""))
            if current_execute_after and current_execute_after < start_dt:
                DB.execute(
                    "UPDATE device_tasks SET execute_after = ?, updated_at = ? WHERE task_id = ?",
                    (grant_execute_after, now_iso, grant_task["task_id"]),
                )
        elif grant_task["status"] == STATUS_FAILED and now_dt < end_dt:
            retry_execute_after = now_iso if now_dt >= start_dt else grant_execute_after
            create_task(TASK_GRANT_USER, item["device_code"], item["locker_no"], grant_payload, reservation_id=item["reservation_id"], priority='HIGH', execute_after=retry_execute_after)
        DB.execute(
            "UPDATE device_tasks SET status = ?, updated_at = ? WHERE reservation_id = ? AND task_type = ? AND status = ?",
            (STATUS_CANCELLED, now_iso, item["reservation_id"], TASK_REVOKE_USER, STATUS_PENDING),
        )


def ensure_immediate_revoke(reservation: dict) -> None:
    now_iso = iso_now()
    now_dt = parse_iso(now_iso) or now_local()
    recent_success = DB.query_one(
        "SELECT task_id FROM device_tasks WHERE reservation_id = ? AND task_type = ? AND status = ? ORDER BY id DESC LIMIT 1",
        (reservation["reservation_id"], TASK_REVOKE_USER, STATUS_SUCCESS),
    )
    if recent_success:
        return
    pending_rows = DB.query_all(
        "SELECT * FROM device_tasks WHERE reservation_id = ? AND task_type = ? AND status = ? ORDER BY id DESC",
        (reservation["reservation_id"], TASK_REVOKE_USER, STATUS_PENDING),
    )
    active_rows = DB.query_all(
        "SELECT * FROM device_tasks WHERE reservation_id = ? AND task_type = ? AND status IN (?, ?)",
        (reservation["reservation_id"], TASK_REVOKE_USER, STATUS_CLAIMED, STATUS_RUNNING),
    )
    if active_rows:
        return
    if pending_rows:
        survivor = pending_rows[0]
        for row in pending_rows[1:]:
            DB.execute(
                "UPDATE device_tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                (STATUS_CANCELLED, now_iso, row["task_id"]),
            )
        execute_after_dt = parse_iso(survivor.get("execute_after", ""))
        if not execute_after_dt or execute_after_dt > now_dt or survivor.get("priority") != "HIGH":
            DB.execute(
                "UPDATE device_tasks SET execute_after = ?, priority = ?, updated_at = ? WHERE task_id = ?",
                (now_iso, "HIGH", now_iso, survivor["task_id"]),
            )
        return
    create_task(
        TASK_REVOKE_USER,
        reservation["device_code"],
        reservation["locker_no"],
        {"borrowerNo": reservation["borrower_no"]},
        reservation_id=reservation["reservation_id"],
        priority="HIGH",
        execute_after=now_iso,
    )


def overlaps(device_code: str, locker_no: str, start_time: str, end_time: str) -> bool:
    rows = DB.query_all(
        "SELECT * FROM reservations WHERE device_code = ? AND locker_no = ? AND reservation_status IN ('PENDING_APPROVAL', 'APPROVED', 'IN_USE')",
        (device_code, locker_no),
    )
    new_start = parse_iso(start_time)
    new_end = parse_iso(end_time)
    for row in rows:
        old_start = parse_iso(row["start_time"])
        old_end = parse_iso(row["end_time"])
        if old_start and old_end and new_start and new_end and new_start < old_end and new_end > old_start:
            return True
    return False


def fill_template(text: str, mapping: dict[str, Any]) -> str:
    for key, value in mapping.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def send_email_message(to_addr: str, subject: str, body: str) -> tuple[str, str]:
    smtp_host = os.getenv("SMTP_HOST", "")
    smtp_port = int(os.getenv("SMTP_PORT", "25"))
    smtp_user = os.getenv("SMTP_USER", "")
    smtp_pass = os.getenv("SMTP_PASS", "")
    smtp_from = os.getenv("SMTP_FROM", smtp_user or "noreply@example.local")
    if smtp_host and to_addr:
        msg = EmailMessage()
        msg["From"] = smtp_from
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg.set_content(body)
        if smtp_port == 465:
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10, context=ctx) as server:
                if smtp_user:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                if smtp_user:
                    server.starttls()
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        return ("SENT", uuid.uuid4().hex)
    message_id = uuid.uuid4().hex
    outfile = OUTBOX_DIR / f"{message_id}.txt"
    outfile.write_text(f"TO: {to_addr}\nSUBJECT: {subject}\n\n{body}", encoding="utf-8")
    return ("SENT", message_id)


def apply_record_to_reservation(record: dict) -> None:
    operator_type = int(record.get("operator_type", 0))
    record_dt = parse_iso(record.get("record_time", "")) or parse_iso(iso_now()) or now_local()
    rows = DB.query_all(
        "SELECT * FROM reservations WHERE borrower_no = ? AND device_code = ? AND locker_no = ? AND reservation_status IN ('APPROVED', 'IN_USE') ORDER BY start_time DESC",
        (record.get("user_no", ""), record.get("device_code", ""), record.get("locker_no", "")),
    )
    if not rows:
        return
    reservation = None
    for item in rows:
        start_dt = parse_iso(item.get("start_time", ""))
        end_dt = parse_iso(item.get("end_time", ""))
        if start_dt and end_dt and start_dt <= record_dt <= end_dt:
            reservation = item
            break
    if not reservation:
        active_in_use = [item for item in rows if item.get("reservation_status") == 'IN_USE']
        reservation = active_in_use[0] if active_in_use else rows[0]
    status = "RETURNED" if operator_type == 1 else "IN_USE"
    DB.execute(
        "UPDATE reservations SET reservation_status = ?, updated_at = ? WHERE reservation_id = ?",
        (status, iso_now(), reservation["reservation_id"]),
    )
    if operator_type == 1:
        DB.execute(
            "UPDATE reservation_reminders SET send_status = ?, updated_at = ? WHERE reservation_id = ? AND send_status = ?",
            (STATUS_SKIPPED, iso_now(), reservation["reservation_id"], STATUS_PENDING),
        )
        ensure_immediate_revoke(reservation)


def create_reminder_for_reservation(reservation_id: str) -> None:
    reservation = DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,))
    if not reservation:
        return
    settings = DB.query_one("SELECT * FROM notification_settings LIMIT 1") or {}
    remind_minutes = int(settings.get("default_remind_minutes_before_end", 15))
    end_dt = parse_iso(reservation["end_time"]) or now_local()
    trigger_at = to_iso(end_dt - timedelta(minutes=remind_minutes))
    exists = DB.query_one("SELECT * FROM reservation_reminders WHERE reservation_id = ? AND channel_type = ?", (reservation_id, "EMAIL"))
    if not exists:
        DB.execute(
            "INSERT INTO reservation_reminders (reservation_id, teacher_no, device_code, locker_no, channel_type, trigger_at, send_status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (reservation_id, reservation["borrower_no"], reservation["device_code"], reservation["locker_no"], "EMAIL", trigger_at, STATUS_PENDING, iso_now(), iso_now()),
        )


def process_due_email_reminders(*, send_email=send_email_message, now_iso: str | None = None) -> None:
    now_iso = now_iso or iso_now()
    settings = DB.query_one("SELECT * FROM notification_settings LIMIT 1") or {}
    if not int(settings.get("email_enabled", 1)):
        return
    due_rows = DB.query_all(
        "SELECT * FROM reservation_reminders WHERE channel_type = 'EMAIL' AND send_status = ? AND trigger_at <= ?",
        (STATUS_PENDING, now_iso),
    )
    template = DB.query_one("SELECT * FROM notification_templates WHERE template_code = ?", ("RETURN_REMINDER_EMAIL",))
    for reminder in due_rows:
        reservation = DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reminder["reservation_id"],))
        if not reservation:
            DB.execute(
                "UPDATE reservation_reminders SET send_status = ?, failure_reason = ?, updated_at = ? WHERE id = ?",
                (STATUS_SKIPPED, "reservation missing", iso_now(), reminder["id"]),
            )
            continue
        if reservation["reservation_status"] in ("RETURNED", STATUS_CANCELLED):
            DB.execute(
                "UPDATE reservation_reminders SET send_status = ?, updated_at = ? WHERE id = ?",
                (STATUS_SKIPPED, iso_now(), reminder["id"]),
            )
            continue
        user = DB.query_one("SELECT * FROM users WHERE user_no = ?", (reservation["borrower_no"],))
        if not user or not user.get("email"):
            DB.execute(
                "UPDATE reservation_reminders SET send_status = ?, failure_reason = ?, updated_at = ? WHERE id = ?",
                (STATUS_FAILED, "email missing", iso_now(), reminder["id"]),
            )
            continue
        mapping = {
            "user_name": user["user_name"],
            "device_code": reservation["device_code"],
            "locker_no": reservation["locker_no"],
            "end_time": reservation["end_time"],
        }
        subject = fill_template(template["subject_template"], mapping) if template else "钥匙归还提醒"
        content = fill_template(template["content_template"], mapping) if template else "您的钥匙预约即将结束，请尽快归还。"
        try:
            send_status, provider_id = send_email(user["email"], subject, content)
            DB.execute(
                "INSERT INTO notification_logs (reservation_id, teacher_no, channel_type, receiver, template_code, send_status, provider_message_id, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (reservation["reservation_id"], reservation["borrower_no"], "EMAIL", user["email"], "RETURN_REMINDER_EMAIL", send_status, provider_id, json.dumps(mapping, ensure_ascii=False), iso_now()),
            )
            DB.execute(
                "UPDATE reservation_reminders SET send_status = ?, sent_at = ?, updated_at = ? WHERE id = ?",
                (send_status, iso_now(), iso_now(), reminder["id"]),
            )
        except Exception as exc:
            DB.execute(
                "INSERT INTO notification_logs (reservation_id, teacher_no, channel_type, receiver, template_code, send_status, failure_reason, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (reservation["reservation_id"], reservation["borrower_no"], "EMAIL", user["email"], "RETURN_REMINDER_EMAIL", STATUS_FAILED, str(exc), json.dumps(mapping, ensure_ascii=False), iso_now()),
            )
            DB.execute(
                "UPDATE reservation_reminders SET send_status = ?, retry_count = retry_count + 1, failure_reason = ?, updated_at = ? WHERE id = ?",
                (STATUS_FAILED, str(exc), iso_now(), reminder["id"]),
            )


def approve_reservation_internal(reservation_id: str, *, approved_by: str, audit_action: str) -> dict:
    item = DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,))
    if not item:
        raise HTTPException(status_code=404, detail="not found")
    if item["reservation_status"] == STATUS_CANCELLED:
        raise HTTPException(status_code=400, detail="cancelled reservation cannot approve")
    existing_tasks = DB.query_all(
        "SELECT task_type FROM device_tasks WHERE reservation_id = ? AND task_type IN (?, ?)",
        (reservation_id, TASK_GRANT_USER, TASK_REVOKE_USER),
    )
    existing_task_types = {row.get("task_type", "") for row in existing_tasks}
    if item["reservation_status"] in ('IN_USE', 'RETURNED'):
        return item
    now = iso_now()
    if item["reservation_status"] != 'APPROVED':
        DB.execute(
            "UPDATE reservations SET reservation_status = ?, approved_by = ?, approved_at = ?, updated_at = ? WHERE reservation_id = ?",
            ('APPROVED', approved_by, now, now, reservation_id),
        )
    borrower = DB.query_one("SELECT * FROM users WHERE user_no = ?", (item["borrower_no"],)) or {}
    ensure_borrower_has_face(borrower)
    grant_payload = {
        "reservationId": reservation_id,
        "borrowerNo": item["borrower_no"],
        "borrowerName": item["borrower_name"],
        "borrowerRole": item["borrower_role"],
        "department": borrower.get("department", ""),
        "faceImageBase64": borrower.get("face_image_base64", ""),
        "startTime": item["start_time"],
        "endTime": item["end_time"],
    }
    start_dt = parse_iso(item["start_time"]) or now_local()
    if TASK_GRANT_USER not in existing_task_types:
        create_task(TASK_GRANT_USER, item["device_code"], item["locker_no"], grant_payload, reservation_id=reservation_id, priority='NORMAL', execute_after=to_iso(start_dt))
    create_reminder_for_reservation(reservation_id)
    if item["reservation_status"] != 'APPROVED' or not existing_task_types:
        DB.execute(
            "INSERT INTO reservation_audit (reservation_id, action_type, operator_no, remark, created_at) VALUES (?, ?, ?, ?, ?)",
            (reservation_id, audit_action, approved_by, '', now),
        )
        emit_cloud_event("RESERVATION_APPROVED", reservation_id, {
            "reservationId": reservation_id,
            "borrowerNo": item.get("borrower_no", ""),
            "deviceCode": item.get("device_code", ""),
            "lockerNo": item.get("locker_no", ""),
            "status": 'APPROVED',
            "approvedAt": now,
            "approvedBy": approved_by,
        })
    return DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)) or item


async def reminder_loop() -> None:
    while True:
        try:
            process_due_email_reminders()
        except Exception:
            pass
        await asyncio.sleep(20)


app = FastAPI(title="Cloud Service")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.on_event("startup")
async def startup() -> None:
    init_db()
    app.state.reminder_task = asyncio.create_task(reminder_loop())


@app.on_event("shutdown")
async def shutdown() -> None:
    task = getattr(app.state, "reminder_task", None)
    if task:
        task.cancel()


@app.get("/")
def root() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "pages" / "index.html")


@app.get("/admin")
def admin_page() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "pages" / "index.html")


@app.get("/student")
def student_page() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "pages" / "student.html")


@app.get("/teacher")
def teacher_page() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "pages" / "teacher.html")


@app.get("/health")
def health() -> dict:
    return {"ok": True, "now": iso_now()}


@app.post("/api/users")
def create_user(payload: UserCreate) -> dict:
    existing = get_user_by_no(payload.user_no)
    if (not existing or not str(existing.get("password_hash", "")).strip()) and not payload.password.strip():
        raise HTTPException(status_code=400, detail="password required")
    if payload.password.strip():
        ensure_password_valid(payload.password)
    item = upsert_user(
        user_no=payload.user_no,
        user_name=payload.user_name,
        role=payload.role,
        email=payload.email,
        phone=payload.phone,
        department=payload.department,
        face_image_base64=payload.face_image_base64,
        password=payload.password.strip() or None,
    )
    emit_cloud_event("USER_UPSERT", payload.user_no, {
        "userNo": item.get("user_no", ""),
        "userName": item.get("user_name", ""),
        "role": item.get("role", ""),
        "email": item.get("email", ""),
        "phone": item.get("phone", ""),
        "department": item.get("department", ""),
    })
    return {"ok": True, "item": public_user(item)}


@app.post("/api/students/register")
def student_register(payload: StudentRegisterPayload) -> dict:
    ensure_student_registration_payload(payload.email, payload.phone, payload.face_image_base64)
    ensure_password_valid(payload.password)
    ensure_sms_code_valid(normalize_phone(payload.phone), payload.sms_code.strip())
    item = upsert_user(
        user_no=payload.student_no,
        user_name=payload.student_name,
        role='student',
        email=payload.email,
        phone=payload.phone,
        department=payload.department,
        face_image_base64=payload.face_image_base64,
        password=payload.password.strip(),
    )
    emit_cloud_event("USER_UPSERT", payload.student_no, {
        "userNo": item.get("user_no", ""),
        "userName": item.get("user_name", ""),
        "role": item.get("role", ""),
        "email": item.get("email", ""),
        "phone": item.get("phone", ""),
        "department": item.get("department", ""),
    })
    return {"ok": True, "item": public_user(item)}


@app.post("/api/students/register/send-code")
def send_student_register_code(payload: StudentRegisterSendCodePayload) -> dict:
    phone = normalize_phone(payload.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="phone required")
    result = send_sms_verify_code(phone)
    return {"ok": True, "message": result["message"]}


@app.get("/api/students/{student_no}")
def get_student_profile(student_no: str) -> dict:
    item = get_user_by_no(student_no)
    if not item or item.get("role") != 'student':
        raise HTTPException(status_code=404, detail="student not found")
    return {"ok": True, "item": public_user(item)}


@app.put("/api/students/{student_no}")
def update_student_profile(student_no: str, payload: StudentProfileUpdatePayload) -> dict:
    item = get_user_by_no(student_no)
    if not item or item.get("role") != 'student':
        raise HTTPException(status_code=404, detail="student not found")
    merged = {
        "user_name": payload.student_name if payload.student_name is not None else item.get("user_name", ""),
        "email": payload.email if payload.email is not None else item.get("email", ""),
        "phone": payload.phone if payload.phone is not None else item.get("phone", ""),
        "department": payload.department if payload.department is not None else item.get("department", ""),
        "face_image_base64": payload.face_image_base64 if payload.face_image_base64 is not None else item.get("face_image_base64", ""),
    }
    ensure_student_registration_payload(merged["email"], merged["phone"], merged["face_image_base64"])
    updated = upsert_user(
        user_no=student_no,
        user_name=merged["user_name"],
        role='student',
        email=merged["email"],
        phone=merged["phone"],
        department=merged["department"],
        face_image_base64=merged["face_image_base64"],
    )
    emit_cloud_event("USER_UPSERT", student_no, {
        "userNo": updated.get("user_no", ""),
        "userName": updated.get("user_name", ""),
        "role": updated.get("role", ""),
        "email": updated.get("email", ""),
        "phone": updated.get("phone", ""),
        "department": updated.get("department", ""),
    })
    return {"ok": True, "item": public_user(updated)}


@app.post("/api/auth/student-login")
def student_login(payload: StudentLoginPayload) -> dict:
    identifier = resolve_login_identifier(payload.identifier, payload.student_no, payload.contact)
    item = validate_user_login(identifier, payload.password, allowed_roles={'student'})
    return {"ok": True, "item": public_user(item)}


@app.post("/api/auth/login")
def user_login(payload: UserLoginPayload) -> dict:
    identifier = resolve_login_identifier(payload.identifier, payload.user_no, payload.contact)
    item = validate_user_login(identifier, payload.password, allowed_roles={'student', 'teacher', 'admin'})
    return {"ok": True, "item": public_user(item)}


@app.post("/api/auth/password-reset/send-code")
def send_password_reset_code(payload: PasswordResetSendCodePayload) -> dict:
    item = find_user_by_identifier(payload.identifier)
    if normalize_phone(payload.phone) != normalize_phone(str(item.get("phone", ""))):
        raise HTTPException(status_code=400, detail="phone does not match account")
    result = send_sms_verify_code(normalize_phone(payload.phone))
    return {"ok": True, "message": result["message"]}


@app.post("/api/auth/password-reset")
def password_reset(payload: PasswordResetPayload) -> dict:
    item = find_user_by_identifier(payload.identifier)
    phone = normalize_phone(payload.phone)
    if phone != normalize_phone(str(item.get("phone", ""))):
        raise HTTPException(status_code=400, detail="phone does not match account")
    if not check_sms_verify_code(phone, payload.code.strip()):
        raise HTTPException(status_code=400, detail="verification code invalid or expired")
    ensure_password_valid(payload.new_password)
    DB.execute(
        "UPDATE users SET password_hash = ?, updated_at = ? WHERE user_no = ?",
        (hash_password(payload.new_password.strip()), iso_now(), item["user_no"]),
    )
    return {"ok": True, "message": "password reset success"}


@app.post("/api/sms/send-code")
def sms_send_code(phone: str = Body(..., embed=True)) -> dict:
    phone = phone.strip()
    if not phone:
        raise HTTPException(status_code=400, detail="phone required")
    result = send_sms_verify_code(phone)
    return {"ok": True, "message": result["message"]}


@app.post("/api/sms/verify-code")
def sms_verify_code_endpoint(phone: str = Body(...), code: str = Body(...)) -> dict:
    if check_sms_verify_code(phone.strip(), code.strip()):
        return {"ok": True, "verified": True}
    raise HTTPException(status_code=400, detail="verification code invalid or expired")


@app.get("/api/users/{user_no}")
def get_user_profile(user_no: str) -> dict:
    item = get_user_by_no(user_no)
    if not item:
        raise HTTPException(status_code=404, detail="user not found")
    return {"ok": True, "item": public_user(item)}


@app.put("/api/users/{user_no}")
def update_user_profile(user_no: str, payload: UserProfileUpdatePayload) -> dict:
    item = get_user_by_no(user_no)
    if not item:
        raise HTTPException(status_code=404, detail="user not found")
    merged = {
        "user_name": payload.user_name if payload.user_name is not None else item.get("user_name", ""),
        "email": payload.email if payload.email is not None else item.get("email", ""),
        "phone": payload.phone if payload.phone is not None else item.get("phone", ""),
        "department": payload.department if payload.department is not None else item.get("department", ""),
        "face_image_base64": payload.face_image_base64 if payload.face_image_base64 is not None else item.get("face_image_base64", ""),
    }
    if not str(merged["email"]).strip():
        raise HTTPException(status_code=400, detail="email required")
    if not str(merged["phone"]).strip():
        raise HTTPException(status_code=400, detail="phone required")
    updated = upsert_user(
        user_no=user_no,
        user_name=merged["user_name"],
        role=item.get("role", "teacher"),
        email=merged["email"],
        phone=merged["phone"],
        department=merged["department"],
        face_image_base64=merged["face_image_base64"],
    )
    emit_cloud_event("USER_UPSERT", user_no, {
        "userNo": updated.get("user_no", ""),
        "userName": updated.get("user_name", ""),
        "role": updated.get("role", ""),
        "email": updated.get("email", ""),
        "phone": updated.get("phone", ""),
        "department": updated.get("department", ""),
    })
    return {"ok": True, "item": public_user(updated)}


@app.get("/api/users/{user_no}/reservations")
def list_user_reservations(user_no: str) -> dict:
    item = get_user_by_no(user_no)
    if not item:
        raise HTTPException(status_code=404, detail="user not found")
    return {"items": DB.query_all("SELECT * FROM reservations WHERE borrower_no = ? ORDER BY created_at DESC", (user_no,))}


@app.post("/api/users/{user_no}/reservations/{reservation_id}/cancel")
def cancel_user_reservation(user_no: str, reservation_id: str) -> dict:
    item = get_user_by_no(user_no)
    if not item:
        raise HTTPException(status_code=404, detail="user not found")
    reservation = DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,))
    if not reservation:
        raise HTTPException(status_code=404, detail="reservation not found")
    if reservation.get("borrower_no") != user_no:
        raise HTTPException(status_code=403, detail="reservation not owned by user")
    return cancel_reservation(reservation_id)


@app.get("/api/users/{user_no}/unlock-requests")
def list_user_unlock_requests(user_no: str) -> dict:
    item = get_user_by_no(user_no)
    if not item:
        raise HTTPException(status_code=404, detail="user not found")
    return {"items": DB.query_all("SELECT * FROM unlock_requests WHERE borrower_no = ? ORDER BY created_at DESC", (user_no,))}


@app.get("/api/students/{student_no}/reservations")
def list_student_reservations(student_no: str) -> dict:
    item = get_user_by_no(student_no)
    if not item or item.get("role") != 'student':
        raise HTTPException(status_code=404, detail="student not found")
    return {"items": DB.query_all("SELECT * FROM reservations WHERE borrower_no = ? ORDER BY created_at DESC", (student_no,))}


@app.get("/api/users")
def list_users(role: str | None = Query(default=None)) -> dict:
    if role:
        items = DB.query_all("SELECT * FROM users WHERE role = ? ORDER BY user_no", (role,))
    else:
        items = DB.query_all("SELECT * FROM users ORDER BY user_no")
    return {"items": public_users(items)}


@app.post("/api/agent/managers/list")
def agent_list_managers(payload: dict = Body(default={})) -> dict:
    page_no = int(payload.get("pageNo", 1) or 1)
    page_size = 50
    rows = DB.query_all("SELECT * FROM users WHERE role = ? ORDER BY user_no", ('admin',))
    items = [
        {
            "id": row["id"],
            "name": row["user_name"],
            "no": row["user_no"],
            "faceImage": row.get("face_image_base64", ""),
            "userType": "1",
            "updateTime": row.get("updated_at", row.get("created_at", "")),
            "note": [],
        }
        for row in rows
    ]
    page_count = max(1, (len(items) + page_size - 1) // page_size)
    start = (page_no - 1) * page_size
    end = start + page_size
    return {"bizCode": "SUCCESS", "bizMsg": "/agent/managers/list success", "bizContent": {"managerList": items[start:end], "pageCount": page_count}}


@app.post("/api/agent/normal-users/list")
def agent_list_normal_users(payload: dict = Body(default={})) -> dict:
    page_no = int(payload.get("pageNo", 1) or 1)
    page_size = 50
    now_dt = parse_iso(iso_now()) or now_local()
    rows = DB.query_all(
        "SELECT r.*, u.face_image_base64, u.department FROM reservations r LEFT JOIN users u ON u.user_no = r.borrower_no WHERE r.reservation_status IN ('APPROVED','IN_USE') ORDER BY r.updated_at DESC"
    )
    aggregated: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not reservation_is_active_window(row, now_dt):
            continue
        user_no = row.get("borrower_no", "")
        if not user_no:
            continue
        entry = aggregated.setdefault(
            user_no,
            {
                "id": row.get("id", 0),
                "name": row.get("borrower_name", ""),
                "no": user_no,
                "faceImage": row.get("face_image_base64", ""),
                "userType": "0",
                "department": row.get("department", ""),
                "lockNos": [],
                "updateTime": row.get("updated_at", row.get("created_at", "")),
                "note": [],
                "cardNo": "",
                "fingerIndex": "",
                "openPassword": "",
            },
        )
        locker_no = str(row.get("locker_no", "") or "").strip()
        if locker_no and locker_no not in entry["lockNos"]:
            entry["lockNos"].append(locker_no)
        candidate_update = row.get("updated_at", row.get("created_at", ""))
        if str(candidate_update or "") > str(entry.get("updateTime", "") or ""):
            entry["updateTime"] = candidate_update
    items = []
    for index, entry in enumerate(aggregated.values(), start=1):
        items.append(
            {
                "id": index,
                "name": entry["name"],
                "no": entry["no"],
                "faceImage": entry["faceImage"],
                "userType": entry["userType"],
                "department": entry["department"],
                "lockNo": '-'.join(entry["lockNos"]),
                "updateTime": entry["updateTime"],
                "note": entry["note"],
                "cardNo": entry["cardNo"],
                "fingerIndex": entry["fingerIndex"],
                "openPassword": entry["openPassword"],
            }
        )
    page_count = max(1, (len(items) + page_size - 1) // page_size)
    start = (page_no - 1) * page_size
    end = start + page_size
    return {"bizCode": "SUCCESS", "bizMsg": "/agent/normal-users/list success", "bizContent": {"userList": items[start:end], "pageCount": page_count}}


@app.post("/api/cabinets")
def create_cabinet(payload: CabinetCreate) -> dict:
    now = iso_now()
    sid = f"SID_{uuid.uuid4().hex[:8].upper()}"
    DB.execute(
        "INSERT INTO cabinets (device_code, device_name, campus, building, room_no, local_ip, sid, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(device_code) DO UPDATE SET device_name=excluded.device_name, campus=excluded.campus, building=excluded.building, room_no=excluded.room_no, local_ip=excluded.local_ip, sid=COALESCE(cabinets.sid, excluded.sid), updated_at=excluded.updated_at",
        (payload.device_code, payload.device_name, payload.campus, payload.building, payload.room_no, payload.local_ip, sid, 'ACTIVE', now, now),
    )
    for index in range(1, payload.locker_count + 1):
        locker_no = f"{index:02d}"
        DB.execute(
            "INSERT OR IGNORE INTO lockers (device_code, locker_no, locker_status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (payload.device_code, locker_no, 'AVAILABLE', now, now),
        )
    cabinet = DB.query_one("SELECT * FROM cabinets WHERE device_code = ?", (payload.device_code,)) or {}
    emit_cloud_event("CABINET_UPSERT", payload.device_code, {
        "deviceCode": cabinet.get("device_code", ""),
        "deviceName": cabinet.get("device_name", ""),
        "roomNo": cabinet.get("room_no", ""),
        "localIp": cabinet.get("local_ip", ""),
        "sid": cabinet.get("sid", ""),
    })
    create_task(TASK_SEND_SID, payload.device_code, '', {"SID": cabinet.get("sid", sid)}, priority='HIGH', execute_after=now)
    create_task(TASK_FETCH_DEVICE_INFO, payload.device_code, '', {}, priority='HIGH', execute_after=now)
    create_task(TASK_SYNC_TIME, payload.device_code, '', {"serviceTime": now}, priority='HIGH', execute_after=now)
    return {"ok": True, "item": cabinet}


@app.get("/api/cabinets")
def list_cabinets() -> dict:
    return {"items": DB.query_all("SELECT * FROM cabinets ORDER BY device_code")}


@app.post("/api/blackout-periods")
def create_blackout_period(payload: BlackoutPeriodCreate) -> dict:
    start_dt = parse_iso(payload.start_time)
    end_dt = parse_iso(payload.end_time)
    if not start_dt or not end_dt:
        raise HTTPException(status_code=400, detail="invalid time format")
    if end_dt <= start_dt:
        raise HTTPException(status_code=400, detail="end_time must be after start_time")
    now = iso_now()
    DB.execute(
        "INSERT INTO blackout_periods (device_code, locker_no, start_time, end_time, reason, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (payload.device_code, payload.locker_no, to_iso(start_dt), to_iso(end_dt), payload.reason, payload.created_by, now),
    )
    return {"ok": True}


@app.get("/api/blackout-periods")
def list_blackout_periods() -> dict:
    return {"items": DB.query_all("SELECT * FROM blackout_periods ORDER BY created_at DESC")}


@app.delete("/api/blackout-periods/{bp_id}")
def delete_blackout_period(bp_id: int) -> dict:
    existing = DB.query_one("SELECT * FROM blackout_periods WHERE id = ?", (bp_id,))
    if not existing:
        raise HTTPException(status_code=404, detail="blackout period not found")
    DB.execute("DELETE FROM blackout_periods WHERE id = ?", (bp_id,))
    return {"ok": True}


@app.post("/api/reservations")
def create_reservation(payload: ReservationCreate) -> dict:
    borrower = DB.query_one("SELECT * FROM users WHERE user_no = ?", (payload.borrower_no,))
    if not borrower:
        raise HTTPException(status_code=404, detail="borrower not found")
    cabinet = DB.query_one("SELECT * FROM cabinets WHERE device_code = ?", (payload.device_code,))
    if not cabinet:
        raise HTTPException(status_code=404, detail="cabinet not found")
    locker = DB.query_one("SELECT * FROM lockers WHERE device_code = ? AND locker_no = ?", (payload.device_code, payload.locker_no))
    if not locker:
        raise HTTPException(status_code=404, detail="locker not found")
    start_dt = parse_iso(payload.start_time)
    end_dt = parse_iso(payload.end_time)
    if not start_dt or not end_dt:
        raise HTTPException(status_code=400, detail="invalid reservation time")
    if end_dt <= start_dt:
        raise HTTPException(status_code=400, detail="end_time must be after start_time")
    ensure_borrower_has_face(borrower)
    # --- blackout period check ---
    blackouts = DB.query_all(
        "SELECT * FROM blackout_periods WHERE (device_code = '' OR device_code = ?) AND (locker_no = '' OR locker_no = ?)",
        (payload.device_code, payload.locker_no),
    )
    res_start = to_iso(start_dt)
    res_end = to_iso(end_dt)
    for bp in blackouts:
        if res_start < bp["end_time"] and res_end > bp["start_time"]:
            reason = bp.get("reason") or "管理员设定的禁止预约时段"
            raise HTTPException(
                status_code=400,
                detail=f"该时段禁止预约：{reason}（{bp['start_time']} ~ {bp['end_time']}）",
            )
    # --- end blackout check ---
    reservation_id = f"res_{uuid.uuid4().hex[:10]}"
    now = iso_now()
    initial_status = 'APPROVED' if borrower.get("role") == 'student' else 'PENDING_APPROVAL'
    approved_by = 'system_auto' if borrower.get("role") == 'student' else None
    approved_at = now if borrower.get("role") == 'student' else None
    DB.execute(
        "INSERT INTO reservations (reservation_id, borrower_no, borrower_name, borrower_role, device_code, locker_no, start_time, end_time, purpose, reservation_status, approved_by, approved_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (reservation_id, payload.borrower_no, borrower["user_name"], borrower["role"], payload.device_code, payload.locker_no, to_iso(start_dt), to_iso(end_dt), payload.purpose, initial_status, approved_by, approved_at, now, now),
    )
    DB.execute(
        "INSERT INTO reservation_audit (reservation_id, action_type, operator_no, remark, created_at) VALUES (?, ?, ?, ?, ?)",
        (reservation_id, 'CREATE', payload.borrower_no, payload.purpose, now),
    )
    emit_cloud_event("RESERVATION_CREATED", reservation_id, {
        "reservationId": reservation_id,
        "borrowerNo": payload.borrower_no,
        "deviceCode": payload.device_code,
        "lockerNo": payload.locker_no,
        "startTime": to_iso(start_dt),
        "endTime": to_iso(end_dt),
        "purpose": payload.purpose,
        "status": initial_status,
    })
    if borrower.get("role") == 'student':
        item = approve_reservation_internal(reservation_id, approved_by='system_auto', audit_action='AUTO_APPROVE')
        return {"ok": True, "item": item, "autoApproved": True}
    return {"ok": True, "item": DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)), "autoApproved": False}


@app.get("/api/reservations")
def list_reservations() -> dict:
    return {"items": DB.query_all("SELECT * FROM reservations ORDER BY created_at DESC")}


@app.get("/api/reservations/{reservation_id}")
def get_reservation(reservation_id: str) -> dict:
    item = DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,))
    if not item:
        raise HTTPException(status_code=404, detail="not found")
    return {"item": item}


@app.post("/api/reservations/{reservation_id}/approve")
def approve_reservation(reservation_id: str) -> dict:
    item = approve_reservation_internal(reservation_id, approved_by='admin', audit_action='APPROVE')
    return {"ok": True, "item": item}


@app.post("/api/reservations/{reservation_id}/cancel")
def cancel_reservation(reservation_id: str) -> dict:
    item = DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,))
    if not item:
        raise HTTPException(status_code=404, detail="not found")
    DB.execute("UPDATE reservations SET reservation_status = ?, updated_at = ? WHERE reservation_id = ?", (STATUS_CANCELLED, iso_now(), reservation_id))
    if item["reservation_status"] in ('APPROVED', 'IN_USE'):
        ensure_immediate_revoke(item)
    DB.execute("UPDATE reservation_reminders SET send_status = ?, updated_at = ? WHERE reservation_id = ? AND send_status = ?", (STATUS_SKIPPED, iso_now(), reservation_id, STATUS_PENDING))
    emit_cloud_event("RESERVATION_CANCELLED", reservation_id, {
        "reservationId": reservation_id,
        "borrowerNo": item.get("borrower_no", ""),
        "deviceCode": item.get("device_code", ""),
        "lockerNo": item.get("locker_no", ""),
        "status": STATUS_CANCELLED,
    })
    return {"ok": True}


@app.post("/api/unlock")
def create_unlock_request(payload: UnlockRequestCreate) -> dict:
    borrower = DB.query_one("SELECT * FROM users WHERE user_no = ?", (payload.borrower_no,))
    if not borrower:
        raise HTTPException(status_code=404, detail="borrower not found")
    cabinet = DB.query_one("SELECT * FROM cabinets WHERE device_code = ?", (payload.device_code,))
    if not cabinet:
        raise HTTPException(status_code=404, detail="cabinet not found")
    locker = DB.query_one("SELECT * FROM lockers WHERE device_code = ? AND locker_no = ?", (payload.device_code, payload.locker_no))
    if not locker:
        raise HTTPException(status_code=404, detail="locker not found")
    allow_direct_unlock = payload.force or borrower.get("role") in {'teacher', 'admin'}
    if not allow_direct_unlock:
        current = parse_iso(iso_now())
        reservations = DB.query_all(
            "SELECT * FROM reservations WHERE borrower_no = ? AND device_code = ? AND locker_no = ? AND reservation_status IN ('APPROVED', 'IN_USE') ORDER BY created_at DESC",
            (payload.borrower_no, payload.device_code, payload.locker_no),
        )
        valid = False
        for item in reservations:
            start = parse_iso(item["start_time"])
            end = parse_iso(item["end_time"])
            if start and end and current and start <= current <= end:
                valid = True
                break
        if not valid:
            raise HTTPException(status_code=403, detail="no active approved reservation")
    unlock_request_id = f"unlock_{uuid.uuid4().hex[:10]}"
    now = iso_now()
    DB.execute(
        "INSERT INTO unlock_requests (unlock_request_id, borrower_no, device_code, locker_no, request_status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (unlock_request_id, payload.borrower_no, payload.device_code, payload.locker_no, STATUS_PENDING, now, now),
    )
    task_id = create_task(TASK_OPEN_LOCK, payload.device_code, payload.locker_no, {"borrowerNo": payload.borrower_no, "operatorRole": payload.operator_role}, unlock_request_id=unlock_request_id, priority='HIGH', execute_after=now)
    emit_cloud_event("UNLOCK_REQUEST_CREATED", unlock_request_id, {
        "unlockRequestId": unlock_request_id,
        "borrowerNo": payload.borrower_no,
        "deviceCode": payload.device_code,
        "lockerNo": payload.locker_no,
        "taskId": task_id,
        "status": STATUS_PENDING,
    })
    return {"ok": True, "taskId": task_id, "unlockRequestId": unlock_request_id}


@app.get("/api/unlock/{task_id}")
def get_unlock_task(task_id: str) -> dict:
    item = DB.query_one("SELECT * FROM device_tasks WHERE task_id = ?", (task_id,))
    if not item:
        raise HTTPException(status_code=404, detail="not found")
    return {"item": item}


@app.get("/api/logs/open-lock")
def open_lock_logs() -> dict:
    return {"items": DB.query_all("SELECT * FROM open_lock_records_cloud ORDER BY received_at DESC LIMIT 200")}


@app.get("/api/logs/device-sync")
def device_sync_logs() -> dict:
    return {"items": DB.query_all("SELECT * FROM device_tasks ORDER BY created_at DESC LIMIT 200")}


@app.get("/api/export/open-lock.csv")
def export_open_lock() -> Response:
    rows = DB.query_all("SELECT * FROM open_lock_records_cloud ORDER BY received_at DESC")
    return Response(dicts_to_csv_bytes(rows), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=open-lock.csv"})


@app.get("/api/export/device-sync.csv")
def export_device_sync() -> Response:
    rows = DB.query_all("SELECT * FROM device_tasks ORDER BY created_at DESC")
    return Response(dicts_to_csv_bytes(rows), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=device-sync.csv"})


@app.get("/api/export/reservations.csv")
def export_reservations() -> Response:
    rows = DB.query_all("SELECT * FROM reservations ORDER BY created_at DESC")
    return Response(dicts_to_csv_bytes(rows), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=reservations.csv"})


@app.get("/api/notifications/templates")
def list_templates() -> dict:
    return {"items": DB.query_all("SELECT * FROM notification_templates ORDER BY template_code")}


@app.post("/api/notifications/templates")
def create_template(payload: NotificationTemplatePayload) -> dict:
    now = iso_now()
    DB.execute(
        "INSERT INTO notification_templates (template_code, channel_type, template_name, subject_template, content_template, is_enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(template_code) DO UPDATE SET channel_type=excluded.channel_type, template_name=excluded.template_name, subject_template=excluded.subject_template, content_template=excluded.content_template, is_enabled=excluded.is_enabled, updated_at=excluded.updated_at",
        (payload.template_code, payload.channel_type, payload.template_name, payload.subject_template, payload.content_template, payload.is_enabled, now, now),
    )
    return {"ok": True}


@app.put("/api/notifications/templates/{template_id}")
def update_template(template_id: int, payload: NotificationTemplatePayload) -> dict:
    DB.execute(
        "UPDATE notification_templates SET template_code = ?, channel_type = ?, template_name = ?, subject_template = ?, content_template = ?, is_enabled = ?, updated_at = ? WHERE id = ?",
        (payload.template_code, payload.channel_type, payload.template_name, payload.subject_template, payload.content_template, payload.is_enabled, iso_now(), template_id),
    )
    return {"ok": True}


@app.get("/api/notifications/logs")
def list_notification_logs() -> dict:
    return {"items": DB.query_all("SELECT * FROM notification_logs ORDER BY created_at DESC LIMIT 200")}


@app.get("/api/notifications/settings")
def get_notification_settings() -> dict:
    return {"item": DB.query_one("SELECT * FROM notification_settings LIMIT 1")}


@app.put("/api/notifications/settings")
def update_notification_settings(payload: NotificationSettingsPayload) -> dict:
    current = DB.query_one("SELECT * FROM notification_settings LIMIT 1")
    if current:
        DB.execute(
            "UPDATE notification_settings SET sms_enabled = ?, email_enabled = ?, default_remind_minutes_before_end = ?, retry_policy_json = ?, updated_at = ? WHERE id = ?",
            (payload.sms_enabled, payload.email_enabled, payload.default_remind_minutes_before_end, payload.retry_policy_json, iso_now(), current["id"]),
        )
    else:
        DB.execute(
            "INSERT INTO notification_settings (sms_enabled, email_enabled, default_remind_minutes_before_end, retry_policy_json, updated_at) VALUES (?, ?, ?, ?, ?)",
            (payload.sms_enabled, payload.email_enabled, payload.default_remind_minutes_before_end, payload.retry_policy_json, iso_now()),
        )
    return {"ok": True}


@app.post("/api/agent/register")
def agent_register(payload: AgentRegister) -> dict:
    now = iso_now()
    DB.execute(
        "INSERT INTO agent_registry (agent_code, site_code, version, ip, hostname, status, last_heartbeat_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(agent_code) DO UPDATE SET site_code=excluded.site_code, version=excluded.version, ip=excluded.ip, hostname=excluded.hostname, status=excluded.status, last_heartbeat_at=excluded.last_heartbeat_at, updated_at=excluded.updated_at",
        (payload.agent_code, payload.site_code, payload.version, payload.ip, payload.hostname, 'ONLINE', now, now, now),
    )
    return {"ok": True}


@app.post("/api/agent/heartbeat")
def agent_heartbeat(payload: AgentHeartbeat) -> dict:
    now = iso_now()
    DB.execute("INSERT INTO agent_heartbeats (agent_code, payload_json, created_at) VALUES (?, ?, ?)", (payload.agent_code, payload.model_dump_json(), now))
    DB.execute("UPDATE agent_registry SET status = ?, last_heartbeat_at = ?, updated_at = ? WHERE agent_code = ?", (payload.status, now, now, payload.agent_code))
    return {"ok": True, "serverTime": now}


@app.post("/api/agent/sync/pull")
def agent_sync_pull(payload: AgentSyncPullRequest) -> dict:
    reconcile_reservation_device_tasks()
    event_rows = DB.query_all(
        "SELECT * FROM cloud_events WHERE id > ? ORDER BY id LIMIT ?",
        (payload.cursor, payload.max_events),
    )
    task_types = set(payload.task_types or [])
    due = DB.query_all(
        "SELECT * FROM device_tasks WHERE status = ? AND execute_after <= ? ORDER BY CASE priority WHEN 'HIGH' THEN 0 ELSE 1 END, created_at LIMIT 200",
        (STATUS_PENDING, iso_now()),
    )
    selected_tasks: list[dict] = []
    for item in due:
        if task_types and item["task_type"] not in task_types:
            continue
        selected_tasks.append(item)
        if len(selected_tasks) >= payload.max_tasks:
            break
    now = iso_now()
    for item in selected_tasks:
        DB.execute(
            "UPDATE device_tasks SET status = ?, claimed_by = ?, claimed_at = ?, updated_at = ? WHERE task_id = ?",
            (STATUS_CLAIMED, payload.agent_code, now, now, item["task_id"]),
        )
    refreshed_tasks = [serialize_task_row(DB.query_one("SELECT * FROM device_tasks WHERE task_id = ?", (item["task_id"],))) for item in selected_tasks]
    return {
        "ok": True,
        "serverTime": now,
        "nextCursor": max([payload.cursor] + [int(item.get("id", 0)) for item in event_rows]),
        "events": [
            {
                "eventId": item["id"],
                "eventType": item["event_type"],
                "entityId": item.get("entity_id", ""),
                "payload": json.loads(item.get("payload_json") or "{}"),
                "createdAt": item.get("created_at", ""),
            }
            for item in event_rows
        ],
        "tasks": [item for item in refreshed_tasks if item],
    }


@app.post("/api/agent/tasks/pull")
def agent_tasks_pull(payload: TaskPullRequest) -> dict:
    reconcile_reservation_device_tasks()
    due = DB.query_all("SELECT * FROM device_tasks WHERE status = ? AND execute_after <= ? ORDER BY CASE priority WHEN 'HIGH' THEN 0 ELSE 1 END, created_at LIMIT 100", (STATUS_PENDING, iso_now()))
    task_types = set(payload.task_types or payload.capabilities or [])
    selected = []
    for item in due:
        if task_types and item["task_type"] not in task_types:
            continue
        selected.append(item)
        if len(selected) >= payload.max_tasks:
            break
    for item in selected:
        DB.execute("UPDATE device_tasks SET status = ?, claimed_by = ?, claimed_at = ?, updated_at = ? WHERE task_id = ?", (STATUS_CLAIMED, payload.agent_code, iso_now(), iso_now(), item["task_id"]))
    refreshed = [DB.query_one("SELECT * FROM device_tasks WHERE task_id = ?", (item["task_id"],)) for item in selected]
    for item in refreshed:
        if item:
            item["payload"] = json.loads(item["payload_json"] or "{}")
    return {"items": refreshed}


@app.post("/api/agent/tasks/{task_id}/result")
def agent_task_result(task_id: str, payload: TaskResultPayload) -> dict:
    task = DB.query_one("SELECT * FROM device_tasks WHERE task_id = ?", (task_id,))
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    DB.execute(
        "UPDATE device_tasks SET status = ?, result_code = ?, result_msg = ?, finished_at = ?, updated_at = ? WHERE task_id = ?",
        (payload.exec_status, payload.result_code, payload.result_msg, iso_now(), iso_now(), task_id),
    )
    if payload.exec_status == "SUCCESS" and task.get("task_type") == TASK_REVOKE_USER and task.get("reservation_id"):
        DB.execute(
            "UPDATE device_tasks SET status = ?, updated_at = ? WHERE reservation_id = ? AND task_type = ? AND status = ? AND task_id != ?",
            (STATUS_CANCELLED, iso_now(), task["reservation_id"], TASK_REVOKE_USER, STATUS_PENDING, task_id),
        )
    if task.get("unlock_request_id"):
        DB.execute("UPDATE unlock_requests SET request_status = ?, updated_at = ? WHERE unlock_request_id = ?", (payload.exec_status, iso_now(), task["unlock_request_id"]))
    return {"ok": True}


@app.post("/api/agent/device-records/batch")
def agent_device_records(payload: DeviceRecordsBatch) -> dict:
    for record in payload.records:
        operator_value = record.get("operator_type")
        if operator_value is None:
            operator_value = record.get("operatorType")
        normalized_operator = int(operator_value) if operator_value is not None else 0
        normalized = {
            "record_id": record.get("record_id") or record.get("recordId") or uuid.uuid4().hex,
            "device_code": record.get("device_code") or record.get("deviceName") or "",
            "locker_no": record.get("locker_no") or record.get("openLockNo") or record.get("lockNo") or "",
            "user_no": record.get("user_no") or record.get("userNo") or "",
            "operator_type": normalized_operator,
            "open_type": str(record.get("open_type") or record.get("openType") or "0"),
            "record_source": record.get("record_source") or "DEVICE",
            "record_time": to_iso(record.get("record_time") or record.get("regTime") or iso_now()),
        }
        exists = DB.query_one("SELECT id FROM open_lock_records_cloud WHERE record_id = ? LIMIT 1", (normalized["record_id"],))
        if exists:
            continue
        DB.execute(
            "INSERT INTO open_lock_records_cloud (record_id, device_code, locker_no, user_no, operator_type, open_type, record_source, record_time, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (normalized["record_id"], normalized["device_code"], normalized["locker_no"], normalized["user_no"], normalized["operator_type"], normalized["open_type"], normalized["record_source"], normalized["record_time"], iso_now()),
        )
        DB.execute("INSERT INTO device_record_inbox (agent_code, record_type, payload_json, created_at) VALUES (?, ?, ?, ?)", (payload.agent_code, 'UPLOAD_RECORD', json.dumps(record, ensure_ascii=False), iso_now()))
        apply_record_to_reservation(normalized)
    return {"ok": True, "count": len(payload.records)}


@app.post("/api/agent/device-status/batch")
def agent_device_status(payload: dict = Body(...)) -> dict:
    DB.execute("INSERT INTO device_status_inbox (agent_code, payload_json, created_at) VALUES (?, ?, ?)", (payload.get("agent_code", ""), json.dumps(payload, ensure_ascii=False), iso_now()))
    return {"ok": True}


@app.post("/api/agent/device-events/batch")
def agent_device_events(payload: dict = Body(...)) -> dict:
    agent_code = payload.get("agent_code", "")
    events = payload.get("events", []) or []
    for event in events:
        DB.execute(
            "INSERT INTO device_event_logs (agent_code, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
            (agent_code, event.get("event_type", "UNKNOWN"), json.dumps(event, ensure_ascii=False), iso_now()),
        )
    return {"ok": True, "count": len(events)}
