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


    @patch.object(engine, "destination", return_value="synthetic")
    def test_policy_holds_and_interrupted_deletion(self, root):
        cfg = self.cfg
        cfg.write(dict(local_minimum_verified_copies=1, local_retention_days=1))
        runs = self.env["gt.backup.run"].with_user(cfg.env.user)
        now = datetime(2026, 12, 20, 2)
        for days in (8, 2):
            run = runs.browse(cfg.action_request()["res_id"])
            run._remote(state="local_verified", local_availability="available", queue_slot=False,
                        snapshot_started_at=now - timedelta(days=days))
        domain, keep, eligible, cutoff = cfg._plan("local", now)
        old = runs.search(eligible)
        self.assertEqual(len(old), 1)
        self.assertEqual(keep, run)
        self.assertEqual(runs.search_count(domain), 2)
        old._remote(snapshot_started_at=cutoff)
        self.assertFalse(runs.search(eligible))
        old._remote(snapshot_started_at=cutoff - timedelta(seconds=1), destination_reference="fixture")
        for state in ("active", "publication_uncertain", "remote_failed", "queued"):
            old._remote(remote_verification_status=state)
            self.assertFalse(runs.search(eligible))
        old._remote(remote_verification_status="offsite_verified", next_retry_at=now)
        self.assertFalse(runs.search(eligible))
        old._remote(next_retry_at=False, database_name="other")
        self.assertFalse(runs.search(eligible))
        old._remote(database_name=self.cr.dbname)
        old._observe("local", "deletion_pending", "Simulated interruption")
        with patch.object(type(old), "_verify_copy", side_effect=engine.Failure("LOCAL_ARTIFACT_MISSING")):
            old._reconcile_delete("local")
        self.assertEqual(old.local_availability, "missing")
        self.assertTrue(old.local_intent)
        self.assertEqual(old.state, "local_verified")
        self.assertFalse(runs.search(eligible))

    @patch.object(engine, "destination", return_value="synthetic")
    def test_health_age(self, root):
        cfg = self.cfg
        now = datetime(2026, 12, 20, 2)
        runs = self.env["gt.backup.run"].with_user(cfg.env.user)
        good = runs.browse(cfg.action_request()["res_id"])
        good._remote(state="local_verified", local_availability="available", queue_slot=False,
                     snapshot_started_at=now - timedelta(hours=12), finished_at=now)
        sample = dict(free_bytes=10**12, needed=0)
        cfg._monitor(now, sample)
        self.assertEqual(cfg.backup_health_state, "Healthy")
        self.assertEqual(cfg.age_hours, 12)
        bad = runs.browse(cfg.action_request()["res_id"])
        bad._transition("failed", dict(error_code="INTERRUPTED"))
        cfg._monitor(now, sample)
        self.assertEqual(cfg.backup_health_state, "Warning")
        cfg._monitor(now + timedelta(days=2), sample)
        self.assertEqual(cfg.overdue_hours, 12)
        self.assertEqual(cfg.backup_health_state, "Critical")
        good._observe("local", "missing", "Removed outside retention")
        cfg._monitor(now, sample)
        self.assertFalse(cfg.protection_snapshot)
        self.assertNotEqual(cfg.backup_health_state, "Healthy")

    @patch.object(engine, "destination", return_value="synthetic")
    def test_recipient_escalation(self, root):
        cfg = self.cfg
        first = self.env.ref("base.user_admin")
        first.email = "one@example.invalid"
        second = new_test_user(self.env, login="incident_admin", email="two@example.invalid",
                               groups="base.group_system")
        cfg.write(dict(notification_enabled=True, notification_user_ids=[(6, 0, first.ids)]))
        mail = self.env["mail.mail"]
        domain = [("subject", "like", "[Backup]")]
        start = mail.search_count(domain)
        run = self.env["gt.backup.run"].with_user(first).browse(cfg.action_request()["res_id"])
        run._remote(state="local_verified", queue_slot=False, snapshot_started_at=datetime(2026, 1, 1))
        cfg._notify(["Storage"], "Warning", run)
        cfg.write(dict(notification_user_ids=[(4, second.id)]))
        for _ in range(2):
            cfg._notify(["Storage"], "Warning", run)
        self.assertEqual(mail.search_count(domain), start + 2)
        self.assertEqual({m.email_to for m in mail.search(domain, order="id desc", limit=2)},
                         {"one@example.invalid", "two@example.invalid"})
        for _ in range(2):
            cfg._notify(["Storage", "Overdue"], "Critical", run)
        self.assertEqual(mail.search_count(domain), start + 4)
        run._remote(destination_reference="offsite", remote_verification_status="remote_failed")
        cfg._notify([], "Healthy", run)
        self.assertEqual(mail.search_count(domain), start + 4)
        run._remote(remote_verification_status="offsite_verified")
        for _ in range(2):
            cfg._notify([], "Healthy", run)
        self.assertEqual(mail.search_count(domain), start + 6)

    def test_recovery_conflict(self):
        import hashlib
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock
        from ..services.files import identity

        workspace = Path(__file__).resolve().parents[1] / ".test"
        workspace.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=workspace) as folder, patch.object(
                engine, "destination", return_value=Path(folder)):
            root = Path(folder)
            runs = self.env["gt.backup.run"].with_user(self.cfg.env.user)
            run = runs.browse(self.cfg.action_request()["res_id"])
            original = root / "held"
            final = root / (run.run_uuid + ".zip")
            original.write_bytes(b"verified")
            final.write_bytes(original.read_bytes())
            proof = dict(dir=".partial-abcdefgh", part=identity(original.lstat()),
                         size=8, sha=hashlib.sha256(b"verified").hexdigest())
            now = datetime(2026, 12, 20)
            run._remote(state="verifying", staging=proof, snapshot_started_at=now,
                        dump_completed=True, attachments_verified=True, archive_integrity_status="passed")
            run._recover_local(Mock(), now)
            self.assertEqual(run.error_code, "INTERRUPTED")
            self.assertIn("conflict", run.recovery_note)
            self.assertFalse(run.requirement_met)
            self.assertEqual(final.read_bytes(), original.read_bytes())

    def test_rpc_boundary(self):
        from odoo.service.model import call_kw
        user = new_test_user(self.env, login="ordinary_rpc", groups="base.group_user")
        cfg = self.cfg
        for method in ("_retain", "_dispatch", "_record_test", "_notify", "_cron_monitor"):
            with self.assertRaises(AccessError):
                call_kw(cfg, method, [], {})
        for method in ("_run_once", "_recover_local", "_reconcile_delete", "_remote"):
            with self.assertRaises(AccessError):
                call_kw(self.env["gt.backup.run"], method, [], {})
        for method, args in (("action_preview", [cfg.ids]), ("action_request", [cfg.ids]),
                             ("write", [cfg.ids, {"schedule_enabled": True}])):
            with self.assertRaises(AccessError):
                call_kw(cfg.with_user(user), method, args, {"context": {"internal": True}})
        with self.assertRaises(AccessError):
            call_kw(cfg, "write", [cfg.ids, {"alerted_users": {"1": ["Storage"]}}], {})

    def test_replacement_changed_after_intent(self):
        import hashlib
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock

        workspace = Path(__file__).resolve().parents[1] / ".test"
        workspace.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=workspace) as folder, patch.object(
                engine, "destination", return_value=Path(folder)):
            root = Path(folder)
            cfg = self.cfg
            cfg.write(dict(retention_enabled=True, local_minimum_verified_copies=1))
            runs = self.env["gt.backup.run"].with_user(cfg.env.user)
            now = datetime(2026, 12, 20)
            copies = []
            for age in (40, 1):
                run = runs.browse(cfg.action_request()["res_id"])
                name = run.run_uuid + ".zip"
                (root / name).write_bytes(b"original")
                run._remote(state="local_verified", queue_slot=False, archive_name=name,
                            local_verification_status="passed", archive_integrity_status="passed",
                            attachments_verified=True, dump_completed=True, local_availability="available",
                            snapshot_started_at=now - timedelta(days=age), retention_due=True,
                            archive_size_bytes=8, archive_sha256=hashlib.sha256(b"original").hexdigest())
                copies.append(run)
            old, latest = copies

            def replace_after_intent():
                self.assertEqual(old.local_availability, "deletion_pending")
                (root / latest.archive_name).write_bytes(b"tampered")

            with patch.object(type(self.cr), "commit", side_effect=replace_after_intent) as commit:
                cfg._retain(latest, "local", Mock(), now)
                commit.assert_called_once()
            self.assertEqual(old.local_availability, "deletion_failed")
            self.assertEqual(latest.local_availability, "invalid")
            self.assertEqual((root / old.archive_name).read_bytes(), b"original")
