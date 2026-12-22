from datetime import datetime, timedelta
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests.common import TransactionCase, new_test_user

from ..models.automation import next_slot
from ..services import engine


class TestAutomation(TransactionCase):
    def setUp(self):
        super().setUp()
        self.cfg = self.env["gt.backup.config"].with_user(self.env.ref("base.user_admin")).create(
            dict(name="Daily test", backup_enabled=True))

    def test_calendar(self):
        now = datetime(2026, 12, 20, 2)
        self.assertEqual(next_slot(now, 2, 0), datetime(2026, 12, 21, 2))
        self.assertEqual(next_slot(now, 1, 59, 6), datetime(2026, 12, 27, 1, 59))
        self.assertEqual(next_slot(now, 2, 1, 6), datetime(2026, 12, 20, 2, 1))
        self.assertFalse(self.cfg.next_scheduled_at or self.cfg.schedule_enabled or self.cfg.retention_enabled
                         or self.cfg.notification_enabled or self.cfg.automatic_retry_enabled)
        self.assertFalse(self.env.ref("gt_offsite_backup.cron_monitor").active)

    def test_validation(self):
        for key, value in dict(schedule_hour=24, schedule_minute=-1, maximum_retry_attempts=6,
                               local_minimum_verified_copies=0, remote_retention_days=-1,
                               maximum_backup_age_hours=0, minimum_free_space_bytes=-1).items():
            with self.subTest(key=key), self.assertRaises(ValidationError), self.cr.savepoint():
                self.cfg.write({key: value})

    def test_authority(self):
        user = new_test_user(self.env, login="monitor_user", groups="base.group_user")
        other = self.cfg.with_user(user)
        for method in (other.action_preview, other._cron_monitor,
                       self.env["gt.backup.run"].with_user(user)._run_once,
                       lambda: other.write({"schedule_enabled": True}),
                       lambda: other.write({"notification_enabled": True}),
                       lambda: self.cfg.write({"incident": "fake"}),
                       lambda: self.cfg.write({"notification_user_ids": [(1, user.id, {"name": "bad"})]})):
            with self.assertRaises(AccessError):
                method()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.cfg.write({"notification_user_ids": [(6, 0, user.ids)]})

    @patch.object(engine, "destination", return_value="synthetic")
    def test_catch_up(self, root):
        cfg = self.cfg
        cfg.write({"schedule_enabled": True})
        due = cfg.next_scheduled_at
        now = due + timedelta(days=8, hours=4)
        cfg._dispatch(now)
        cfg._dispatch(now)
        self.assertEqual(cfg.missed_schedule_count, 9)
        self.assertEqual(cfg.next_scheduled_at, due + timedelta(days=9))
        run = cfg.last_run_id
        self.assertEqual(run.trigger_type, "catch_up")
        self.assertEqual(run.scheduled_at, due + timedelta(days=8))
        self.assertEqual(cfg.action_request()["res_id"], run.id)
        cfg.write({"schedule_enabled": False})
        self.assertFalse(cfg.next_scheduled_at)
        self.assertEqual(run.scheduled_at, due + timedelta(days=8))


    @patch.object(engine, "destination", return_value="synthetic")
    def test_incident(self, root):
        cfg = self.cfg
        user = self.env.ref("base.user_admin")
        user.email = "synthetic@example.invalid"
        cfg.write(dict(notification_enabled=True, notification_user_ids=[(6, 0, user.ids)]))
        mail = self.env["mail.mail"]
        domain = [("subject", "like", "[Backup]")]
        count = mail.search_count(domain)
        now = datetime(2026, 12, 20, 2)
        cfg._record_test(monitoring_since=now - timedelta(days=3))
        sample = dict(free_bytes=10**12, needed=0, storage_warning=False)
        with patch.object(type(mail), "create", side_effect=ValueError("SECRET_CANARY_160")):
            cfg._monitor(now, sample)
        self.assertFalse(cfg.incident)
        self.assertIn("Queue failed", cfg.mail_status)
        for _ in range(2):
            cfg._monitor(now, sample)
        self.assertEqual(cfg.incident, "Overdue")
        self.assertEqual(mail.search_count(domain), count + 1)
        self.assertEqual(mail.search(domain, limit=1).state, "outgoing")
        self.assertNotIn("SECRET_CANARY_160", cfg.mail_status)
        self.assertEqual(cfg.backup_health_state, "Critical")

    @patch.object(engine, "destination", return_value="synthetic")
    def test_retry_policy(self, root):
        cfg = self.cfg
        cfg.write(dict(automatic_retry_enabled=True, maximum_retry_attempts=1))
        run = self.env["gt.backup.run"].with_user(cfg.env.user).browse(cfg.action_request()["res_id"])
        now = datetime(2026, 12, 20, 2)
        for code in ("SSH_HOST_KEY_UNKNOWN", "SSH_HOST_KEY_CHANGED", "SSH_AUTHENTICATION_FAILED",
                     "REMOTE_CHECKSUM_MISMATCH", "REMOTE_ARTIFACT_CONFLICT", "REMOTE_PATH_UNSAFE"):
            run._finish_transfer("remote_failed", now, code)
            self.assertFalse(run.next_retry_at)
        run._finish_transfer("publication_uncertain", now, "SSH_CONNECTION_FAILED")
        self.assertFalse(run.next_retry_at)
        run._finish_transfer("remote_failed", now, "SSH_CONNECTION_FAILED")
        self.assertEqual(run.next_retry_at, now + timedelta(minutes=15))
        run._remote(automatic_attempts=1)
        run._finish_transfer("remote_failed", now, "REMOTE_TRANSFER_TIMEOUT")
        self.assertTrue(run.retry_exhausted)
        self.assertFalse(run.next_retry_at)

