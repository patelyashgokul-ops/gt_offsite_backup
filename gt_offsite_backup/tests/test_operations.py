from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.service.model import call_kw
from odoo.tests.common import TransactionCase, new_test_user

from ..services import engine


class TestOperations(TransactionCase):
    def setUp(self):
        super().setUp()
        self.admin = self.env.ref("base.user_admin")
        self.cfg = self.env["gt.backup.config"].with_user(self.admin).create(
            {"name": "Boundary", "backup_enabled": True})

    def test_companies_and_external_users(self):
        other = self.env["res.company"].create({"name": "Other QA company"})
        for actor in (new_test_user(self.env, login="qa_manager", groups="base.group_erp_manager"),
                      new_test_user(self.env, login="qa_portal", groups="base.group_portal"),
                      self.env.ref("base.public_user")):
            for company in (self.env.company, other):
                context = {"allowed_company_ids": company.ids, "sudo": True, "internal": True}
                for model, action in (("gt.backup.config", "action_history"),
                                      ("gt.backup.run", "action_attempts"),
                                      ("gt.backup.transfer.attempt", "action_queue_cleanup")):
                    records = self.env[model].with_user(actor)
                    with self.assertRaises(AccessError):
                        call_kw(records, action, [[self.cfg.id]], {"context": context})
                    with self.assertRaises(AccessError):
                        records.with_context(context).search_read([], ["display_name"])
                with self.assertRaisesRegex(UserError, "export data|allowed to access|Access Denied|not allowed"):
                    self.cfg.with_user(actor).with_context(context).export_data(["name"])

    @patch.object(engine, "destination", return_value="private")
    def test_neutralized_database_rejects_authorized_environment(self, root):
        self.env.cr.execute("""
            INSERT INTO ir_config_parameter (key, value) VALUES ('database.is_neutralized', 'True')
            ON CONFLICT (key) DO UPDATE SET value = 'True'
        """)
        worker = self.env["gt.backup.run"].with_user(self.admin)
        for action in (self.cfg.action_request, self.cfg.action_preview, self.cfg.action_test, worker._run_once):
            with self.assertRaisesRegex(UserError, "neutralized"):
                action()
        self.assertFalse(self.cfg.authorized_now)
        root.assert_not_called()

    @patch.object(engine, "destination", return_value="private")
    def test_recipient_revoked_before_send(self, root):
        self.admin.email = "qa@example.invalid"
        self.cfg.write({"notification_enabled": True, "notification_user_ids": [(6, 0, self.admin.ids)]})
        self.cfg._notify(["Storage"], "Warning", self.env["gt.backup.run"])
        mail = self.env["mail.mail"].search([("gt_backup_config_id", "=", self.cfg.id)])
        self.assertTrue(mail._backup_delivery_allowed())
        self.admin.email = "changed@example.invalid"
        mail._send()
        self.assertEqual(mail.state, "cancel")

    @patch.object(engine, "destination", return_value="private")
    def test_history_and_binding(self, root):
        cfg = self.cfg
        run = self.env["gt.backup.run"].with_user(self.admin).browse(cfg.action_request()["res_id"])
        self.assertIn(cfg, cfg.search([("authorized_now", "=", True)]))
        self.assertNotIn(cfg, cfg.search([("authorized_now", "=", False)]))
        self.assertEqual(run.search(cfg.action_history()["domain"]), run)
        self.assertFalse(run.can_retry)
        self.assertEqual(run.restore_status, "untested")
        with patch.dict("os.environ", GT_DEPLOYMENT="different"), self.assertRaises(UserError):
            run._bound_root()
        for key in ("remote_availability", "local_observed", "restore_status", "staging"):
            with self.assertRaises(AccessError):
                run.with_context(internal=True).write({key: False})

    @patch.object(engine, "destination", return_value="private")
    def test_unreachable_is_not_missing(self, root):
        run = self.env["gt.backup.run"].with_user(self.admin).browse(self.cfg.action_request()["res_id"])
        run._remote(state="local_verified", local_verification_status="passed", archive_name=run.run_uuid + ".zip",
                    remote_availability="available", remote_verification_status="offsite_verified",
                    snapshot_started_at=fields.Datetime.now())
        run._check_availability("remote")
        self.assertEqual(run.remote_availability, "unknown")
        self.assertEqual(run.remote_verification_status, "offsite_verified")
        self.assertTrue(run.remote_observed)

