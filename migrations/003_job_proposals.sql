-- Одна попытка создания брони имеет один job_id. Статус совета выводим из решения.
CREATE TABLE job_proposals (
    proposal_id TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs (job_id) ON DELETE CASCADE,
    action TEXT NOT NULL CHECK (action IN (
        'offer_alternative_space', 'verify_external_schedule', 'explain_access_policy',
        'no_action_needed', 'manual_review'
    )),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0 AND length(reason) <= 500),
    evidence_json TEXT NOT NULL,
    confidence DOUBLE PRECISION NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    created_at TEXT NOT NULL
);

CREATE TABLE proposal_decisions (
    proposal_id TEXT PRIMARY KEY NOT NULL REFERENCES job_proposals (proposal_id) ON DELETE CASCADE,
    decision TEXT NOT NULL CHECK (decision IN ('accept', 'reject')),
    comment TEXT NOT NULL CHECK (length(trim(comment)) > 0 AND length(comment) <= 500),
    decided_by TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
