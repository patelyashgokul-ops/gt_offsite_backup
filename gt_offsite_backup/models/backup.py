import uuid

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from ..services import engine, sftp_transport as ssh


def admin(env):
    if not env.user.active or not env.user.has_group("base.group_system"):
        raise AccessError(env._("System administration access required."))


def check_deployment(env):
    admin(env)
    env.cr.execute("SELECT value FROM ir_config_parameter WHERE key = 'database.is_neutralized'")
    if (env.cr.fetchone() or ("",))[0].strip().lower() in {"true", "1", "yes", "on"}:
        raise UserError(env._("Backup operations are disabled on a neutralized database."))


class BackupConfig(models.Model):
    _name = "gt.backup.config"
    _description = "Backup configuration"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    backup_enabled = fields.Boolean(default=False)
    destination_type = fields.Selection([("local", "Server-managed local storage"), ("sftp", "Local + SFTP Offsite")],
                                        default="local", required=True)
    destination_reference = fields.Char(copy=False)
    test_reference = fields.Char(copy=False)
    test_revision = fields.Char(copy=False)
    test_result = fields.Char(copy=False)
    test_date = fields.Datetime(copy=False)
    test_user_id = fields.Many2one("res.users", copy=False)
    test_status = fields.Char(compute="_status")
    last_local = fields.Datetime(compute="_status")
    last_offsite = fields.Datetime(compute="_status")
    notes = fields.Text(help="Operational notes only. Never enter credentials or key material.")
    last_run_id = fields.Many2one("gt.backup.run", compute="_latest")

    def _latest(self):
        for config in self:
            config.last_run_id = self.env["gt.backup.run"].search(
                [("config_id", "=", config.id)], limit=1)

    def _profile(self, revision=None):
        admin(self.env)
        self.ensure_one()
        if self.destination_type != "sftp":
            raise UserError(self.env._("Select Local + SFTP first."))
        try:
            return ssh.profile(self.env.cr.dbname, self.destination_reference, revision)
        except engine.Failure as exc:
            raise UserError(exc.code) from None

    @api.depends("destination_type", "destination_reference", "test_result", "test_revision")
    def _status(self):
        for cfg in self:
            domain = [("config_id", "=", cfg.id)]
            runs = self.env["gt.backup.run"]
            cfg.last_local = runs.search(domain + [("state", "=", "local_verified")],
                                         order="finished_at desc", limit=1).finished_at
            cfg.last_offsite = runs.search(domain + [("remote_verification_status", "=", "offsite_verified")],
                                           order="verified_at desc", limit=1).verified_at
            try:
                cfg._profile(cfg.test_revision)
                cfg.test_status = cfg.test_result or "Untested"
            except UserError:
                cfg.test_status = "Unavailable or changed"

    def _record_test(self, **values):
        admin(self.env)
        super(BackupConfig, self).write(values)

    def action_test(self):
        check_deployment(self.env)
        self.check_access("write")
        self.ensure_one()
        self.env.cr.execute("SELECT id FROM gt_backup_config WHERE id=%s FOR UPDATE", (self.id,))
        self.invalidate_recordset()
        if not self.active or self.test_result == "Queued":
            raise UserError(self.env._("Activate this configuration or wait for the queued test."))
        try:
            engine.destination(self.env.cr.dbname)
        except Exception:
            raise UserError(self.env._("Authorize the local backup root and deployment first.")) from None
        p = self._profile()
        self._record_test(test_reference=p.id, test_revision=p.revision, test_result="Queued",
                          test_date=False, test_user_id=self.env.uid)

    def _execute_test(self):
        check_deployment(self.env)
        self.ensure_one()
        self.env.cr.execute("SELECT id FROM gt_backup_config WHERE id=%s FOR UPDATE NOWAIT", (self.id,))
        self.invalidate_recordset()
        if self.test_result != "Queued":
            return False
        result = "Passed"
        try:
            engine.destination(self.env.cr.dbname)
            if not self.active or self.destination_type != "sftp" or self.test_reference != self.destination_reference:
                raise engine.Failure("CONFIGURATION_ERROR")
            if not self.test_user_id.active or not self.test_user_id.has_group("base.group_system"):
                raise engine.Failure("AUTHORIZATION_ERROR")
            p = ssh.profile(self.env.cr.dbname, self.destination_reference, self.test_revision)
            with ssh.session(p, ssh.time.monotonic() + min(60, p.deadline)) as fs:
                ssh.probe(fs, p.directory)
        except Exception as exc:
            result = ssh.classify(exc, "SFTP_PROBE_FAILED")
        self._record_test(test_result=result, test_date=fields.Datetime.now())
        return result == "Passed"

    @api.constrains("name", "destination_type", "destination_reference")
    def _validate(self):
        for record in self:
            if not (record.name or "").strip():
                raise ValidationError(self.env._("Provide a name and a supported destination."))

            if record.destination_type == "sftp":
                record._profile()
            elif record.destination_reference:
                raise ValidationError(self.env._("Clear the SFTP reference in local mode."))

    @api.model_create_multi
    def create(self, vals_list):
        admin(self.env)
        if any(k.startswith("test_") for vals in vals_list for k in vals):
            raise AccessError(self.env._("Protected test history."))
        return super(BackupConfig, self.with_context({})).create(vals_list).with_env(self.env)

    def write(self, vals):
        admin(self.env)
        if any(k.startswith("test_") for k in vals):
            raise AccessError(self.env._("Protected test history."))
        if {"destination_type", "destination_reference"} & vals.keys():
            vals = dict(vals, test_result=False, test_date=False, test_reference=False,
                        test_revision=False, test_user_id=False)
        return super().write(vals)

    def _eligible(self):
        check_deployment(self.env)
        self.ensure_one()
        self.check_access("read")
        if not self.active or not self.backup_enabled:
            raise UserError(self.env._("Enable this backup configuration first."))
        try:
            return engine.destination(self.env.cr.dbname)
        except Exception:
            raise UserError(self.env._("Server backup deployment disabled or invalid.")) from None

    def action_request(self):
        self._authorized()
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
    trigger_type = fields.Selection([("manual", "Manual"), ("scheduled", "Scheduled"), ("catch_up", "Catch-up")], default="manual", required=True)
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
    references_captured = fields.Boolean(string="Snapshot references captured")
    collection_verified = fields.Boolean(string="All referenced files matched")
    dump_completed = fields.Boolean()
    attachments_verified = fields.Boolean()
    archive_integrity_status = fields.Selection(STATUS, default="pending")
    local_verification_status = fields.Selection(STATUS, default="pending")
    remote_verification_status = fields.Selection([
        ("pending", "Not performed"), ("queued", "Pending transfer"),
        ("active", "Transferring"), ("remote_failed", "Remote failed"),
        ("publication_uncertain", "Publication uncertain"), ("offsite_verified", "Offsite verified")
    ], default="pending", index=True)
    destination_reference = fields.Char()
    destination_revision = fields.Char()
    verified_at = fields.Datetime()
    attempt_count = fields.Integer(string="Transfer attempts", related="latest_attempt_id.attempt_number")
    remote_size_bytes = fields.Float(related="latest_attempt_id.remote_size_bytes")
    remote_sha256 = fields.Char(related="latest_attempt_id.remote_sha256")
    transfer_seconds = fields.Float(string="Transfer seconds", related="latest_attempt_id.duration_seconds")
    transfer_error = fields.Char(string="Transfer error", related="latest_attempt_id.error_summary")
    attempt_ids = fields.One2many("gt.backup.transfer.attempt", "run_id")
    latest_attempt_id = fields.Many2one("gt.backup.transfer.attempt", ondelete="restrict")
    requirement_met = fields.Boolean(compute="_requirement")

    restore_status = fields.Selection([("untested", "Not tested")], default="untested")
    failed_stage = fields.Char()
    error_code = fields.Char()
    error_summary = fields.Char()
    cleanup_failed = fields.Boolean()

    @api.depends("state", "destination_reference", "remote_verification_status")
    def _requirement(self):
        for run in self:
            run.requirement_met = run.state == "local_verified" and (
                not run.destination_reference or run.remote_verification_status == "offsite_verified")

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(self.env._("Request a backup through its configuration."))

    def write(self, vals):
        raise AccessError(self.env._("Backup history is immutable."))

    def unlink(self):
        raise AccessError(self.env._("Backup history is retained."))

    @api.model
    def _enqueue(self, config, trigger="manual", occurrence=None):
        admin(self.env)
        root = config._eligible()
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (engine.LOCK + 1,))
        if not self.env.cr.fetchone()[0]:
            raise UserError(self.env._("Another queue request is in progress."))
        busy = self.search([("queue_slot", "=", 1)], limit=1)
        if busy:
            if trigger == "manual" and busy.config_id == config:
                return busy
            raise UserError(self.env._("Database backup already pending."))
        p = config._profile() if config.destination_type == "sftp" else None
        return super(BackupRun, self.sudo()).create({
            "queue_slot": 1, "trigger_type": trigger, "scheduled_at": occurrence,
            "storage_binding": engine.binding(self.env.cr.dbname, root),
            "destination_reference": p.id if p else False,
            "destination_revision": p.revision if p else False,
            "config_id": config.id, "run_uuid": str(uuid.uuid4()),
            "database_name": self.env.cr.dbname, "state": "queued",
            "requested_at": fields.Datetime.now(), "requested_by_id": self.env.uid,
        })

    def _transition(self, state, values):
        admin(self.env)
        self.ensure_one()
        if self.state in ("failed", "local_verified") or (
                state != "failed" and STAGES.index(state) != STAGES.index(self.state) + 1):
            raise UserError(self.env._("Invalid backup transition."))
        if state in ("failed", "local_verified"):
            values = dict(values, queue_slot=False)
        if state == "local_verified":
            values.update(retention_due=self.config_id.retention_enabled and not self.destination_reference,
                          local_availability="available", local_observed=fields.Datetime.now())
        super(BackupRun, self.sudo()).write(dict(values, state=state))

        if state == "local_verified" and self.destination_reference:
            self._queue_transfer(self.requested_by_id.id)

    def _remote(self, **values):
        admin(self.env)
        super(BackupRun, self.sudo()).write(values)

    def _queue_transfer(self, uid):
        attempt = self.env["gt.backup.transfer.attempt"].with_context({})._new_attempt(self, uid)
        self._remote(next_retry_at=False, latest_attempt_id=attempt.id, remote_verification_status="queued")

    def action_retry(self):
        admin(self.env)
        self.ensure_one()
        self.check_access("read")
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (engine.LOCK,))
        if not self.env.cr.fetchone()[0]:
            raise UserError("CONCURRENT_TRANSFER")
        self.env.cr.execute("SELECT id FROM gt_backup_run WHERE id=%s FOR UPDATE", (self.id,))
        self.invalidate_recordset()
        if self.state != "local_verified" or self.remote_verification_status not in (
                "remote_failed", "publication_uncertain", "active"):
            raise UserError(self.env._("Transfer is not eligible for retry."))
        self._bound_root()
        self.config_id._profile(self.destination_revision)
        if self.destination_reference != self.config_id.destination_reference or not self.destination_revision:
            raise UserError(self.env._("Review the destination revision before retrying."))
        if self.remote_verification_status == "active":
            self.latest_attempt_id._abandon()
        self._queue_transfer(self.env.uid)

    def _execute(self):
        """Private, for a dedicated shell worker after the request committed."""
        admin(self.env)
        self.ensure_one()
        self.check_access("read")
        return engine.execute(self.env.registry, self.env.uid, self.id)
