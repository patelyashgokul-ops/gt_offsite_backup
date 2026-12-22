# Offsite Database & Filestore Backups

Golok Technology · Odoo 20 Community · Phase 1 · USD 49 · OPL-1

Each ZIP contains sensitive data from **all companies** in the current database,
including database-resident secrets. Files are unencrypted. Restrict and encrypt
the storage volume. Keep backups outside web roots, add-on directories, shares
and the Odoo data directory. This phase provides local verification only.
Installation starts no jobs. No restore UI, remote transfer, retention or alerts.

## Operator setup

1. Install gt_offsite_backup with base and mail. Run Odoo as a dedicated service
   account. Configure pg_path to a trusted PostgreSQL bin directory. Use a direct
   PostgreSQL connection with a matching major version of pg_dump. Transaction
   pooling and load balancing across database instances are unsupported.
2. Pre-create a private absolute local directory on a volume supporting hard
   links. Protect its parents, the standard data directory and executable search
   path from untrusted writes. On POSIX use owner-only mode 0700. On Windows
   provision NTFS ACLs for the service account and trusted administrators only.
   Use Python 3.13+ on Windows for private temporary directories. Directory ACLs
   and absence of web aliases must be checked by the deployer.
3. Set GT_BACKUP_DATABASE to the exact current database name and GT_BACKUP_ROOT
   to that directory in both Odoo and worker environments. Never copy these
   settings to a clone. A same-name replacement on the same deployment must
   have its settings cleared before startup. Restart after changing settings.
4. A Settings administrator enables a configuration under Backup Operations
   and clicks Queue Backup. A trusted operator processes a committed request
   in a separate Odoo shell started with the same configuration, one database,
   --no-http and --max-cron-threads=0. Run the following once per request.

```python
runs = env["gt.backup.run"].with_user(env.ref("base.user_admin"))
job = runs.search([("state", "=", "queued")], order="id", limit=1)
if job:
    print(job._execute())
```

The shell example assumes the built-in administrator is active and authorized.
The worker rechecks the requester and deployment. Monitor Backup History in
a fresh transaction. Only the private queue and transition methods elevate
history writes. No credentials, paths or raw stderr are included in run errors.

## Guarantees and limits

A dedicated connection holds a database advisory lock. A read-only repeatable
read transaction supplies the Odoo manifest, grouped file references and
pg_dump snapshot. Inline binaries and URL records remain in SQL. The worker
checks standard content-addressed files against SHA-1 and fails on the first
missing, unverifiable, unsafe or conflicting file. Failure counts cover detected
errors up to that point. The filesystem has no atomic snapshot. Keep attachment
garbage collection and storage migrations away from the backup window.

The worker reads all ZIP members to EOF for CRC and content checks, validates
the exact entry set, computes SHA-256, flushes the file and publishes by creating
a new hard link. A process kill or database outage may leave a nonterminal run,
private staging directory or orphan ZIP. Confirm the worker and pg_dump have
stopped before inspecting leftovers. Quarantine orphans and queue a fresh run.
Never treat a file without a committed local_verified record as verified.
Local verification proves neither offsite delivery nor restorability. Perform
regular restore drills in isolated, neutralized environments.

Allow space for the plain SQL plus a ZIP up to roughly the full SQL and file
payload combined, ZIP overhead, previous archives and a safety margin. Provision
extra PostgreSQL disk for retained row versions during the snapshot. Long
snapshots delay vacuum cleanup. Allow a dedicated worker enough time for SQL
export (one hour timeout), compression and verification passes. Snapshot queries
have a ten minute per-statement limit. No global worker limits are changed.
Metadata and ZIP indexes scale with unique files, capped at 100,000 per run.
Plan memory with representative data. Keep the PostgreSQL session alive through
publication. The local repository grows until an operator manages it.

## Development

See .test/environment.txt and .test/report.md in the development workspace.
Run .test/env.ps1 then .test/run.ps1 from this directory only in an isolated
Windows development installation. The scripts create disposable databases and
retain fixtures and evidence. Exclude .test from all distribution artifacts.
