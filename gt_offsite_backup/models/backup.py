import uuid

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from ..services import engine


def admin(env):
    if not env.user.has_group("base.group_system"):
        raise AccessError("System administration access required.")


class BackupConfig(models.Model):
    _name = "gt.backup.config"
    _description = "Backup configuration"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    backup_enabled = fields.Boolean(default=False)
    destination_type = fields.Selection([("local", "Server-managed local storage")],
                                        default="local", required=True)
    notes = fields.Text()
    last_run_id = fields.Many2one("gt.backup.run", compute="_latest")

    def _latest(self):
        for config in self:
            config.last_run_id = self.env["gt.backup.run"].search(
                [("config_id", "=", config.id)], limit=1)

    @api.constrains("name", "destination_type")
    def _validate(self):
        for record in self:
            if not (record.name or "").strip() or record.destination_type != "local":
                raise ValidationError("Provide a name and a supported destination.")

    @api.model_create_multi
    def create(self, vals_list):
        admin(self.env)
        return super().create(vals_list)

    def write(self, vals):
        admin(self.env)
        return super().write(vals)

    def _eligible(self):
        admin(self.env)
        self.ensure_one()
        self.check_access("read")
        if not self.active or not self.backup_enabled or self.destination_type != "local":
            raise UserError("Enable this local backup configuration first.")
        try:
            return engine.destination(self.env.cr.dbname)
        except Exception:
            raise UserError("Server backup deployment disabled or invalid.") from None

    def action_request(self):
        self._eligible()
        run = self.env["gt.backup.run"].with_context({})._enqueue(self)
        self.invalidate_recordset(["last_run_id"])
        return {"type": "ir.actions.act_window", "res_model": run._name,
                "views": [(False, "form")], "res_id": run.id, "target": "current"}


STAGES = ["queued", "running", "dumping", "collecting_files", "verifying", "local_verified"]
STATUS = [("pending", "Pending"), ("passed", "Passed"), ("failed", "Failed")]


class BackupRun(models.Model):
    _name = "gt.backup.run"
    _description = "Backup execution"
    _order = "id desc"
    _rec_name = "run_uuid"

    config_id = fields.Many2one("gt.backup.config", required=True, ondelete="restrict")
    run_uuid = fields.Char(required=True, copy=False)
    _unique_uuid = models.Constraint("UNIQUE(run_uuid)", "Duplicate backup identifier.")
    database_name = fields.Char(required=True)
    trigger_type = fields.Selection([("manual", "Manual")], default="manual", required=True)
    state = fields.Selection([(s, s.replace("_", " ").title()) for s in STAGES + ["failed"]],
                             required=True, index=True)
    requested_by_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    requested_at = fields.Datetime(required=True)
    started_at = fields.Datetime()
    snapshot_started_at = fields.Datetime()
    finished_at = fields.Datetime()
    duration_seconds = fields.Float()
    archive_name = fields.Char()
    archive_size_bytes = fields.Float(digits=(20, 0))
    database_dump_size_bytes = fields.Float(digits=(20, 0))
    archive_sha256 = fields.Char()
    attachment_reference_count = fields.Integer()
    unique_filestore_file_count = fields.Integer()
    missing_file_count = fields.Integer()
    corrupted_file_count = fields.Integer()
    unverifiable_file_count = fields.Integer()
    dump_completed = fields.Boolean()
    attachments_verified = fields.Boolean()
    archive_integrity_status = fields.Selection(STATUS, default="pending")
    local_verification_status = fields.Selection(STATUS, default="pending")
    remote_verification_status = fields.Selection([("pending", "Not performed")], default="pending")
    restore_status = fields.Selection([("untested", "Not tested")], default="untested")
    failed_stage = fields.Char()
    error_code = fields.Char()
    error_summary = fields.Char()
    cleanup_failed = fields.Boolean()

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError("Request a backup through its configuration.")

    def write(self, vals):
        raise AccessError("Backup history is immutable.")

    def unlink(self):
        raise AccessError("Backup history is retained.")

    @api.model
    def _enqueue(self, config):
        admin(self.env)
        return super(BackupRun, self.sudo()).create({
            "config_id": config.id, "run_uuid": str(uuid.uuid4()),
            "database_name": self.env.cr.dbname, "state": "queued",
            "requested_at": fields.Datetime.now(), "requested_by_id": self.env.uid,
        })

    def _transition(self, state, values):
        admin(self.env)
        self.ensure_one()
        if self.state in ("failed", "local_verified") or (
                state != "failed" and STAGES.index(state) != STAGES.index(self.state) + 1):
            raise UserError("Invalid backup transition.")
        super(BackupRun, self.sudo()).write(dict(values, state=state))

    def _execute(self):
        """Private, for a dedicated shell worker after the request committed."""
        admin(self.env)
        self.ensure_one()
        self.check_access("read")
        return engine.execute(self.env.registry, self.env.uid, self.id)
