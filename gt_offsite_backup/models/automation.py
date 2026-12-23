"""UTC dispatch, protection health and transactional incident mail."""
from datetime import timedelta
import shutil

from odoo import api, fields, models, tools
from odoo.exceptions import AccessError, UserError, ValidationError

from .backup import admin
from ..services import engine

HOUR = timedelta(hours=1)
TRANSIENT = {"REMOTE_TRANSFER_TIMEOUT", "SSH_CONNECTION_FAILED"}
SCHEDULE = {"schedule_enabled", "schedule_frequency", "schedule_hour", "schedule_minute",
            "schedule_weekday", "active", "backup_enabled"}
FLAGS = {"schedule_enabled", "notification_enabled", "retention_enabled", "automatic_retry_enabled"}
SETTINGS = SCHEDULE | FLAGS | {
    "name", "notes", "destination_type", "destination_reference", "maximum_backup_age_hours",
    "local_retention_days", "remote_retention_days", "local_minimum_verified_copies",
    "remote_minimum_verified_copies", "maximum_retry_attempts", "notification_user_ids",
    "notify_on_failure", "notify_on_recovery", "notify_on_overdue", "minimum_free_space_bytes",
}
AVAILABILITY = [(s, {"invalid": "Changed", "unreachable": "Unreachable"}.get(s, s.replace("_", " ").title())) for s in (
    "available", "missing", "deletion_pending", "deleted_by_retention", "deletion_failed",
    "deletion_uncertain", "invalid", "unknown", "unreachable")]


def next_slot(now, hour, minute, weekday=None):
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if weekday is not None:
        slot += timedelta(days=(weekday - now.weekday()) % 7)
    return slot if slot > now else slot + timedelta(days=7 if weekday is not None else 1)


def approved(user):
    return (user.active and user.has_group("base.group_system") and user.email
            and tools.email_normalize(user.email) and len(tools.email_split(user.email)) == 1)


class Automation(models.Model):
    _inherit = "gt.backup.config"

    schedule_enabled = fields.Boolean(string="Automatic scheduling (UTC)")
    schedule_frequency = fields.Selection([("daily", "Daily"), ("weekly", "Weekly")],
                                          default="daily", required=True)
    schedule_hour = fields.Integer(default=2, string="Hour (UTC)")
    schedule_minute = fields.Integer(string="Minute (UTC)")
    schedule_weekday = fields.Selection([(str(i), day) for i, day in enumerate(
        "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split())], default="0", required=True)
    next_scheduled_at = fields.Datetime(index=True, copy=False)
    last_scheduled_at = fields.Datetime(copy=False)
    evaluated_at = fields.Datetime(copy=False, index=True)
    missed_schedule_count = fields.Integer(copy=False)
    deferred_since = fields.Datetime(copy=False)
    authorization = fields.Char(copy=False)
    monitoring_since = fields.Datetime(copy=False)
    maximum_backup_age_hours = fields.Integer(default=48)
    retention_enabled = fields.Boolean()
    local_retention_days = fields.Integer(default=14)
    local_minimum_verified_copies = fields.Integer(default=3)
    remote_retention_days = fields.Integer(default=30)
    remote_minimum_verified_copies = fields.Integer(default=5)
    automatic_retry_enabled = fields.Boolean()
    maximum_retry_attempts = fields.Integer(default=3)
    notification_enabled = fields.Boolean()
    notification_user_ids = fields.Many2many("res.users", string="Approved Settings administrators")
    notify_on_failure = fields.Boolean(default=True)
    notify_on_overdue = fields.Boolean(default=True)
    notify_on_recovery = fields.Boolean(default=True)
    incident = fields.Char(copy=False)
    alerted_users = fields.Json(copy=False)
    mail_status = fields.Char(copy=False)
    runner_seen = fields.Datetime(copy=False)
    backup_health_state = fields.Char(default="Disabled", index=True, copy=False)
    protection_snapshot = fields.Datetime(copy=False)
    age_hours = fields.Float(copy=False)
    overdue_hours = fields.Float(copy=False)
    minimum_free_space_bytes = fields.Float(digits=(20, 0), default=1073741824)
    free_bytes = fields.Float(digits=(20, 0), copy=False)
    total_bytes = fields.Float(digits=(20, 0), copy=False)
    used_bytes = fields.Float(digits=(20, 0), copy=False)
    managed_bytes = fields.Float(digits=(20, 0), copy=False)
    latest_bytes = fields.Float(digits=(20, 0), copy=False)
    storage_checked = fields.Datetime(copy=False)
    storage_warning = fields.Boolean(copy=False)
    operations = fields.Char(copy=False)

    def _guard(self, vals):
        if vals.keys() - SETTINGS or any(cmd[0] not in (3, 4, 5, 6)
                                         for cmd in vals.get("notification_user_ids", []) or []):
            raise AccessError(self.env._("Protected automation data or invalid recipient operation."))

    @api.model_create_multi
    def create(self, vals_list):
        admin(self.env)
        for vals in vals_list:
            self._guard(vals)
        records = super().create(vals_list)
        records._configure(SETTINGS)
        return records

    def write(self, vals):
        admin(self.env)
        self._guard(vals)
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (engine.LOCK,))
        if not self.env.cr.fetchone()[0]:
            raise UserError(self.env._("Wait for the active backup operation to finish."))
        result = super().write(vals)
        self._configure(vals.keys())
        return result

    def _configure(self, changes):
        now = fields.Datetime.now()
        for cfg in self:
            if not (0 <= cfg.schedule_hour < 24 and 0 <= cfg.schedule_minute < 60
                    and 0 <= cfg.maximum_retry_attempts <= 5
                    and 0 <= cfg.minimum_free_space_bytes <= 10**18
                    and 1 <= cfg.maximum_backup_age_hours <= 876000
                    and all(1 <= days <= 36500 for days in (
                        cfg.local_retention_days, cfg.remote_retention_days))
                    and all(1 <= count <= 50 for count in (
                        cfg.local_minimum_verified_copies, cfg.remote_minimum_verified_copies))):
                raise ValidationError(self.env._("Check UTC time, age, storage, copies (1–50), days and retries (0–5)."))
            users = cfg.with_context(active_test=False).notification_user_ids
            if (cfg.notification_enabled and not users) or not all(map(approved, users)):
                raise ValidationError(self.env._("Select active Settings administrators with a single email address."))
            enabled = cfg.active and cfg.backup_enabled
            values = {}
            if changes & (FLAGS | {"destination_type", "destination_reference", "active", "backup_enabled"}):
                if enabled and any(cfg[f] for f in FLAGS):
                    values["authorization"] = cfg._identity()
                else:
                    values["authorization"] = False
                if not enabled:
                    values.update(backup_health_state="Disabled", monitoring_since=False)
                elif not cfg.monitoring_since:
                    values.update(monitoring_since=now, backup_health_state="No verified backup")
            if changes & SCHEDULE:
                slot = False
                if enabled and cfg.schedule_enabled:
                    day = int(cfg.schedule_weekday) if cfg.schedule_frequency == "weekly" else None
                    slot = next_slot(now, cfg.schedule_hour, cfg.schedule_minute, day)
                values.update(next_scheduled_at=slot, deferred_since=False)
            if changes != SETTINGS and changes & {"destination_type", "destination_reference"} and enabled:
                values.update(backup_health_state="Not checked", protection_snapshot=False,
                              age_hours=0, overdue_hours=0, evaluated_at=False, operations=False)
            if values:
                cfg._record_test(**values)

    def _identity(self):
        root = self._eligible()
        revision = self._profile().revision if self.destination_type == "sftp" else ""
        return engine.binding(self.env.cr.dbname, root) + revision

    def _authorized(self):
        identity = self._identity()
        if any(self[f] for f in FLAGS) and identity != self.authorization:
            raise UserError(self.env._("Automation binding changed. Review deployment authorization."))
        return identity[:64]

    def _capacity(self, root, *, preflight=False):
        usage = shutil.disk_usage(root)
        if preflight:
            self.env.cr.execute("SET LOCAL statement_timeout = '5min'")
            self.env.cr.execute("SELECT pg_database_size(current_database())")
        else:
            self.env.cr.execute("""SELECT coalesce(sum(relpages), 0) * current_setting('block_size')::int
                                   FROM pg_class WHERE relpages > 0""")
        database = self.env.cr.fetchone()[0]
        self.env.cr.execute("SELECT coalesce(sum(file_size),0) FROM ir_attachment WHERE store_fname IS NOT NULL")
        files = self.env.cr.fetchone()[0]
        self.env.cr.execute("""SELECT coalesce(sum(archive_size_bytes),0)
            FROM gt_backup_run WHERE storage_binding=%s AND local_availability='available'""",
                            (engine.binding(self.env.cr.dbname, root),))
        return dict(needed=database * 4 + int(files) * 2, total_bytes=usage.total, free_bytes=usage.free, used_bytes=usage.used,
                    managed_bytes=self.env.cr.fetchone()[0], storage_checked=fields.Datetime.now(),
                    storage_warning=usage.free < self.minimum_free_space_bytes + database * 4 + int(files) * 2)

    def _dispatch(self, now):
        self._authorized()
        due = self.next_scheduled_at
        if not self.schedule_enabled or not due or due > now:
            return
        period = timedelta(days=7 if self.schedule_frequency == "weekly" else 1)
        latest = due + ((now - due) // period) * period
        missed = (latest - due) // period + int(now - latest >= timedelta(minutes=5))
        try:
            with self.env.cr.savepoint():
                self.env["gt.backup.run"].with_context({})._enqueue(
                    self, "catch_up" if missed or self.deferred_since else "scheduled", latest)
        except UserError:
            if not self.deferred_since:
                self._record_test(deferred_since=due)
            return
        self._record_test(next_scheduled_at=latest + period, last_scheduled_at=latest,
                          missed_schedule_count=self.missed_schedule_count + missed, deferred_since=False)

    @api.model
    def _cron_monitor(self):
        admin(self.env)
        now = fields.Datetime.now()
        enabled = [("backup_enabled", "=", True)]
        due = self.search(enabled + [("next_scheduled_at", "<=", now)], order="next_scheduled_at, id", limit=6)
        configs = due | self.search(enabled, order="evaluated_at asc nulls first, id", limit=12 - len(due))
        sample = {}
        for cfg in configs:
            self.env.cr.execute("SELECT id FROM gt_backup_config WHERE id=%s FOR UPDATE SKIP LOCKED", (cfg.id,))
            if not self.env.cr.fetchone():
                continue
            try:
                with self.env.cr.savepoint():
                    cfg._dispatch(now)
                    cfg._monitor(now, sample)
            except Exception:
                cfg._record_test(backup_health_state="Unavailable", evaluated_at=now,
                                 operations="Review authorization, storage and dispatcher")


    def _scope(self, remote=False):
        domain = [("config_id", "=", self.id), ("database_name", "=", self.env.cr.dbname),
                  ("storage_binding", "=", self._authorized())]
        if remote:
            domain += [("destination_reference", "=", self.destination_reference),
                       ("destination_revision", "=", self._profile().revision)]
        return domain

    def _monitor(self, now, sample=None):
        domain = self._scope()
        runs = self.env["gt.backup.run"]
        remote = self.destination_type == "sftp"
        order = "snapshot_started_at desc, id desc"
        latest = runs.search(domain, limit=1)
        local = runs.search(domain + [("local_availability", "=", "available")], order=order, limit=1)
        required = runs.search(self._scope(True) + [("remote_availability", "=", "available"),
                               ("remote_verification_status", "=", "offsite_verified")],
                               order=order, limit=1) if remote else local
        snapshot = required.snapshot_started_at
        age = (now - (snapshot or self.monitoring_since or now)) / HOUR
        overdue = max(0, age - self.maximum_backup_age_hours)
        problems = []
        try:
            if sample is None:
                sample = {}
            if not sample:
                sample.update(self._capacity(self._eligible()))
            capacity = dict(sample)
            capacity["storage_warning"] = capacity["free_bytes"] < self.minimum_free_space_bytes + capacity.pop("needed")
        except Exception:
            capacity = dict(storage_warning=True)
        if capacity["storage_warning"]:
            problems.append("Storage")
        if (self.schedule_enabled or latest.state == "queued" or latest.next_retry_at) and (
                not self.runner_seen or now - self.runner_seen > timedelta(minutes=10)):
            problems.append("Runner unavailable or busy")
        if self.next_scheduled_at and now - self.next_scheduled_at > timedelta(minutes=5):
            problems.append("Schedule delayed")
        failed = runs.search(domain + ["|", ("state", "=", "failed"),
                             ("remote_verification_status", "in", ["remote_failed", "publication_uncertain"])],
                             limit=1)
        if failed and (not required or failed.id > required.id):
            problems.append(failed.error_code or failed.latest_attempt_id.error_code or "Interrupted")
            if failed.retry_exhausted:
                problems.append("Retries exhausted")
        hazards = ["unknown", "unreachable", "missing", "invalid", "deletion_pending", "deletion_uncertain", "deletion_failed"]
        if runs.search_count(domain + ["|", "|", ("local_availability", "in", hazards),
                             ("remote_availability", "in", hazards),
                             ("remote_verification_status", "=", "publication_uncertain")], limit=1):
            problems.append("Check artifact or retention")
        if overdue:
            problems.append("Overdue")
        active = runs.search(domain + ["|", ("queue_slot", "=", 1),
                             ("remote_verification_status", "in", ["queued", "active"])], limit=1)
        retry = runs.search(domain + [("next_retry_at", "!=", False)], limit=1)
        if active and now - (active.latest_attempt_id.started_at or active.started_at or active.requested_at) > 2 * HOUR:
            problems.append("Check stalled worker")
        status = ("Critical" if overdue else "No verified backup" if not snapshot else
                  "Warning" if problems or retry else "Healthy")
        info = problems + (["Work pending"] if active else []) + (["Retry pending"] if retry else [])
        self._record_test(**capacity, latest_bytes=local.archive_size_bytes, evaluated_at=now,
                          backup_health_state=status, protection_snapshot=snapshot,
                          age_hours=age if snapshot else 0, overdue_hours=overdue,
                          operations=", ".join(info) or "Idle")
        if self.notification_enabled:
            try:
                with self.env.cr.savepoint():
                    self._notify(problems, status, required)
            except Exception:
                self._record_test(mail_status="Queue failed. Will reevaluate.")

    def _notify(self, problems, status, required):
        self._authorized()
        incident = ", ".join(problems)
        if not incident and (not self.incident or status != "Healthy"
                             or not required or not required.requirement_met):
            return
        users = self.with_context(active_test=False).notification_user_ids
        if not users or not all(map(approved, users)):
            raise UserError(self.env._("Review alert recipients."))
        # The config row serializes the recipient ledger and all mail inserts.
        self.env.cr.execute("SELECT id FROM gt_backup_config WHERE id=%s FOR UPDATE", (self.id,))
        previous = self.alerted_users or {}
        current = {}
        queued = False
        for user in users:
            key = str(user.id)
            prior = set(previous.get(key, []))
            enabled = {p for p in problems if (
                self.notify_on_overdue if p == "Overdue" else self.notify_on_failure)}
            if incident:
                current[key] = sorted(enabled | (prior & set(problems)))
            if not (enabled - prior or (not incident and prior and self.notify_on_recovery)):
                continue
            self.env["mail.mail"].create({
                "gt_backup_config_id": self.id, "gt_backup_user_id": user.id,
                "email_to": tools.email_normalize(user.email),
                "subject": "[Backup] " + (status if incident else "Protection recovered"),
                "body_html": f"<p>Configuration #{self.id} ({self.destination_type}) — {status}</p>"
                             f"<p>{incident or 'Protection recovered'}. Snapshot UTC "
                             f"{required.snapshot_started_at or 'unavailable'}. "
                             "Review Backup Operations and transfer history.</p>",
                "auto_delete": False,
            })
            queued = True
        if queued:
            self._record_test(mail_status="Queued for Odoo mail. Delivery unconfirmed.")
        if previous != current or self.incident != (incident or False):
            self._record_test(incident=incident or False, alerted_users=current)


class Lifecycle(models.Model):
    _inherit = "gt.backup.run"

    queue_slot = fields.Integer(index=True)
    _single = models.UniqueIndex("(queue_slot) WHERE queue_slot = 1", "Backup already pending.")
    scheduled_at = fields.Datetime(index=True)
    _occurrence = models.Constraint("UNIQUE(config_id, scheduled_at)", "Already scheduled.")
    storage_binding = fields.Char(index=True)
    staging = fields.Json(copy=False)
    recovery_note = fields.Char()
    _snapshots = models.Index("(config_id, snapshot_started_at DESC, id DESC)")
    next_retry_at = fields.Datetime(index=True)
    automatic_attempts = fields.Integer()
    retry_exhausted = fields.Boolean()
    local_availability = fields.Selection(AVAILABILITY, index=True)
    remote_availability = fields.Selection(AVAILABILITY, index=True)
    local_observed = fields.Datetime()
    remote_observed = fields.Datetime()
    local_intent = fields.Datetime()
    remote_intent = fields.Datetime()
    retention_note = fields.Char()
    retention_due = fields.Boolean(index=True)

    def _bound_root(self):
        root = self.config_id._eligible()
        if self.database_name != self.env.cr.dbname or self.storage_binding != engine.binding(self.database_name, root):
            raise UserError("DEPLOYMENT_NOT_AUTHORIZED")
        return root

    def _finish_transfer(self, state, now, code):
        cfg = self.config_id
        values = dict(remote_verification_status=state, next_retry_at=False, retry_exhausted=False)
        if state == "offsite_verified":
            values.update(verified_at=now, remote_availability="available", remote_observed=now,
                          local_availability="available", local_observed=now, retention_due=cfg.retention_enabled)
        elif code in ("LOCAL_ARTIFACT_CHANGED", "LOCAL_ARTIFACT_MISSING"):
            values.update(local_availability="missing" if code.endswith("MISSING") else "invalid", local_observed=now)
        elif state == "remote_failed" and code in TRANSIENT and cfg.automatic_retry_enabled:
            if self.automatic_attempts < cfg.maximum_retry_attempts:
                delay = (15, 60, 180)[min(self.automatic_attempts, 2)]
                values.update(next_retry_at=now + timedelta(minutes=delay))
            else:
                values.update(retry_exhausted=True)
        self._remote(**values)

    def _retry_due(self, now):
        self._bound_root()
        cfg = self.config_id
        cfg._authorized()
        if not self.next_retry_at or self.next_retry_at > now:
            return
        if (not cfg.automatic_retry_enabled or self.automatic_attempts >= cfg.maximum_retry_attempts
                or self.remote_verification_status != "remote_failed"
                or self.latest_attempt_id.error_code not in TRANSIENT
                or self.latest_attempt_id.publication_status == "uncertain"):
            self._remote(next_retry_at=False, retry_exhausted=True)
            return
        self.latest_attempt_id._destination()
        self._queue_transfer(self.env.uid)
        self._remote(automatic_attempts=self.automatic_attempts + 1)

