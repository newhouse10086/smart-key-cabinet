import importlib
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

from shared.timeutils import iso_now, now_local, parse_iso, to_iso


def load_cloud_module(db_path: str):
    os.environ["CLOUD_DB_PATH"] = db_path
    if "apps.cloud.main" in sys.modules:
        del sys.modules["apps.cloud.main"]
    try:
        module = importlib.import_module("apps.cloud.main")
        importlib.reload(module)
        module.init_db()
        return module
    except ModuleNotFoundError as exc:
        raise unittest.SkipTest(f"missing dependency: {exc}")


class CloudBehaviorTests(unittest.TestCase):
    def test_student_register_requires_sms(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            cloud = load_cloud_module(os.path.join(temp_dir, "cloud.db"))
            payload = cloud.StudentRegisterPayload(
                student_no="S001",
                student_name="Test Student",
                email="student@example.com",
                phone="13800000000",
                department="CS",
                face_image_base64="abc",
                password="pass123",
                sms_code="0000",
            )
            with mock.patch.object(cloud, "check_sms_verify_code", return_value=False):
                with self.assertRaises(cloud.HTTPException) as context:
                    cloud.student_register(payload)
            self.assertEqual(context.exception.status_code, 400)

    def test_reconcile_cancels_pending_revoke_for_active_reservation(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            cloud = load_cloud_module(os.path.join(temp_dir, "cloud.db"))
            now_dt = parse_iso(iso_now()) or now_local()
            start_time = to_iso(now_dt - timedelta(hours=1))
            end_time = to_iso(now_dt + timedelta(hours=2))
            now_iso = iso_now()
            cloud.DB.execute(
                "INSERT INTO users (user_no, user_name, role, email, phone, department, face_image_base64, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("S010", "Test Student", "student", "student@example.com", "13800000000", "CS", "face", "", now_iso, now_iso),
            )
            cloud.DB.execute(
                "INSERT INTO reservations (reservation_id, borrower_no, borrower_name, borrower_role, device_code, locker_no, start_time, end_time, purpose, reservation_status, approved_by, approved_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "res_reconcile_1",
                    "S010",
                    "Test Student",
                    "student",
                    "DEV010",
                    "01",
                    start_time,
                    end_time,
                    "",
                    "APPROVED",
                    "admin",
                    now_iso,
                    now_iso,
                    now_iso,
                ),
            )
            cloud.create_task(
                cloud.TASK_REVOKE_USER,
                "DEV010",
                "01",
                {"borrowerNo": "S010"},
                reservation_id="res_reconcile_1",
                priority="HIGH",
                execute_after=end_time,
            )

            cloud.reconcile_reservation_device_tasks()

            revoke_task = cloud.DB.query_one(
                "SELECT * FROM device_tasks WHERE reservation_id = ? AND task_type = ? ORDER BY id DESC LIMIT 1",
                ("res_reconcile_1", cloud.TASK_REVOKE_USER),
            )
            self.assertEqual(revoke_task["status"], cloud.STATUS_CANCELLED)

    def test_immediate_revoke_cancels_scheduled(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            cloud = load_cloud_module(os.path.join(temp_dir, "cloud.db"))
            now_dt = parse_iso(iso_now()) or now_local()
            start_time = to_iso(now_dt - timedelta(hours=1))
            end_time = to_iso(now_dt + timedelta(hours=1))
            reservation_id = "res_test_1"
            cloud.DB.execute(
                "INSERT INTO reservations (reservation_id, borrower_no, borrower_name, borrower_role, device_code, locker_no, start_time, end_time, purpose, reservation_status, approved_by, approved_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    reservation_id,
                    "S001",
                    "Test Student",
                    "student",
                    "DEV001",
                    "01",
                    start_time,
                    end_time,
                    "",
                    "IN_USE",
                    "admin",
                    iso_now(),
                    iso_now(),
                    iso_now(),
                ),
            )
            scheduled_time = to_iso(now_dt + timedelta(hours=2))
            cloud.create_task(
                cloud.TASK_REVOKE_USER,
                "DEV001",
                "01",
                {"borrowerNo": "S001"},
                reservation_id=reservation_id,
                priority="HIGH",
                execute_after=scheduled_time,
            )
            reservation = cloud.DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,))
            cloud.ensure_immediate_revoke(reservation)
            tasks = cloud.DB.query_all(
                "SELECT * FROM device_tasks WHERE reservation_id = ? AND task_type = ?",
                (reservation_id, cloud.TASK_REVOKE_USER),
            )
            pending = [task for task in tasks if task["status"] == cloud.STATUS_PENDING]
            self.assertEqual(len(pending), 1)
            execute_after_dt = parse_iso(pending[0]["execute_after"]) or now_local()
            self.assertTrue(execute_after_dt <= (parse_iso(iso_now()) or now_local()))
            self.assertEqual(len(tasks), 1)

    def test_immediate_revoke_dedupes_pending(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            cloud = load_cloud_module(os.path.join(temp_dir, "cloud.db"))
            now_dt = parse_iso(iso_now()) or now_local()
            start_time = to_iso(now_dt - timedelta(hours=1))
            end_time = to_iso(now_dt + timedelta(hours=1))
            reservation_id = "res_test_2"
            cloud.DB.execute(
                "INSERT INTO reservations (reservation_id, borrower_no, borrower_name, borrower_role, device_code, locker_no, start_time, end_time, purpose, reservation_status, approved_by, approved_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    reservation_id,
                    "S002",
                    "Test Student",
                    "student",
                    "DEV001",
                    "02",
                    start_time,
                    end_time,
                    "",
                    "IN_USE",
                    "admin",
                    iso_now(),
                    iso_now(),
                    iso_now(),
                ),
            )
            immediate_time = to_iso(now_dt - timedelta(minutes=1))
            cloud.create_task(
                cloud.TASK_REVOKE_USER,
                "DEV001",
                "02",
                {"borrowerNo": "S002"},
                reservation_id=reservation_id,
                priority="HIGH",
                execute_after=immediate_time,
            )
            reservation = cloud.DB.query_one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,))
            cloud.ensure_immediate_revoke(reservation)
            tasks = cloud.DB.query_all(
                "SELECT * FROM device_tasks WHERE reservation_id = ? AND task_type = ?",
                (reservation_id, cloud.TASK_REVOKE_USER),
            )
            self.assertEqual(len(tasks), 1)

    def test_process_due_email_reminders(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            cloud = load_cloud_module(os.path.join(temp_dir, "cloud.db"))
            now_iso = iso_now()
            cloud.DB.execute(
                "INSERT INTO users (user_no, user_name, role, email, phone, department, face_image_base64, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("S003", "Test Student", "student", "student@example.com", "13800000000", "CS", "", "", now_iso, now_iso),
            )
            cloud.DB.execute(
                "INSERT INTO reservations (reservation_id, borrower_no, borrower_name, borrower_role, device_code, locker_no, start_time, end_time, purpose, reservation_status, approved_by, approved_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "res_test_3",
                    "S003",
                    "Test Student",
                    "student",
                    "DEV002",
                    "03",
                    now_iso,
                    now_iso,
                    "",
                    "APPROVED",
                    "admin",
                    now_iso,
                    now_iso,
                    now_iso,
                ),
            )
            cloud.DB.execute(
                "INSERT INTO reservation_reminders (reservation_id, teacher_no, device_code, locker_no, channel_type, trigger_at, send_status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("res_test_3", "S003", "DEV002", "03", "EMAIL", now_iso, cloud.STATUS_PENDING, now_iso, now_iso),
            )
            sent = []

            def stub_send_email(to_addr, subject, body):
                sent.append((to_addr, subject, body))
                return ("SENT", "stub")

            cloud.process_due_email_reminders(send_email=stub_send_email, now_iso=now_iso)
            reminder = cloud.DB.query_one(
                "SELECT * FROM reservation_reminders WHERE reservation_id = ?",
                ("res_test_3",),
            )
            self.assertEqual(reminder["send_status"], "SENT")
            self.assertTrue(sent)


if __name__ == "__main__":
    unittest.main()
