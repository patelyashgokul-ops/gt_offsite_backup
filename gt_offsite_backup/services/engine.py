"""Single-database backup worker. Only the private run entry point invokes it."""
import errno
import hashlib
import json
import os
import re
import subprocess
import shutil
import tempfile
import time
import zipfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import psycopg2

from odoo import api, fields, sql_db, tools
from odoo.exceptions import AccessError
from odoo.modules.db import _dump_db_manifest
from odoo.tools.misc import exec_pg_environ, find_pg_tool

from .files import Failure, source, identity

LOCK = 16020001
LIMIT = 100_000
CHUNK = 1024 * 1024
MESSAGES = {
    "ENVIRONMENT_ERROR": "Check PostgreSQL tools, connection and matching major versions.",
    "CONFIGURATION_ERROR": "Check enabled configuration and private local storage.",
    "AUTHORIZATION_ERROR": "A current system administrator is required.",
    "CONCURRENT_BACKUP": "Another backup holds the database lock.",
    "SNAPSHOT_FAILED": "Could not capture the PostgreSQL snapshot.",
    "DATABASE_DUMP_FAILED": "pg_dump failed or produced incomplete SQL.",
    "DUMP_TIMEOUT": "pg_dump exceeded its time limit.",
    "INSUFFICIENT_DISK_SPACE": "Insufficient space for temporary or final files.",
    "FILESTORE_UNSUPPORTED": "Only standard local attachments are supported.",
    "REFERENCE_LIMIT": "Too many distinct files for this worker.",
    "ATTACHMENT_FILE_MISSING": "A referenced attachment is missing.",
    "ATTACHMENT_CHECKSUM_MISMATCH": "Attachment content or shared metadata conflicts.",
    "ATTACHMENT_UNVERIFIABLE": "A required attachment lacks a usable checksum.",
    "UNSAFE_FILE_PATH": "An attachment path or file type was rejected.",
    "ARCHIVE_CREATION_FAILED": "Failed to collect files or write ZIP.",
    "ARCHIVE_VERIFICATION_FAILED": "Archive structure or contents failed validation.",
    "LOCAL_STORAGE_DENIED": "Check service account permissions on the approved staging directory.",
    "LOCAL_PUBLICATION_FAILED": "Unable to publish the verified local archive.",
    "INTERRUPTED": "Worker interrupted before completion.",
}


def destination(db):
    root = Path(os.getenv("GT_BACKUP_ROOT", ""))
    data = Path(tools.config["data_dir"]).resolve()
    if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", db)
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,100}", os.getenv("GT_DEPLOYMENT", ""))
            or os.getenv("GT_BACKUP_DATABASE") != db or not root.is_absolute()
            or root.resolve(strict=True) != root or not root.is_dir()
            or data.is_relative_to(root) or root.is_relative_to(data) or "static" in [p.lower() for p in root.parts]
            or (os.name == "nt" and root.drive.startswith("\\\\"))):
        raise Failure("CONFIGURATION_ERROR")
    if os.name != "nt" and (root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077):
        raise Failure("CONFIGURATION_ERROR")
    return root


def binding(db, root):
    return hashlib.sha256(repr((db, str(root), os.getenv("GT_DEPLOYMENT"))).encode()).hexdigest()


def references(conn, stats):
    result = {}
    with conn.cursor(name="backup_files") as cur:
        cur.itersize = 512
        cur.execute("""
            SELECT store_fname, min(checksum), max(checksum), count(*), count(checksum),
                   bool_and(type = 'binary' AND db_datas IS NULL)
            FROM ir_attachment WHERE store_fname IS NOT NULL
            GROUP BY store_fname
        """)
        for name, low, high, total, checked, standard in cur:
            stats["attachment_reference_count"] += total
            stats["unique_filestore_file_count"] += 1
            if len(result) >= LIMIT:
                raise Failure("REFERENCE_LIMIT")
            if not standard:
                raise Failure("FILESTORE_UNSUPPORTED")
            if not re.fullmatch("[a-f0-9]{2}/[a-f0-9]{40}", name) or name[:2] != name[3:5]:
                raise Failure("UNSAFE_FILE_PATH")
            if total != checked or not re.fullmatch("[a-f0-9]{40}", low or ""):
                raise Failure("ATTACHMENT_UNVERIFIABLE")
            if low != high or low != name[3:]:
                raise Failure("ATTACHMENT_CHECKSUM_MISMATCH")
            result["filestore/" + name] = low
    return result


def dump(db, snapshot, version, path):
    try:
        cmd = find_pg_tool("pg_dump")
        env = exec_pg_environ()
        env["LC_ALL"] = "C"
        client = subprocess.check_output([cmd, "--version"], env=env, timeout=10,
                                         stderr=subprocess.DEVNULL)
        if int(re.search(rb"\b(\d+)\.", client)[1]) != version // 10000:
            raise ValueError
    except Exception:
        raise Failure("ENVIRONMENT_ERROR") from None
    try:
        with path.open("xb") as out:
            proc = subprocess.run(
                [cmd, "--no-password", "--no-owner", "--snapshot", snapshot, "--dbname", db],
                env=env, stdout=out, stderr=subprocess.DEVNULL, timeout=3600,
                stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Failure("DUMP_TIMEOUT") from None
    if proc.returncode:
        if shutil.disk_usage(path).free < CHUNK:
            raise Failure("INSUFFICIENT_DISK_SPACE")
        raise Failure("DATABASE_DUMP_FAILED")
    with path.open("rb") as stream:
        start = stream.read(4096)
        stream.seek(max(0, path.stat().st_size - 4096))
        if (b"-- PostgreSQL database dump" not in start
                or b"-- PostgreSQL database dump complete" not in stream.read()):
            raise Failure("DATABASE_DUMP_FAILED")


def digest(stream, algorithm="sha256", target=None):
    checksum = hashlib.new(algorithm)
    while chunk := stream.read(CHUNK):
        checksum.update(chunk)
        if target is not None:
            target.write(chunk)
    return checksum.hexdigest()


def pack(path, sql, manifest, refs, store):
    with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        with sql.open("rb") as src, archive.open("dump.sql", "w", force_zip64=True) as dst:
            signature = digest(src, target=dst)
        archive.writestr("manifest.json", manifest)
        for name, expected in refs.items():
            with source(store / name[10:]) as src, archive.open(name, "w", force_zip64=True) as dst:
                if digest(src, "sha1", dst) != expected:
                    raise Failure("ATTACHMENT_CHECKSUM_MISMATCH")
    return signature


def verify(path, manifest, refs, signature, size):
    # Exact allowlist also excludes directory entries, traversal and duplicates.
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if (len(names) != len(refs) + 2 or set(names) != set(refs) | {"dump.sql", "manifest.json"}
                or any(i.orig_filename != i.filename for i in archive.infolist())
                or archive.getinfo("manifest.json").file_size != len(manifest)
                or archive.read("manifest.json") != manifest
                or not size or archive.getinfo("dump.sql").file_size != size):
            raise Failure("ARCHIVE_VERIFICATION_FAILED")
        # Reading every member to EOF also checks its ZIP CRC.
        with archive.open("dump.sql") as stream:
            if digest(stream) != signature:
                raise Failure("ARCHIVE_VERIFICATION_FAILED")
        for name, expected in refs.items():
            with archive.open(name) as stream:
                if digest(stream, "sha1") != expected:
                    raise Failure("ATTACHMENT_CHECKSUM_MISMATCH")
    with path.open("rb") as stream:
        return digest(stream)


def capture(conn, db, sql, stats, advance):
    conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
    with conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout = '10min'")
        cur.execute("SELECT pg_export_snapshot(), current_database(), clock_timestamp() AT TIME ZONE 'UTC'")
        snapshot, actual, started = cur.fetchone()
        if actual != db:
            raise Failure("SNAPSHOT_FAILED")
        stats["snapshot_started_at"] = started.replace(microsecond=0)
        cur.execute("SELECT value FROM ir_config_parameter WHERE key='ir_attachment.location'")
        if (cur.fetchone() or ("file",))[0] not in ("file", "db", "", None):
            raise Failure("FILESTORE_UNSUPPORTED")
        adapter = SimpleNamespace(_obj=cur, dbname=db, execute=cur.execute, fetchall=cur.fetchall)
        manifest = _dump_db_manifest(adapter)
        if manifest["odoo_dump"] != "1" or not manifest["modules"].get("base"):
            raise Failure("SNAPSHOT_FAILED")
        refs = references(conn, stats)
        stats["references_captured"] = True
        advance("dumping")
        dump(db, snapshot, conn.server_version, sql)
        stats.update(database_dump_size_bytes=sql.stat().st_size, dump_completed=True)
    conn.rollback()  # Release the snapshot while keeping the session advisory lock.
    return json.dumps(manifest, sort_keys=True).encode(), refs


def execute(registry, uid, run_id):
    start = time.monotonic()
    stats = dict(attachment_reference_count=0, unique_filestore_file_count=0,
                 started_at=fields.Datetime.now())
    stage = "queued"

    def advance(new):
        nonlocal stage
        with registry.cursor() as cr:
            current = api.Environment(cr, uid, {})["gt.backup.run"].browse(run_id)
            current._transition(new, stats)
        stage = new

    db = registry.db_name
    conn = psycopg2.connect(**sql_db.connection_info_for(db)[1], connect_timeout=15)
    claimed = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK,))
            owned = cur.fetchone()[0]
        conn.rollback()
        # Claim once. A second worker targeting the same UUID must never mark
        # the original worker's run failed.
        with registry.cursor() as cr:
            cr.execute("SELECT state FROM gt_backup_run WHERE id=%s FOR UPDATE", (run_id,))
            if cr.fetchone() != ("queued",):
                return False
            run = api.Environment(cr, uid, {})["gt.backup.run"].browse(run_id)
            db, filename = cr.dbname, run.run_uuid + ".zip"
            run._transition("running", stats)
            if not owned:
                run._transition("failed", dict(error_code="CONCURRENT_BACKUP", failed_stage="running",
                                               finished_at=fields.Datetime.now(),
                                               error_summary=MESSAGES["CONCURRENT_BACKUP"],
                                               local_verification_status="failed"))
                return False
        claimed = True
    finally:
        if not claimed:
            conn.close()
    stage = "running"
    fallback = "CONFIGURATION_ERROR"
    try:
        with registry.cursor() as cr:
            env = api.Environment(cr, uid, {})
            run = env["gt.backup.run"].browse(run_id)
            if run.database_name != db or str(uuid.UUID(run.run_uuid)) != run.run_uuid:
                raise Failure("CONFIGURATION_ERROR")
            if not run.requested_by_id.active or not run.requested_by_id.has_group("base.group_system"):
                raise Failure("AUTHORIZATION_ERROR")
            root = run._bound_root()
            if run.trigger_type != "manual" and not run.config_id.schedule_enabled:
                raise Failure("CONFIGURATION_ERROR")
            if run.trigger_type != "manual":
                run.config_id._authorized()
            if (shutil.disk_usage(root).free < run.config_id.minimum_free_space_bytes
                    or run.config_id._capacity(root, preflight=True)["storage_warning"]):
                raise Failure("INSUFFICIENT_DISK_SPACE")
            if run.destination_reference != run.config_id.destination_reference or bool(run.destination_reference) != (run.config_id.destination_type == "sftp"):
                raise Failure("CONFIGURATION_ERROR")
            if run.destination_reference:
                run.config_id._profile(run.destination_revision)
            attachment = env["ir.attachment"]
            store = Path(tools.config.filestore(db))
            if (attachment._storage() not in ("file", "db")
                    or Path(attachment._filestore()) != store
                    or any(getattr(attachment, method).__module__ != "odoo.addons.base.models.ir_attachment"
                           for method in ("_file_read", "_file_write", "_file_fname"))):
                raise Failure("FILESTORE_UNSUPPORTED")
        fallback = "SNAPSHOT_FAILED"
        tmp = tempfile.TemporaryDirectory(dir=root, prefix=".partial-")
        try:
            sql = Path(tmp.name) / "dump.sql"
            path = sql.with_name("archive.part")
            stats["staging"] = {"dir": sql.parent.name, "id": identity(sql.parent.lstat())}
            manifest, refs = capture(conn, db, sql, stats, advance)
            advance("collecting_files")
            fallback = "ARCHIVE_CREATION_FAILED"
            signature = pack(path, sql, manifest, refs, store)
            stats["collection_verified"] = True
            stats["staging"].update(sql=identity(sql.lstat()), sql_hash=signature)
            advance("verifying")
            fallback = "ARCHIVE_VERIFICATION_FAILED"
            sha = verify(path, manifest, refs, signature, stats["database_dump_size_bytes"])
            stats.update(archive_integrity_status="passed", attachments_verified=True)
            fallback = "LOCAL_PUBLICATION_FAILED"
            size = path.stat().st_size
            with path.open("r+b") as stream:
                os.fsync(stream.fileno())
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            if destination(db) != root:
                raise Failure("CONFIGURATION_ERROR")
            # Durable proof before no-replace publication. The final path alone is insufficient.
            part_id = identity(path.lstat())
            stats["staging"].update(part=part_id, size=size, sha=sha)
            with registry.cursor() as cr:
                current = api.Environment(cr, uid, {})["gt.backup.run"].browse(run_id)
                if current.state != "verifying":
                    raise Failure("INTERRUPTED")
                current._remote(**stats)
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            os.link(path, root / filename)  # Same volume, atomic, no replacement.
        finally:
            try:
                tmp.cleanup()
                stats["staging"] = False
            except OSError:
                stats["cleanup_failed"] = True
                raise
        with source(root / filename) as published:
            if (identity(os.fstat(published.fileno())) != part_id
                    or digest(published) != sha):
                raise Failure("LOCAL_PUBLICATION_FAILED")
        stats.update(archive_name=filename, archive_size_bytes=size, archive_sha256=sha,
                     local_verification_status="passed", finished_at=fields.Datetime.now(),
                     duration_seconds=time.monotonic() - start)
        advance("local_verified")
        return True
    except BaseException as exc:
        code = fallback
        if isinstance(exc, Failure):
            code = exc.code
        elif isinstance(exc, PermissionError) and fallback != "LOCAL_PUBLICATION_FAILED":
            code = "LOCAL_STORAGE_DENIED"
        elif isinstance(exc, AccessError):
            code = "AUTHORIZATION_ERROR"
        elif isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
            code = "INSUFFICIENT_DISK_SPACE"
        elif not isinstance(exc, Exception):
            code = "INTERRUPTED"
        if fallback == "ARCHIVE_VERIFICATION_FAILED":
            stats["archive_integrity_status"] = "failed"
        counter = {"ATTACHMENT_FILE_MISSING": "missing_file_count",
                   "ATTACHMENT_CHECKSUM_MISMATCH": "corrupted_file_count",
                   "ATTACHMENT_UNVERIFIABLE": "unverifiable_file_count"}.get(code)
        if counter:
            stats[counter] = 1
        stats.update(error_code=code, error_summary=MESSAGES[code], failed_stage=stage,
                     finished_at=fields.Datetime.now(), duration_seconds=time.monotonic() - start,
                     local_verification_status="failed")
        advance("failed")
        if not isinstance(exc, Exception):
            raise
        return False
    finally:
        if conn is not None:
            conn.close()
