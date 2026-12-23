"""One candidate per tier per successful generation. Never enumerate directories."""
import time
import os
import uuid
from contextlib import nullcontext
from datetime import time
import os
import uuiddelta

from odoo import fields, models

from .backup import admin
from .transfer import local
from ..services import engine, files, sftp_transport as ssh

ORDER = "snapshot_started_at desc, id desc"


class Policy(models.Model):
    _inherit = "gt.backup.config"

    retention_preview = fields.Text(compute="_preview")

    def _clear_holds(self, tier):
        other = "local" if tier == "remote" else "remote"
        return [("next_retry_at", "=", False), "|", ("destination_reference", "=", False),
                "&", ("remote_verification_status", "=", "offsite_verified"),
                (other + "_availability", "in", ["available", "deleted_by_retention"])]

    def _plan(self, tier, now):
        remote = tier == "remote"
        domain = self._scope(remote) + [(tier + "_availability", "=", "available"),
                                       ("state", "=", "local_verified"),
                                       ("snapshot_started_at", "!=", False)]
        if remote:
            domain += [("remote_verification_status", "=", "offsite_verified")]
        runs = self.env["gt.backup.run"]
        count = self[tier + "_minimum_verified_copies"]
        keep = runs.search(domain, order=ORDER, limit=count)
        cutoff = now - timedelta(days=self[tier + "_retention_days"])
        eligible = domain + [("id", "not in", keep.ids), ("snapshot_started_at", "<", cutoff)] + self._clear_holds(tier)
        return domain, keep, eligible, cutoff

    def _preview(self):
        admin(self.env)
        now = fields.Datetime.now()
        runs = self.env["gt.backup.run"]
        for cfg in self:
            lines = ["Estimates only. Execution checks ownership, availability and content again."]
            for tier in cfg._tiers():
                domain, keep, eligible, cutoff = cfg._plan(tier, now)
                total = runs.search_count(domain)
                count = runs.search_count(eligible)
                size = runs._read_group(eligible, [], ["archive_size_bytes:sum"])[0][0] or 0
                lines.append(f"{tier} {cfg.destination_reference if tier == 'remote' else 'server root'}"
                             f" | verified {total}, protected {total-count}, eligible {count}, {size:.0f} bytes")
                page = runs.search(self._scope() + [("state", "=", "local_verified"),
                                   ("snapshot_started_at", "!=", False)], order=ORDER, limit=100)
                if tier == "remote":
                    page = page.filtered("destination_reference")
                deletable = runs.search(eligible + [("id", "in", page.ids)])
                for run in page:
                    state = run[tier + "_availability"] or "unknown"
                    verified = run.remote_verification_status == "offsite_verified" if tier == "remote" else True
                    reason = ("unresolved publication" if run.remote_verification_status == "publication_uncertain" else
                              "pending transfer" if run.next_retry_at or run.remote_verification_status in ("active", "queued") else
                              "destination changed" if tier == "remote" and run.destination_revision != cfg._profile().revision else
                              "missing replacement evidence" if len(keep) < cfg[tier + "_minimum_verified_copies"] else
                              "minimum copies" if run in keep else
                              "within age limit" if run.snapshot_started_at >= cutoff else
                              "transfer or recovery hold" if run not in deletable else
                              "eligible by age and copy count")
                    reclaim = int(run.archive_size_bytes) if run in deletable else 0
                    lines.append(f"{run.run_uuid} · {run.snapshot_started_at} UTC · {(now-run.snapshot_started_at).days} days"
                                 f" · {'verified' if verified else 'unverified'} · {state} · "
                                 f"{'eligible' if run in deletable else 'protected'} ({reason}) · {reclaim} bytes")
                if len(page) == 100:
                    lines.append("Showing newest 100.")
            cfg.retention_preview = "\n".join(lines)

    def _tiers(self):
        return ("local", "remote") if self.destination_type == "sftp" else ("local",)

    def action_preview(self):
        admin(self.env)
        self.check_access("read")
        self._authorized()
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "views": [(self.env.ref("gt_offsite_backup.preview_form").id, "form")],
                "target": "new", "name": "Retention estimate"}

    def _retain(self, trigger, tier, lock, now):
        admin(self.env)
        self._authorized()
        runs = self.env["gt.backup.run"]
        if (not self.retention_enabled or tier not in self._tiers() or not trigger.retention_due
                or not trigger.requirement_met or trigger != runs.search(self._scope(), limit=1)
                or bool(trigger.destination_reference) != (self.destination_type == "sftp")
                or (trigger.destination_reference and trigger.destination_revision != self._profile().revision)):
            return
        _, keep, eligible, _ = self._plan(tier, now)
        candidate = runs.search(eligible, order="snapshot_started_at, id", limit=1)
        if not candidate or len(keep) < self[tier + "_minimum_verified_copies"]:
            return
        remote = tier == "remote"
        profile = self._profile() if remote else None
        target = candidate
        intent = False

        def guard():
            lock.execute("SELECT 1")
            candidate._bound_root()
            self._authorized()
            if profile:
                candidate.latest_attempt_id._destination()

        try:
            session = ssh.session(profile, time.monotonic() + profile.deadline) if remote else nullcontext()
            with session as fs:
                for target in keep | candidate:
                    target._verify_copy(tier, fs)
                guard()
                candidate._observe(tier, "deletion_pending", "Replacement set and candidate verified")
                self.env.cr.commit()
                intent = True
                guard()
                _, protected, _, _ = self._plan(tier, now)
                if (protected.ids != keep.ids or not trigger.retention_due or not self.retention_enabled
                        or candidate[tier + "_availability"] != "deletion_pending"
                        or not candidate.requirement_met
                        or not runs.search_count(self._clear_holds(tier) + [("id", "=", candidate.id)])
                        or trigger != runs.search(self._scope(), limit=1)):
                    raise files.Failure("HOLD")
                # Re-read after the committed intent. A replacement could have
                # disappeared or changed between transactions.
                for target in protected:
                    target._verify_copy(tier, fs)
                target = candidate
                if remote:
                    path = candidate._verify_copy(tier, fs)
                    guard()
                    fs.remove(path)
                    ssh.require(ssh.metadata(fs, path) is None, "DELETE_FAILED")
                else:
                    path = candidate._bound_root() / candidate.archive_name
                    files.remove_verified(path, candidate.archive_size_bytes, candidate.archive_sha256,
                                          engine.digest, guard)
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        pass
                    else:
                        raise files.Failure("DELETE_FAILED")
            candidate._observe(tier, "deleted_by_retention", "Removal confirmed")
        except Exception as exc:
            code = getattr(exc, "code", "")
            if intent and target != candidate:
                candidate._observe(tier, "deletion_failed", "Replacement recheck blocked removal")
                if code in ("LOCAL_ARTIFACT_MISSING", "REMOTE_MISSING"):
                    target._observe(tier, "missing", "Replacement absent at recheck")
                elif code in ("LOCAL_ARTIFACT_CHANGED", "REMOTE_CHECKSUM_MISMATCH", "REMOTE_SIZE_MISMATCH"):
                    target._observe(tier, "invalid", "Replacement changed at recheck")
            elif intent:
                candidate._observe(tier, "deletion_uncertain", "Recheck required")
            elif code in ("LOCAL_ARTIFACT_MISSING", "REMOTE_MISSING"):
                target._observe(tier, "missing", "Absent before deletion")
            elif code in ("LOCAL_ARTIFACT_CHANGED", "REMOTE_CHECKSUM_MISMATCH", "REMOTE_SIZE_MISMATCH"):
                target._observe(tier, "invalid", "Integrity check failed")
            else:
                candidate._observe(tier, "deletion_failed", "Verification unavailable. Deletion blocked.")


class Observation(models.Model):
    _inherit = "gt.backup.run"

    def _observe(self, tier, state, note):
        now = fields.Datetime.now()
        values = {tier + "_availability": state, tier + "_observed": now,
                  "retention_note": tier + " — " + note}
        if state == "deletion_pending":
            values[tier + "_intent"] = now
        self._remote(**values)

    def _check_availability(self, tier):
        """Observe metadata only. Never clear known damage or a deletion hold."""
        admin(self.env)
        self.ensure_one()
        field = tier + "_availability"
        if self[field] not in ("available", "unknown", "unreachable"):
            return
        state = "unknown"
        connecting = False
        try:
            root = self._bound_root()
            self.config_id._authorized()
            ssh.require(self.state == "local_verified" and self.local_verification_status == "passed"
                        and self.archive_name == str(uuid.UUID(self.run_uuid)) + ".zip")
            if tier == "local":
                with files.source(root / self.archive_name) as stream:
                    size = os.fstat(stream.fileno()).st_size
            else:
                attempt = self.latest_attempt_id
                p = attempt._destination()
                ssh.require(attempt.state == self.remote_verification_status == "offsite_verified"
                            and attempt.remote_artifact_identifier == self.archive_name)
                path, _ = ssh.names(p, self.run_uuid, attempt.attempt_uuid)
                connecting = True
                with ssh.session(p, time.monotonic() + min(30, p.deadline)) as fs:
                    meta = ssh.metadata(fs, path)
                    ssh.require(meta is not None, "REMOTE_MISSING")
                    size = meta.st_size
            if size is not None:
                state = "available" if size == self.archive_size_bytes else "invalid"
        except Exception as exc:
            code = getattr(exc, "code", "")
            if code in ("REMOTE_MISSING", "ATTACHMENT_FILE_MISSING"):
                state = "missing"
            elif code in ("SSH_CONNECTION_FAILED", "REMOTE_TRANSFER_TIMEOUT") or (
                    connecting and isinstance(exc, (EOFError, ConnectionError))):
                state = "unreachable"
        self._remote(**{field: state, tier + "_observed": fields.Datetime.now()})

    def _verify_copy(self, tier, fs):
        self._bound_root()
        if tier == "local":
            with local(self):
                return
        attempt = self.latest_attempt_id
        profile = attempt._destination()
        path, _ = ssh.names(profile, self.run_uuid, attempt.attempt_uuid)
        ssh.require(self.remote_verification_status == attempt.state == "offsite_verified"
                    and attempt.remote_artifact_identifier == self.archive_name == self.run_uuid + ".zip"
                    and attempt.remote_sha256 == self.archive_sha256
                    and attempt.remote_size_bytes == self.archive_size_bytes)
        ssh.require(ssh.metadata(fs, path) is not None, "REMOTE_MISSING")
        ssh.verify(fs, path, (int(self.archive_size_bytes), self.archive_sha256), {})
        return path

    def _reconcile_delete(self, tier):
        self.config_id._authorized()
        self._bound_root()
        try:
            if tier == "remote":
                p = self.latest_attempt_id._destination()
                with ssh.session(p, time.monotonic() + p.deadline) as fs:
                    self._verify_copy(tier, fs)
            else:
                self._verify_copy(tier, None)
        except Exception as exc:
            if getattr(exc, "code", "") in ("LOCAL_ARTIFACT_MISSING", "REMOTE_MISSING"):
                self._observe(tier, "missing", "Absent after interruption. Cause unconfirmed.")
            else:
                self._observe(tier, "deletion_uncertain", "Unable to confirm outcome")
        else:
            self._observe(tier, "deletion_failed", "Copy still present")

