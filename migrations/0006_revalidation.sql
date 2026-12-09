-- RC1-759: live ERP facts and revalidation. A revision can now be validated more than once: one job may be pending
-- (queued or running) per revision at a time, and each run writes a new immutable report. A report written when no
-- fact could be observed has no observation time, and such a report is never approvable.

DROP INDEX jobs_one_validate_per_revision;
CREATE UNIQUE INDEX jobs_one_pending_validate_per_revision ON jobs (revision_id)
    WHERE kind = 'validate' AND state IN ('queued', 'running');

-- Who asked for a validation: NULL for the one queued with the revision, the actor for a revalidation.
ALTER TABLE jobs ADD COLUMN requested_by text;

ALTER TABLE validation_reports ALTER COLUMN facts_observed_at DROP NOT NULL;
ALTER TABLE validation_reports ADD CONSTRAINT validation_reports_approvable_needs_observation
    CHECK (NOT approvable OR facts_observed_at IS NOT NULL);
