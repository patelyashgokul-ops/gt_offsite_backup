from . import models
from .services.engine import LOCK
from odoo.exceptions import UserError


def uninstall_hook(env):
    # Stop overlapping worker, dispatcher and transfer activity while the
    # ownership fields still exist. Never contact any backup destination.
    for key in (LOCK + 2, LOCK, LOCK + 1):
        env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,))
        if not env.cr.fetchone()[0]:
            raise UserError(env._("Stop the backup runner and wait for active operations before uninstalling."))
    env["mail.mail"].search([
        ("gt_backup_config_id", "!=", False), ("state", "=", "outgoing"),
    ]).write({"state": "cancel"})
