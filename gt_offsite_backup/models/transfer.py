import os
import time
import uuid
from contextlib import contextmanager

import psycopg2

from odoo import api, fields, models, sql_db
from odoo.exceptions import AccessError, UserError

from .backup import admin
from ..services import engine, sftp_transport as ssh
from ..services.files import Failure, source


@contextmanager
def execution_lock(db, key=engine.LOCK):
    conn = psycopg2.connect(**sql_db.connection_info_for(db)[1], connect_timeout=15)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
            if not cur.fetchone()[0]:
                raise UserError("CONCURRENT_TRANSFER")
            yield cur
    finally:
        conn.close()


@contextmanager
def local(run):
    ssh.require(run.database_name == run.env.cr.dbname and run.state == "local_verified"
                and run.local_verification_status == run.archive_integrity_status == "passed"
                and run.dump_completed and run.attachments_verified
                and str(uuid.UUID(run.run_uuid)) == run.run_uuid
                and run.archive_name == run.run_uuid + ".zip", "LOCAL_ARTIFACT_INVALID")
    root = run._bound_root()
    try:
        with source(root / run.archive_name) as src:
            size = os.fstat(src.fileno()).st_size
            ssh.require(size == run.archive_size_bytes and engine.digest(src) == run.archive_sha256,
                        "LOCAL_ARTIFACT_CHANGED")
            src.seek(0)
            yield src, (size, run.archive_sha256)
    except Failure as exc:
        if exc.code == "ATTACHMENT_FILE_MISSING":
            raise Failure("LOCAL_ARTIFACT_MISSING") from None
        if exc.code in ("UNSAFE_FILE_PATH", "ATTACHMENT_CHECKSUM_MISMATCH"):
            raise Failure("LOCAL_ARTIFACT_CHANGED") from None
        raise


class Transfer(models.Model):
    _name = "gt.backup.transfer.attempt"
    _description = "Offsite transfer attempt"
    _order = "id desc"
    _rec_name = "attempt_uuid"

    run_id = fields.Many2one("gt.backup.run", required=True, index=True, ondelete="restrict")
    attempt_uuid = fields.Char(required=True)
    attempt_number = fields.Integer(required=True)
    _identity = models.Constraint("UNIQUE(attempt_uuid)", "Duplicate attempt.")
    _sequence_number = models.Constraint("UNIQUE(run_id, attempt_number)", "Duplicate retry.")
    requested_by_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    state = fields.Char(required=True, index=True)
    started_at = fields.Datetime()
    finished_at = fields.Datetime()
    duration_seconds = fields.Float()
    uploaded_size_bytes = fields.Float(digits=(20, 0))
    uploaded_sha256 = fields.Char()
    remote_size_bytes = fields.Float(digits=(20, 0))
    read_bytes = fields.Float(digits=(20, 0))
    remote_sha256 = fields.Char()
    remote_artifact_identifier = fields.Char()
    verification_method = fields.Char()
    verified_at = fields.Datetime()
    publication_status = fields.Char()
    cleanup_status = fields.Char()
    cleanup_date = fields.Datetime()
    cleanup_error = fields.Char()
    upload_status = fields.Char(compute="_outcomes")
    verification_status = fields.Char(compute="_outcomes")
    failed_stage = fields.Char()
    error_code = fields.Char()
    error_summary = fields.Char()

    @api.depends("uploaded_sha256", "run_id.archive_sha256", "verified_at", "failed_stage",
                 "publication_status", "uploaded_size_bytes", "run_id.archive_size_bytes")
    def _outcomes(self):
        for attempt in self:
            attempt.upload_status = "Not performed"
            if attempt.uploaded_sha256:
                matches = (attempt.uploaded_sha256 == attempt.run_id.archive_sha256
                           and attempt.uploaded_size_bytes == attempt.run_id.archive_size_bytes)
                attempt.upload_status = "Matched" if matches else "Mismatch"
            elif attempt.failed_stage == "uploading":
                attempt.upload_status = "Incomplete"
            attempt.verification_status = "Verified" if attempt.verified_at else "Unverified"

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(self.env._("Protected transfer history."))

    def write(self, vals):
        raise AccessError(self.env._("Protected transfer history."))

    def unlink(self):
        raise AccessError(self.env._("Protected transfer history."))

    def _new_attempt(self, run, uid):
        admin(self.env)
        return super(Transfer, self.sudo()).create({
            "run_id": run.id, "requested_by_id": uid, "attempt_uuid": str(uuid.uuid4()),
            "attempt_number": run.latest_attempt_id.attempt_number + 1, "state": "queued",
        })

    def _update_attempt(self, **values):
        admin(self.env)
        super(Transfer, self.sudo()).write(values)

    def _abandon(self):
        self._update_attempt(state="interrupted", failed_stage=self.state,
                             error_code="INTERRUPTED", finished_at=fields.Datetime.now(),
                             error_summary="Worker lock released without a terminal result.")

    def _destination(self):
        run = self.run_id
        ssh.require(run.database_name == self.env.cr.dbname and run.destination_revision
                    and run.config_id.destination_type == "sftp"
                    and run.config_id.destination_reference == run.destination_reference,
                    "DESTINATION_REVISION_CHANGED")
        return ssh.profile(run.database_name, run.destination_reference, run.destination_revision)

    def action_queue_cleanup(self):
        admin(self.env)
        self.ensure_one()
        self.check_access("read")
        if not self.finished_at or self.cleanup_status not in ("owned", "failed") or self.cleanup_date:
            raise UserError(self.env._("No confirmed temporary ownership to reconcile."))
        self.run_id._bound_root()
        try:
            self._destination()
        except Failure as exc:
            raise UserError(exc.code) from None
        self._update_attempt(cleanup_status="queued")

    def _cleanup(self):
        admin(self.env)
        self.ensure_one()
        with execution_lock(self.env.cr.dbname):
            self.env.cr.execute("SELECT id FROM gt_backup_transfer_attempt WHERE id=%s FOR UPDATE",
                                (self.id,))
            self.invalidate_recordset()
            self.run_id._bound_root()
            if self.cleanup_status != "queued" or not self.finished_at:
                return False
            try:
                p = self._destination()
                _, part = ssh.names(p, self.run_id.run_uuid, self.attempt_uuid)
                with ssh.session(p, time.monotonic() + min(p.deadline, 60)) as fs:
                    ssh.remove(fs, part)
            except Exception:
                self._update_attempt(cleanup_status="failed", cleanup_error="REMOTE_CLEANUP_FAILED")
                return False
            self._update_attempt(cleanup_status="absent", cleanup_date=fields.Datetime.now())
            return True

    def _execute(self):
        """Dedicated shell worker. Commit checkpoints outside the caller transaction."""
        admin(self.env)
        self.ensure_one()
        self.check_access("read")
        registry, uid = self.env.registry, self.env.uid
        start = time.monotonic()
        evidence = {}
        stage = "connecting"

        def current(cr):
            return api.Environment(cr, uid, {})[self._name].browse(self.id)

        def checkpoint(next_stage):
            nonlocal stage
            lock.execute("SELECT 1")
            with registry.cursor() as cr:
                record = current(cr)
                ssh.require(record.state == stage, "CONCURRENT_TRANSFER")
                if next_stage == "publishing":
                    record._destination()
                record._update_attempt(state=next_stage, **evidence)
            stage = next_stage

        with execution_lock(self.env.cr.dbname) as lock:
            with registry.cursor() as cr:
                record = current(cr)
                run = record.run_id
                if (record.state != "queued" or run.latest_attempt_id != record
                        or run.remote_verification_status != "queued"):
                    return False
                record._update_attempt(state=stage, started_at=fields.Datetime.now())
                run._remote(remote_verification_status="active")
            state = "offsite_verified"
            try:
                with registry.cursor() as cr:
                    record = current(cr)
                    run = record.run_id
                    requester = record.requested_by_id
                    ssh.require(requester.active and requester.has_group("base.group_system"),
                                "AUTHORIZATION_ERROR")
                    prior = record.search(
                        [("run_id", "=", run.id), ("id", "<", record.id)], limit=1)
                    uncertain = prior.publication_status == "uncertain"
                    if uncertain:
                        evidence["publication_status"] = "uncertain"
                    with local(run) as (src, expected):
                        p = record._destination()
                        ssh.transfer(p, run.run_uuid, record.attempt_uuid, src, expected,
                                     evidence, checkpoint, uncertain)
            except Exception as exc:
                state = "remote_failed"
                code = ssh.classify(exc, {"connecting": "SFTP_SESSION_FAILED",
                                          "uploading": "REMOTE_UPLOAD_FAILED",
                                          "verifying": "REMOTE_VERIFICATION_FAILED",
                                          "publishing": "REMOTE_PUBLICATION_FAILED"}[stage])
                if evidence.get("publication_status") == "uncertain":
                    state = "publication_uncertain"
                evidence.update(error_code=code, failed_stage=stage,
                                error_summary=code.replace("_", " ").capitalize())
            now = fields.Datetime.now()
            if evidence.get("cleanup_status") == "failed":
                evidence["cleanup_error"] = "REMOTE_CLEANUP_FAILED"
            success = state == "offsite_verified"
            if success:
                evidence.update(verified_at=now, verification_method="SFTP SHA-256 readback")
            lock.execute("SELECT 1")
            with registry.cursor() as cr:
                record = current(cr)
                ssh.require(record.state == stage, "CONCURRENT_TRANSFER")
                record._update_attempt(state=state, finished_at=now,
                                       duration_seconds=time.monotonic() - start, **evidence)
                record.run_id._finish_transfer(state, now, evidence.get("error_code"))
            return success
