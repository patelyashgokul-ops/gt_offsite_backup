"""Read-only operator summaries and delivery-time checks for backup alerts."""
import os

from odoo import api, fields, models, tools
from odoo.exceptions import UserError

from .backup import admin, check_deployment
from .automation import approved
from ..services import engine


def history(records, model, inverse, title):
    admin(records.env)
    records.ensure_one()
    records.check_access("read")
    records.env[model].check_access("read")
    return {"type": "ir.actions.act_window", "name": title, "res_model": model,
            "views": [(False, "list"), (False, "form")], "domain": [(inverse, "=", records.id)]}


class Overview(models.Model):
    _inherit = "gt.backup.config"

    run_count = fields.Integer(compute="_summary")
    deployment = fields.Char(compute="_summary")
    local_copies = fields.Integer(compute="_summary")
    remote_copies = fields.Integer(compute="_summary")
    pending_transfers = fields.Integer(compute="_summary")
    unresolved_failures = fields.Integer(compute="_summary")
    latest_retention = fields.Char(compute="_summary")
    last_delivery = fields.Char(compute="_summary")
    authorized_now = fields.Boolean(compute="_summary", search="_search_authorized")

    def _search_authorized(self, operator, value):
        admin(self.env)
        if operator not in ("in", "not in", "=", "!="):
            return NotImplemented
        choices = value if operator in ("in", "not in") else [value]
        ids = self.search([]).filtered(lambda cfg: cfg.authorized_now in choices).ids
        return [("id", "not in" if operator in ("!=", "not in") else "in", ids)]

    @api.depends("destination_type", "destination_reference", "backup_enabled", "active")
    def _summary(self):
        admin(self.env)
        runs = self.env["gt.backup.run"]
        for cfg in self:
            domain = [("config_id", "=", cfg._origin.id or 0)]
            cfg.run_count = runs.search_count(domain)
            event = runs.search(domain + [("retention_note", "!=", False)], order="write_date desc", limit=1)
            cfg.latest_retention = event.retention_note
            mail = self.env["mail.mail"].search([("gt_backup_config_id", "=", cfg._origin.id or 0)],
                                                order="id desc", limit=1) if cfg._origin.id else False
            cfg.last_delivery = mail and dict(mail._fields["state"]._description_selection(self.env)).get(mail.state)
            cfg.local_copies = cfg.remote_copies = cfg.pending_transfers = cfg.unresolved_failures = 0
            cfg.authorized_now = False
            cfg.deployment = self.env._("Configuration required")
            try:
                check_deployment(self.env)
                engine.destination(self.env.cr.dbname)
                if cfg.destination_type == "sftp":
                    cfg._profile()
                if cfg.active and cfg.backup_enabled:
                    domain = cfg._scope()
                cfg.deployment = self.env._("Authorized · %s · GT_BACKUP_ROOT", os.getenv("GT_DEPLOYMENT"))
                cfg.authorized_now = True
            except (OSError, engine.Failure, UserError):
                continue
            if not cfg.active or not cfg.backup_enabled or not cfg._origin.id:
                continue
            cfg.local_copies = runs.search_count(domain + [("local_availability", "=", "available")])
            required = domain + [("local_availability", "=", "available")]
            if cfg.destination_type == "sftp":
                required = cfg._scope(True) + [("remote_availability", "=", "available"),
                                               ("remote_verification_status", "=", "offsite_verified")]
                cfg.remote_copies = runs.search_count(required)
            latest = runs.search(required, limit=1)
            cfg.pending_transfers = runs.search_count(domain + ["|", ("next_retry_at", "!=", False),
                ("remote_verification_status", "in", ["active", "queued"])])
            cfg.unresolved_failures = runs.search_count(domain + [("id", ">", latest.id or 0), "|",
                ("state", "=", "failed"), ("remote_verification_status", "in", ["remote_failed", "publication_uncertain"])])

    def action_history(self):
        return history(self, "gt.backup.run", "config_id", self.env._("Backup History"))


class RunOverview(models.Model):
    _inherit = "gt.backup.run"

    reference_check = fields.Selection([("passed", "Passed"), ("unknown", "Not confirmed")], compute="_coverage")
    collection_check = fields.Selection([("passed", "Passed"), ("unknown", "Not confirmed"),
                                         ("failed", "Failed")], compute="_coverage")

    @api.depends("references_captured", "collection_verified", "attachments_verified",
                 "missing_file_count", "corrupted_file_count", "unverifiable_file_count")
    def _coverage(self):
        for run in self:
            run.reference_check = "passed" if run.references_captured or run.attachments_verified else "unknown"
            failed = run.missing_file_count or run.corrupted_file_count or run.unverifiable_file_count
            run.collection_check = ("failed" if failed else "passed"
                                    if run.collection_verified or run.attachments_verified else "unknown")

    upload_result = fields.Char(related="latest_attempt_id.upload_status")
    publication_result = fields.Char(related="latest_attempt_id.publication_status")
    readback_result = fields.Char(related="latest_attempt_id.verification_status")
    can_retry = fields.Boolean(compute="_retry_access")

    def _retry_access(self):
        admin(self.env)
        for run in self:
            run.can_retry = False
            if run.remote_verification_status in ("remote_failed", "publication_uncertain"):
                try:
                    run._bound_root()
                    run.latest_attempt_id._destination()
                    run.can_retry = True
                except (UserError, engine.Failure):
                    pass

    def action_attempts(self):
        return history(self, "gt.backup.transfer.attempt", "run_id", self.env._("Transfer Attempts"))


class BackupMail(models.Model):
    _inherit = "mail.mail"

    gt_backup_config_id = fields.Many2one("gt.backup.config", index="btree_not_null", copy=False,
                                          groups="base.group_system", ondelete="restrict")
    gt_backup_user_id = fields.Many2one("res.users", copy=False, groups="base.group_system")

    def _backup_delivery_allowed(self):
        cfg, user = self.gt_backup_config_id, self.gt_backup_user_id
        try:
            if not (cfg.notification_enabled and user and approved(user) and user in cfg.notification_user_ids
                    and self.email_to == tools.email_normalize(user.email) and not self.email_cc
                    and not self.recipient_ids and not self.recipient_cc_ids):
                return False
            cfg.with_user(user)._authorized()
            return True
        except (UserError, OSError, engine.Failure):
            return False

    def _send(self, *args, **kwargs):
        alerts = self.sudo().filtered("gt_backup_config_id")
        if not alerts:
            return super()._send(*args, **kwargs)
        denied = alerts.filtered(lambda m: m.state == "outgoing" and not m._backup_delivery_allowed())
        if denied:
            denied.write({"state": "cancel"})
        remaining = self - denied
        return super(BackupMail, remaining)._send(*args, **kwargs) if remaining else True

