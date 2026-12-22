# Offsite Database & Filestore Backups

Golok Technology · Odoo 20 Community · Phase 2 · USD 49 · OPL-1

Each ZIP contains sensitive data from **all companies** in the current database,
including database-resident secrets. Files are unencrypted. Restrict and encrypt
the storage volume. Keep backups outside web roots, add-on directories, shares
and the Odoo data directory. Optional SFTP delivery follows local verification.
Installation starts no jobs. No restore UI, retention or alerts.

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

## SFTP deployment

Install Paramiko 5.1 with the Odoo Python interpreter and the Odoo requirements
as constraints. Windows workers also require pywin32 for NTFS access checks.
Check pip dependencies before restarting. Use only a trusted virtual environment.
Keep the existing Odoo cryptography and pyOpenSSL pins together. No SSH daemon
or shell on the Odoo host is required.

The server operator authorizes **one** profile per deployment. Set GT_DEPLOYMENT
to a private deployment identifier unique to that installation and GT_SFTP_PROFILE
to an absolute JSON filename on both Odoo and worker. Keep the JSON and known_hosts
read-only to both, writable only by the provisioning administrator. Example using
placeholders for public fingerprints

```json
{
  "id": "vault1",
  "deployment": "site01",
  "database": "exampledb",
  "host": "vault.example.invalid",
  "port": 22,
  "username": "backup",
  "base": "/vault",
  "key": "/private/worker/id_ed25519",
  "client_fingerprint": "SHA256:REPLACE_WITH_CLIENT_PUBLIC_KEY_FINGERPRINT",
  "known_hosts": "/private/trust/known_hosts",
  "connect": 10,
  "auth": 15,
  "transfer": 60,
  "deadline": 14400
}
```

Timeouts are positive integer seconds up to 86400. The deadline bounds the
network session including probes and reconciliation. Tests use at most 60
seconds. Use a reachable DNS first address. The worker accepts an unencrypted
OpenSSH Ed25519 private key only. Generate a dedicated identity offline.
Use ssh-keygen -lf on its public key for client_fingerprint. Give only the
worker read access to the private key. Use owner mode 0600 under 0700 on
POSIX or a private NTFS DACL limited to the worker, SYSTEM and trusted local
Administrators. Keep key, profile and trust file outside backup, filestore,
source, public and shared directories. Protect parent directories as well.
Use separate OS identities for web and worker where possible. Never put the
key or any credential in notes, attachments, source control or logs.

Verify the Ed25519 host public key with the storage administrator through
an authenticated independent channel. Provision a dedicated OpenSSH known_hosts
file with one exact host entry (use [hostname]:port for nonstandard ports).
Optionally set fingerprint in JSON to the trusted host SHA256 fingerprint.
For rotation pause processing, authenticate the replacement independently,
atomically replace trust material and any pin, restart, test and queue a new
backup. Investigate unexpected changes. Every profile or trust file text
change invalidates old approvals for retries. The worker also checks that
the actual client key matches its approved public fingerprint.

Provision an isolated SFTP-only account with no shell or forwarding. Precreate
the exact directory under base named by the following expression, with the
same values as the profile

```python
import hashlib
print(hashlib.sha256((deployment + "\0" + database).encode()).hexdigest())
```

Require a trusted server, private directory, restrictive umask, no symlinks
and no other writers. The account needs create, read, stat, normalize, remove
and standard SFTP no-replace rename within that directory. The worker probes
exclusive create, rename collision and normal rename. Portable SFTP cannot
exclude server filesystem races or protect against malicious storage operators.
Do not use a service with overwrite rename, eventual path consistency, or
ambiguous directory mappings. Test on the actual endpoint before use.

Select Local + SFTP and enter only the id. Queue SFTP Test, then process
the request in a dedicated shell. For each invocation select **one** operation.
Use the local worker above first for new backups. It commits a queued transfer
with the locally verified result. Use the transfer worker for that queue and
for manual retries. No scheduler is enabled.

```python
admin = env.ref("base.user_admin")
configs = env["gt.backup.config"].with_user(admin)
attempts = env["gt.backup.transfer.attempt"].with_user(admin)
# Connection test
cfg = configs.search([("test_result", "=", "Queued")], limit=1)
if cfg:
    print(cfg._execute_test())
    env.cr.commit()
# Transfer
job = attempts.search([("state", "=", "queued")], order="id", limit=1)
if job:
    print(job._execute())
# Explicit cleanup request
cleanup = attempts.search([("cleanup_status", "=", "queued")], limit=1)
if cleanup:
    print(cleanup._cleanup())
    env.cr.commit()
```

A successful probe uses random data only. Check Requirement Met on each run.
A local-only run leaves remote verification unperformed. A failed transfer
preserves its ZIP. Retry Offsite Transfer queues a new attempt after checking
the deployment and database lock. The worker rehashes the same pinned archive
before SSH. After a worker loss confirm the old process has stopped and the
database connection is healthy. Retry also recovers an active attempt when
the lock has been released. The next attempt checks the deterministic final
path before any upload. Investigate conflicting files manually. A cleanup
request only targets the recorded exclusive temporary name. A crash before
ownership is recorded or an interrupted probe may leave files for operator
inspection. Never delete by suffix. No verified backup retention is provided.

Plan for an upload and two full reads (about three payloads) on normal success.
SHA-256 of remote bytes proves content at verification time only. It gives no
durability, restore, geographic separation, immutability, ransomware or air-gap
guarantee. SFTP encrypts only transit. Restrict and encrypt storage at both
ends and choose an independent failure domain. Storage administrators can
access backups. Only full Settings administrators may request work across
all companies. Server operators control identities and worker execution.
Never copy environment bindings, profile or keys to a clone. Disable workers
and remove authorization before restoring a same-name database. A server
administrator reproducing all bindings can authorize the same destination.


