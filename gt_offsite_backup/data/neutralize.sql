-- Odoo invokes this only on explicit database neutralization.
-- Preserve policy choices and audit rows while disarming inherited operations.
UPDATE gt_backup_config
   SET backup_enabled = false, "authorization" = NULL, next_scheduled_at = NULL,
       backup_health_state = 'Disabled', operations = 'Neutralized database',
       test_result = NULL, test_revision = NULL, test_date = NULL;

UPDATE gt_backup_run
   SET failed_stage = state, state = 'failed', queue_slot = NULL,
       finished_at = now() AT TIME ZONE 'UTC', error_code = 'INTERRUPTED',
       error_summary = 'Inherited operation stopped by database neutralization.',
       local_verification_status = 'failed'
 WHERE state IN ('queued', 'running', 'dumping', 'collecting_files', 'verifying');

UPDATE gt_backup_transfer_attempt
   SET failed_stage = state, state = 'interrupted', error_code = 'INTERRUPTED',
       finished_at = now() AT TIME ZONE 'UTC'
 WHERE finished_at IS NULL;

UPDATE gt_backup_transfer_attempt SET cleanup_status = 'failed' WHERE cleanup_status = 'queued';
UPDATE gt_backup_run r
   SET remote_verification_status = CASE WHEN a.publication_status = 'uncertain'
                                         THEN 'publication_uncertain' ELSE 'remote_failed' END
  FROM gt_backup_transfer_attempt a
 WHERE a.id = r.latest_attempt_id AND r.remote_verification_status IN ('active', 'queued');

UPDATE gt_backup_run SET next_retry_at = NULL, retention_due = false
 WHERE next_retry_at IS NOT NULL OR retention_due;
UPDATE mail_mail SET state = 'cancel' WHERE gt_backup_config_id IS NOT NULL AND state = 'outgoing';
