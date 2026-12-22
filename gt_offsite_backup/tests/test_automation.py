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
        for method in (other.action_preview, other._run_once if hasattr(other, "_run_once") else other._cron_monitor,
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

