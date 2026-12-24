# Offsite Database & Filestore Backups

Golok Technology · Odoo 20 Community · USD 49 · OPL-1

**Don't Just Create Backups. Verify Them.**

Protect your Odoo database and documents with scheduled backups, independent
remote checksum verification, safe retention, and actionable failure alerts.

Back up one whole Odoo database and its standard attachment filestore to
a private local directory. Optionally publish an independently checked copy
over SFTP. Backup Operations is for active Settings administrators with
authority over **all companies**. Switching companies does not narrow the ZIP.
The archive can contain personal information and credentials from other apps.
Encrypt storage and restrict access. SFTP protects data in transit only.
A second directory on the same server is not independent offsite storage.

## Install and authorize

Validated with Windows x64, NTFS, Python 3.14, PostgreSQL 18 and Odoo 20
Community. Linux and other operating systems remain unqualified. POSIX
security notes below describe implementation limits only. Use self-hosted
Odoo with direct database sessions, standard local or database attachments,
and a supervised background process. Transaction pooling, balancing across
database servers and custom attachment backends are unsupported.

An administrator must be able to manage Windows services, NTFS permissions,
PostgreSQL tools, SSH trust and scheduled tasks. In a staging copy of your
Odoo Python environment, use the same dependency constraints as the server.

```powershell
& '<python.exe>' -m pip install "paramiko>=5.1" pywin32
& '<python.exe>' -m pip check
& '<python.exe>' -c "import paramiko, win32security, OpenSSL, psycopg2"
& '<PostgreSQL-bin>\pg_dump.exe' --version
& '<PostgreSQL-bin>\psql.exe' --version
```

Resolve conflicts before deploying. Install dependencies separately on each
host. Do not replace Odoo's cryptography libraries with an untested bundle.

1. Give the dedicated service account a trusted Python environment with the
   Odoo requirements, Paramiko >=5.1 and pywin32 on Windows. Check dependencies
   with `python -m pip check`. Retain compatible cryptography and pyOpenSSL
   versions. Set pg_path to a trusted PostgreSQL bin directory. Install pg_dump
   of the same major version as the server and psql for recovery. Ensure the
   worker can connect without prompts. Restrict the Odoo configuration and
   database authentication files to trusted identities. Odoo supplies libpq
   settings to pg_dump through its environment. Never put passwords in commands.
2. Add the module directory under a private custom addons path, restart Odoo,
   refresh the Apps list in developer mode and install this app. For upgrades
   stop dispatch, drain pending work and take an independent backup before
   updating. Records without current bindings stay historical. Resolve outstanding
   requests before changing a binding. Never repair ownership by editing SQL.
3. Pre-create a dedicated absolute local directory on a hard-link capable
   volume, outside Odoo data, source, public paths, shares and web aliases.
   Protect parent directories, filestore, executable search paths and the root
   from untrusted writes. Disallow junctions and symlinks. Limit NTFS permissions
   to the service and trusted administrators. Verify directory ACLs manually.
   On POSIX the root must be owned by the process with mode 0700.
4. Set these service environment variables in Odoo and its runner, then restart.
   Never give them to an unauthorized clone.

| Variable | Operator value |
| --- | --- |
| GT_BACKUP_DATABASE | Exact database name |
| GT_BACKUP_ROOT | Absolute private staging and publication directory |
| GT_DEPLOYMENT | Unique non-secret installation label, 1–101 letters, digits, underscores, dots or hyphens, beginning with a letter, digit or underscore |
| GT_SFTP_PROFILE | Absolute path to approved JSON for offsite mode |

Use one root per database. The deployment label is visible to administrators.
The database, root and deployment determine local ownership. Profile and trust
file bytes determine the remote revision. Review changes, re-test and disable
then re-enable affected automation to bind it again. Old revisions may need
separate operator review. Do not reuse bindings on another installation.

## Optional SFTP destination

Provision one SFTP-only account with a dedicated private namespace, restrictive
umask, no other writers, no shell and no forwarding. The server must support
stat, normalize, exclusive create, readback, remove and standard no-replace
rename. Avoid services with eventual path consistency, overwrite rename or
ambiguous mappings. The worker tests collisions using disposable random files.

Use a dedicated OpenSSH Ed25519 key generated offline. The worker loads an
unencrypted private key from a file, never an agent or password. Limit NTFS
ownership and DACL to the worker, SYSTEM and trusted local Administrators.
On POSIX use owner-only mode 0600 under 0700. Keep keys, trust, profile and
authentication files outside staging, public directories, source and Odoo data.
Use worker-only key access where possible. Give Odoo read access to profile
and trust files, writable only by the provisioning administrator. Protect their
parents. Never enter credentials in notes, attachments, source control or logs.

Replace every example value below. Use the public key fingerprint shown by
`ssh-keygen -lf <public-key-file>` for client_fingerprint. Verify the server's
Ed25519 public key independently with the storage administrator. Provision a
dedicated OpenSSH known_hosts file with the exact host, or [host]:port for
a nonstandard port, followed by ssh-ed25519 and its public key. Never accept
a new host automatically. For rotation suspend jobs, authenticate the replacement
independently, update protected files atomically, restart and re-test.

```json
{
  "id": "vault1",
  "deployment": "site01",
  "database": "exampledb",
  "host": "vault.example.invalid",
  "port": 22,
  "username": "backup",
  "base": "/vault",
  "key": "D:/Private/Worker/id_ed25519",
  "client_fingerprint": "SHA256:REPLACE_WITH_CLIENT_PUBLIC_KEY_FINGERPRINT",
  "known_hosts": "D:/Private/Trust/known_hosts",
  "connect": 10,
  "auth": 15,
  "transfer": 60,
  "deadline": 14400
}
```

Timeouts are integer seconds from 1 to 86400. The deadline covers the entire
network session. Tests are capped at 60 seconds. Ensure the first DNS address
works. Use simple names like those above, an absolute POSIX base with no trailing
slash and no symlink components. Under base pre-create the directory printed
by this expression using the actual deployment and database strings.

```python
import hashlib
print(hashlib.sha256((deployment + "\0" + database).encode()).hexdigest())
```

## Background runner

Place this line in a private tick.py outside public and addon directories.

```python
env["gt.backup.run"].with_user(env.ref("base.user_admin"))._run_once()
```

Use Windows Task Scheduler with a private PowerShell wrapper. Replace placeholders
with absolute trusted paths and the same server configuration and bindings.

```powershell
Get-Content -Raw '<private-tick.py>' | & '<python.exe>' '<odoo-bin>' shell -c '<odoo.conf>' -d '<database>' --no-http --max-cron-threads=0
exit $LASTEXITCODE
```

Run every two minutes, prevent overlapping processes, supervise exit codes and
alert independently if the runner, database, mail service or scheduler stops.
Keep the built-in administrator active and authorized. Each invocation handles
at most one connection test, cleanup request, due retry, full backup, transfer
and retention generation plus bounded maintenance. Allow multiple database
connections and time for dump, packaging, verification and remote reads. Stop
the process tree on shutdown. A busy worker may delay the heartbeat.

## First backup and scheduling

1. Open Backup Operations → Backup Configurations. Create a named policy.
   Choose local storage or Local + SFTP Offsite. Enter only the approved ID
   such as vault1. Resolve any authorization warning. Save the configuration.
2. For offsite use **Queue SFTP Test**. Refresh the SFTP tab after the runner
   processes the request. Passed confirms a probe, not a completed backup.
3. Enable backups, save and select **Request Manual Backup**. Confirm the
   database-wide scope. The form opens the queued run. Repeated submissions
   for that configuration return the pending job. Other configurations wait.
4. Refresh Backup History after a cycle. Check Database and files, then
   Offsite transfer and Availability and retention. Use Transfers for each
   attempt. Compare the published ZIP size and SHA-256 to history, download
   from the approved server and perform the isolated drill below.
5. Leave scheduling off for manual use. For automation enable **Backup schedule
   and protection checks** in developer mode under Settings → Technical →
   Scheduled Actions and allow cron workers. It starts inactive and evaluates
   up to 12 policies per pass. Enable scheduling on the policy. Choose daily
   or weekly with UTC weekday, hour and minute. Default time is 02:00 UTC.
   Odoo displays occurrence timestamps in your user timezone. Activation uses
   the next future slot. After downtime only the latest due slot is queued.
   Slots at least five minutes late count as missed. Busy dispatch defers
   without shifting the calendar anchor. Turning scheduling off blocks
   unstarted scheduled dumps while disabled. The separate runner is still needed.

## Integrity, health and capacity

A read-only repeatable-read transaction exports the PostgreSQL snapshot
used for manifest, attachment references and pg_dump. Inline binaries and
URLs stay in SQL. Each distinct standard file is streamed once into the ZIP
and checked against Odoo's SHA-1 reference. The filesystem is not frozen.
Avoid attachment garbage collection and migrations during backup. Missing,
corrupt or conflicting required files fail the run. Counts stop at first error.

The worker validates the exact ZIP member set, manifest, SQL digest, attachment
checksums and ZIP CRC, computes SHA-256 and publishes by no-replace hard link.
It rehashes the published file. A local success alone cannot satisfy SFTP.
The worker checks local bytes again, uploads a private partial file, reads it
back and checks size and SHA-256. It checks the published path independently.
Allow an upload plus two full reads and additional bandwidth for retries and
retention. Publication uncertainty requires reconciliation. A checksum match
does not demonstrate recovery. Customer restore status stays **Not tested**.

Health reflects the last evaluation. Set maximum age longer than the planned
interval including weekly gaps. Age uses the latest known available qualifying
snapshot in the current scope. Local success cannot reset offsite age. Before
first protection the overdue clock starts at activation. Investigate Critical
for overdue protection, Warning for operational problems and Unavailable for
configuration or monitoring failure. Check evaluation time, heartbeat, storage,
transfer history and occurrences even when the last evaluation was Healthy.

The runner samples one local and one remote copy per cycle, oldest observation
first after six hours. Backlogs extend this interval. Existence and size are
lightweight observations only. External deletion or same-size changes may go
undetected. Unknown and Unreachable indicate inconclusive checks. Missing
requires observed absence. Changed means size or content differed. Investigate
and obtain new verified copies. Sampling never clears known damage or a
deletion hold. Historical checksums survive later loss.

Allow the free-space reserve plus four times database size and twice total
file attachment size, with growth headroom and extra PostgreSQL space for
retained row versions. Long snapshots delay vacuum. Monitoring estimates
database size from catalog pages. Preflight measures it again. Neither
estimate guarantees sufficient space. Remote free space is unknown. Dump
timeout is one hour and snapshot statements have a ten-minute limit. ZIP64
streaming limits content buffering. Metadata scales with unique files up to
100,000. Size the worker on representative data. No global limits are changed.

## Failures and recovery

| Observation | Operator response |
| --- | --- |
| CONFIGURATION_ERROR or DEPLOYMENT_NOT_AUTHORIZED | Verify database, root, service identity, deployment and enabled policy. Fence clones before changing anything. |
| ENVIRONMENT_ERROR, SNAPSHOT_FAILED, DATABASE_DUMP_FAILED or DUMP_TIMEOUT | Check direct connectivity, client major version, database privileges, server logs and resource limits. |
| ATTACHMENT_FILE_MISSING or ATTACHMENT_CHECKSUM_MISMATCH | Preserve earlier backups. Repair the referenced file from a trusted source and run again. |
| LOCAL_STORAGE_DENIED | Check service account access to the private staging volume. |
| INSUFFICIENT_DISK_SPACE | Add capacity. Check staging and reserve before retrying. |
| SSH_HOST_KEY_UNKNOWN or SSH_HOST_KEY_CHANGED | Stop and verify with the storage administrator. Never bypass host checks. |
| SSH_AUTHENTICATION_FAILED or SSH_KEY_UNAVAILABLE | Verify key ACL, public fingerprint and account authorization. |
| REMOTE_CHECKSUM_MISMATCH or REMOTE_ARTIFACT_CONFLICT | Preserve both sides. Investigate storage and transport before a new attempt. |
| INTERRUPTED or Publication uncertain | Confirm worker termination and database connectivity. Let the next worker reconcile. Review recovery notes and transfer attempts. |

Automatic retry is optional. Connection failures and timeouts use delays of
15, 60 and then 180 minutes up to the configured 0–5 retries. Review trust,
integrity and publication issues manually. **Retry Offsite Transfer** reuses
the same verified local ZIP with an unchanged destination revision. A matching
existing final is read back before adoption. Temporary cleanup targets only
the recorded owned partial name. Never assume an orphan is safe to delete.

A session lock excludes competing work. After a crash a verified publication
checkpoint can recover the original file by identity, size and SHA-256. Earlier
interrupted dumps fail. Unconfirmed workspaces and interrupted probes may need
operator review. Never promote incomplete files or restart a partial dump.

## Notifications and retention

Select active Settings administrators with one email each. Test Odoo outbound
mail separately. Enable notifications and choose failure, overdue and recovery
events. The incident ledger deduplicates causes per recipient. New causes can
escalate. Recovery follows qualifying protection for previously alerted users.
Check Notifications and Technical → Emails. Queue failures are reevaluated.
Delivery authorization is checked again before sending. A changed address,
revoked role or invalid deployment can cancel mail. Sent means transport
handoff. Monitor delivery separately.

Preview before enabling removal. Defaults protect 14 days and three local
copies, 30 days and five remote copies. Preview lists estimates from history.
Only the newest successful configured outcome can trigger automated removal,
at most one oldest eligible file per tier. The candidate must exceed the age
cutoff and be outside the protected minimum in its binding. Pending or
unresolved transfers protect local files. Missing, changed or uncertain copies
hold their counterpart. Confirmed policy removal allows independent tier aging.

The worker reads the candidate and protected replacements before recording
intent. It checks the policy and bytes again after committing intent. Budget two
reads per protected file and candidate within the session deadline. An interrupted
deletion is rechecked separately. Absence alone does not establish the cause.
Keep exclusive writers. Windows uses pinned handles. POSIX and portable SFTP
cannot guarantee atomic comparison and deletion against an untrusted writer.
Trusted Odoo Settings, OS, database and storage administrators can alter data
or controls directly. This app cannot protect against malicious infrastructure
operators or guarantee immutability, ransomware protection or archive survival.

## Independent restore drill

1. Record known business IDs, relationships, attachment names, sizes and
   content hashes before backup. Retrieve the exact published UUID.zip over
   authenticated SFTP. Compare its length and `Get-FileHash -Algorithm SHA256`
   to the independently retained run evidence. Reject any mismatch.
2. Inspect the trusted ZIP before extraction. Require dump.sql, manifest.json
   and only expected filestore paths with two lowercase hex directory digits
   and 40 hex filename digits. Reject duplicate, absolute, traversal, link or
   unexpected members. Validate CRC and manifest database and module versions.
   A dump contains executable SQL. Never import untrusted archives.
3. Prepare a disposable isolated PostgreSQL instance, matching Odoo and addons,
   separate private data directory and a new database name. Confirm neither the
   database nor its filestore exists. Block external traffic and mail. Remove all
   production keys, mounts and GT variables. Stop dispatch and runners. Disable
   HTTP and cron. Use a private configuration limited to the test instance.
4. In a dedicated Odoo shell on that isolated instance, connected to a separate
   disposable control database with HTTP and cron disabled, use Odoo 20's
   supported restore function with your checked paths.

```python
from odoo.modules import db
db.restore("<new_disposable_database>", "<verified_zip_path>", neutralize_database=True)
```

5. Start a shell against the restored database with the same isolation.
   Verify module loading and inspect scheduled actions, outgoing mail, webhooks,
   pending backups, retries, retention and business integrations. Neutralization
   can leave maintenance cron active. Keep cron workers off. This addon cannot
   neutralize unrelated queued actions. Confirm production operations are denied.
6. Read actual records and attachment bytes through Odoo. Compare IDs,
   relationships, hashes, shared files, inline binaries and URLs with your
   baseline. Record elapsed time and evidence privately. Repeat after changes
   and regularly. Recovery time depends on the environment.
7. Keep the drill fenced. A same-name replacement on the original host with
   identical external bindings cannot be distinguished reliably. Before any
   real cutover fence the previous deployment externally, drain or quarantine
   pending work, review every integration and explicitly authorize a new
   deployment and storage namespace before enabling jobs.

With this version installed, explicit Odoo database neutralization also
disables the backup configurations, releases inherited queue slots, records
interrupted work, cancels pending retries and outgoing addon alerts, and clears
pending retention. Policies and completed history remain for review. While the
database is marked neutralized the runner, requests and SFTP tests are blocked
even with matching environment settings. A plain SQL import skips these steps.
Keep external fencing in place throughout any recovery.

## Uninstall and reinstall

Stop the dispatcher, runner and mail processing. Confirm no worker or child
process remains. Record the archive identifiers, hashes, policy and restore
instructions securely outside Odoo. Resolve partial files and uncertain
publications before removing the app. Uninstall through Apps. The uninstall
hook checks worker locks and cancels outgoing addon alerts. It never connects
to SFTP or removes archives. Uninstall removes the addon tables, including
history. Reinstall starts empty. Keep previously published files separately
and manage their lifecycle outside the reinstalled application.

## Support

Golok Technology · patelyash.gokul@gmail.com

[Request a demonstration](mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Offsite%20Database%20%26%20Filestore%20Backups&body=Hello%20Golok%20Technology%2C%0D%0A%0D%0AI%20would%20like%20to%20schedule%20a%20demonstration%20of%20the%20Offsite%20Database%20%26%20Filestore%20Backups%20application.%0D%0A%0D%0APlease%20share%20the%20setup%20requirements%20and%20available%20demonstration%20options.%0D%0A%0D%0AThank%20you.)

Provide version, timestamps, run ID and sanitized error code. Never send
database archives, keys or raw logs.
