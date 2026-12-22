"""Private entry point for a supervised single-database Odoo shell."""
from odoo import api, fields, models

from .backup import admin, STAGES
from .transfer import execution_lock
from ..services import engine


class Worker(models.Model):
    _inherit = "gt.backup.run"

    @api.model
    def _run_once(self):
        admin(self.env)
        db = self.env.cr.dbname
        binding = engine.binding(db, engine.destination(db))
        with execution_lock(db, engine.LOCK + 2):
            with self.env.registry.cursor() as cr:
                worker = api.Environment(cr, self.env.uid, {})[self._name]
                worker._cycle([("storage_binding", "=", binding), ("database_name", "=", db)])

    def _cycle(self, scope):
        cr = self.env.cr
        now = fields.Datetime.now()
        configs = self.env["gt.backup.config"]
        with execution_lock(cr.dbname):
            cr.rollback()  # Start a fresh repeatable-read snapshot after acquiring ownership.
            for cfg in configs.search([("backup_enabled", "=", True)], order="runner_seen asc nulls first, id", limit=24):
                cfg._record_test(runner_seen=now)
            for run in self.search(scope + ["|", ("state", "in", STAGES[1:-1]),
                                           ("remote_verification_status", "=", "active")], limit=4):
                run._bound_root()
                if run.state in STAGES[1:-1]:
                    run._transition("failed", dict(failed_stage=run.state, error_code="INTERRUPTED",
                                                   finished_at=now, local_verification_status="failed",
                                                   error_summary="Lost worker. Inspect private staging and publication."))
                else:
                    attempt = run.latest_attempt_id
                    attempt._destination()
                    attempt._abandon()
                    status = "publication_uncertain" if attempt.publication_status == "uncertain" else "remote_failed"
                    run._remote(remote_verification_status=status)
            cr.commit()
            for tier in ("local", "remote"):
                pending = self.search(scope + [(tier + "_availability", "in", [
                    "deletion_pending", "deletion_uncertain"])], order=tier + "_observed, id", limit=1)
                if pending:
                    pending._reconcile_delete(tier)
                    cr.commit()
            due = self.search(scope + [("next_retry_at", "<=", now)], order="next_retry_at, id", limit=1)
            if due:
                try:
                    due._retry_due(now)
                except Exception:
                    cr.rollback()
                    due._remote(next_retry_at=False, retention_note="Retry blocked. Review deployment.")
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
                for tier in cfg._tiers():
                    cfg._retain(trigger, tier, lock, fields.Datetime.now())
                    cr.commit()
                trigger._remote(retention_due=False)
                cr.commit()
        for cfg in (job | transfer | trigger).mapped("config_id"):
            cfg._monitor(fields.Datetime.now())
            cr.commit()

