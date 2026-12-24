"""Private entry point for a supervised single-database Odoo shell."""
import os
from datetime import timedelta
import re
import uuid

from odoo import api, fields, models
from odoo.exceptions import UserError

from .backup import check_deployment, STAGES
from .transfer import execution_lock
from ..services import engine, files


class Worker(models.Model):
    _inherit = "gt.backup.run"

    @api.model
    def _run_once(self):
        check_deployment(self.env)
        db = self.env.cr.dbname
        binding = engine.binding(db, engine.destination(db))
        with execution_lock(db, engine.LOCK + 2):
            with self.env.registry.cursor() as cr:
                worker = api.Environment(cr, self.env.uid, {})[self._name]
                worker._cycle(binding)

    def _recover_local(self, lock, now):
        """Inspect only a private workspace and final inode recorded before publication."""
        root = self._bound_root()
        proof = self.staging or {}
        cleanup_failed = False
        final_ok = False
        note = "Interrupted before verified publication."

        def guard():
            lock.execute("SELECT 1")
            if self._bound_root() != root:
                raise files.Failure("CONFIGURATION_ERROR")

        try:
            if (self.state != "verifying" or not proof.get("part")
                    or self.archive_integrity_status != "passed" or not self.attachments_verified
                    or not self.dump_completed or not self.snapshot_started_at
                    or str(uuid.UUID(self.run_uuid)) != self.run_uuid):
                raise files.Failure("INTERRUPTED")
            if not re.fullmatch(r"[.]partial-[a-z0-9_]{8}", proof["dir"]):
                raise files.Failure("UNSAFE_FILE_PATH")
            stage = root / proof["dir"]
            final = root / (self.run_uuid + ".zip")
            if stage.exists():
                if stage.resolve(strict=True) != stage or files.identity(stage.lstat()) != proof["id"]:
                    raise files.Failure("UNSAFE_FILE_PATH")
                sql, part = stage / "dump.sql", stage / "archive.part"
                if sql.exists():
                    files.remove_verified(sql, self.database_dump_size_bytes, proof["sql_hash"],
                                          engine.digest, guard, expected_id=proof["sql"])
                if part.exists():
                    linked = final.exists()
                    if linked and not os.path.samestat(part.lstat(), final.lstat()):
                        raise files.Failure("ARTIFACT_CONFLICT")
                    files.remove_verified(part, proof["size"], proof["sha"], engine.digest,
                                          guard, expected_id=proof["part"], links=2 if linked else 1)
                guard()
                stage.rmdir()  # Never remove unexpected entries.
            if final.exists():
                with files.source(final) as stream:
                    meta = os.fstat(stream.fileno())
                    final_ok = (files.identity(meta) == proof["part"] and meta.st_size == proof["size"]
                                and engine.digest(stream) == proof["sha"])
                if not final_ok:
                    note = "Publication identity conflict. Preserved for review."
        except (OSError, files.Failure, KeyError, ValueError):
            cleanup_failed = bool(proof)
            note = "Interrupted. Inspect unconfirmed staging or publication." if proof else note
        guard()
        values = dict(finished_at=now, cleanup_failed=cleanup_failed,
                      duration_seconds=max(0, (now - self.started_at).total_seconds()) if self.started_at else 0)
        if final_ok:
            self._transition("local_verified", dict(
                values, archive_name=final.name, archive_size_bytes=proof["size"], archive_sha256=proof["sha"],
                local_verification_status="passed", staging=False,
                recovery_note="Interrupted publication reconciled by file identity, size and SHA-256."))
        else:
            self._transition("failed", dict(values, failed_stage=self.state, error_code="INTERRUPTED",
                                            local_verification_status="failed", recovery_note=note,
                                            error_summary=note))

    def _cycle(self, binding):
        cr = self.env.cr
        scope = [("storage_binding", "=", binding), ("database_name", "=", cr.dbname)]
        now = fields.Datetime.now()
        configs = self.env["gt.backup.config"]
        with execution_lock(cr.dbname) as lock:
            cr.rollback()  # Start a fresh repeatable-read snapshot after acquiring ownership.
            for cfg in configs.search([("backup_enabled", "=", True)], order="runner_seen asc nulls first, id", limit=24):
                cfg._record_test(runner_seen=now)
            probe = configs.search([("test_result", "=", "Queued")], order="write_date, id", limit=1)
            if probe:
                probe._execute_test()
                cr.commit()
            recovered = self.search(scope + ["|", ("state", "in", STAGES[1:-1]),
                                           ("remote_verification_status", "=", "active")], limit=4)
            for run in recovered:
                if run.state in STAGES[1:-1]:
                    if run.config_id.active and run.config_id.backup_enabled:
                        run._recover_local(lock, now)
                    else:
                        run._transition("failed", dict(
                            finished_at=now, failed_stage=run.state, error_code="INTERRUPTED",
                            local_verification_status="failed", cleanup_failed=bool(run.staging),
                            error_summary=self.env._("Disabled after interruption. Inspect staging manually.")))
                else:
                    attempt = run.latest_attempt_id
                    attempt._abandon()
                    status = "publication_uncertain" if attempt.publication_status == "uncertain" else "remote_failed"
                    run._remote(remote_verification_status=status)
            cr.commit()
            for tier in ("local", "remote"):
                pending = self.search(scope + [("config_id.active", "=", True),
                    ("config_id.backup_enabled", "=", True), (tier + "_availability", "in", [
                    "deletion_pending", "deletion_uncertain"])], order=tier + "_observed, id", limit=1)
                if pending:
                    try:
                        pending._reconcile_delete(tier)
                    except UserError:
                        pending._observe(tier, "deletion_uncertain", "Review deployment authorization")
                    recovered |= pending
                    cr.commit()
            due = self.search(scope + [("next_retry_at", "<=", now)], order="next_retry_at, id", limit=1)
            if due:
                try:
                    due._retry_due(now)
                except Exception:
                    cr.rollback()
                    due._remote(next_retry_at=False, retention_note="Retry blocked. Review deployment.")
                cr.commit()

        cleanup = self.env["gt.backup.transfer.attempt"].search([
            ("cleanup_status", "=", "queued"), ("run_id.database_name", "=", cr.dbname),
            ("run_id.storage_binding", "=", binding), ("run_id.config_id.backup_enabled", "=", True),
            ("run_id.config_id.active", "=", True)], order="id", limit=1)
        if cleanup:
            cleanup._cleanup()
            cr.commit()
        job = self.search(scope + [("state", "=", "queued")], order="id", limit=1)
        if job:
            cr.commit()
            job._execute()
            cr.rollback()
        transfer = self.search(scope + [("remote_verification_status", "=", "queued")], order="id", limit=1)
        if transfer:
            cr.commit()
            transfer.latest_attempt_id._execute()
            cr.rollback()

        with execution_lock(cr.dbname) as lock:
            cr.rollback()
            trigger = self.search(scope + [("retention_due", "=", True)], order="id", limit=1)
            if trigger:
                cfg = trigger.config_id
                if cfg.active and cfg.backup_enabled and cfg.retention_enabled:
                    try:
                        for tier in cfg._tiers():
                            cfg._retain(trigger, tier, lock, fields.Datetime.now())
                            cr.commit()
                    except UserError:
                        trigger._remote(retention_note="Retention blocked. Review deployment authorization.")
                trigger._remote(retention_due=False)
                cr.commit()
            for tier in ("local", "remote"):
                observed = tier + "_observed"
                item = self.search(scope + [("config_id.active", "=", True), ("config_id.backup_enabled", "=", True),
                    (tier + "_availability", "in", ["available", "unknown", "unreachable"]),
                    "|", (observed, "=", False), (observed, "<=", now - timedelta(hours=6))],
                    order=observed + " asc nulls first, id", limit=1)
                if item:
                    item._check_availability(tier)
                    recovered |= item
                    cr.commit()
        for cfg in (job | transfer | trigger | recovered).mapped("config_id"):
            if not cfg.active or not cfg.backup_enabled:
                continue
            try:
                cfg._monitor(fields.Datetime.now())
            except UserError:
                cfg._record_test(backup_health_state="Unavailable", evaluated_at=fields.Datetime.now(),
                                 operations="Review deployment authorization")
            cr.commit()

