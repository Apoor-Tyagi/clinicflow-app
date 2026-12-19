-- Front desk assistant: changes the assistant proposes, waiting for a person to confirm.
-- The model can only create rows here. Nothing it proposes touches patients or
-- appointments until staff press Confirm, which runs the normal service code.
-- No conversation text is stored: the summary is written by the server from
-- database values, not by the model.

CREATE TABLE assistant_actions (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    clinic_id   uuid NOT NULL REFERENCES clinics (id),
    kind        text NOT NULL CHECK (kind IN ('book', 'cancel', 'reschedule', 'new_patient')),
    payload     jsonb NOT NULL,
    summary     text NOT NULL,
    status      text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'done', 'dismissed')),
    result_id   uuid,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL DEFAULT now() + interval '15 minutes',
    decided_at  timestamptz
);

CREATE INDEX ON assistant_actions (clinic_id, created_at);

ALTER TABLE assistant_actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE assistant_actions FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON assistant_actions
    USING (clinic_id = current_clinic_id())
    WITH CHECK (clinic_id = current_clinic_id());

GRANT SELECT, INSERT, UPDATE ON assistant_actions TO clinicflow_app;
