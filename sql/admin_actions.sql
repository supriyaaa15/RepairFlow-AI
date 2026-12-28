CREATE TABLE IF NOT EXISTS admin_actions (
    action_id uuid PRIMARY KEY,
    attempt_id uuid NOT NULL UNIQUE REFERENCES workflow_attempts (attempt_id),
    action text NOT NULL CHECK (action IN ('confirm', 'cancel', 'reschedule', 'acknowledge')),
    reason text NOT NULL CHECK (length(btrim(reason)) > 0),
    request jsonb NOT NULL,
    result jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
