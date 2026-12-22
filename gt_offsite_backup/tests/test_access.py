from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import TransactionCase, new_test_user


class TestBackup(TransactionCase):
    def test_boundaries(self):
        admin = self.env.ref("base.user_admin")
        user = new_test_user(self.env, login="backup_non_admin", groups="base.group_user")
        configs = self.env["gt.backup.config"].with_user(admin)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            configs.create({"name": " "})
        cfg = configs.create({"name": "Local", "backup_enabled": True})
        with self.assertRaises(AccessError):
            cfg.with_user(user).read(["name"])
        with self.assertRaises(AccessError):
            cfg.with_user(user).action_request()
        with self.assertRaises(AccessError):
            cfg.with_user(user).write({"name": "changed"})
        with patch.dict("os.environ", {"GT_BACKUP_DATABASE": ""}), self.assertRaises(UserError):
            cfg.action_request()
        with patch("odoo.addons.gt_offsite_backup.services.engine.destination"):
            rid = cfg.with_context(default_archive_sha256="fake").action_request()["res_id"]
        run = self.env["gt.backup.run"].browse(rid)
        self.assertEqual(run.state, "queued")
        self.assertFalse(run.archive_sha256)
        for actor in (user, admin):
            with self.assertRaises(AccessError):
                run.with_user(actor).write({"state": "local_verified"})
            with self.assertRaises(AccessError):
                run.with_user(actor).create({"state": "local_verified"})
            with self.assertRaises(AccessError):
                run.with_user(actor).unlink()
        with self.assertRaises(AccessError):
            run.with_user(user).read(["archive_name"])
        with self.assertRaises(AccessError):
            run.with_user(user)._execute()
