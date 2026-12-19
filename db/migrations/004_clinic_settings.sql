-- Clinic settings: time zone, opening hours and slot length, so free slots can be
-- worked out ("anything open Tuesday afternoon?"). One row per clinic; a clinic
-- without a row uses the defaults in app/services.py.

CREATE TABLE clinic_settings (
    clinic_id    uuid PRIMARY KEY REFERENCES clinics (id),
    timezone     text NOT NULL DEFAULT 'UTC',
    opens_at     time NOT NULL DEFAULT '09:00',
    closes_at    time NOT NULL DEFAULT '17:00',
    slot_minutes integer NOT NULL DEFAULT 15 CHECK (slot_minutes BETWEEN 5 AND 240),
    open_days    smallint[] NOT NULL DEFAULT '{1,2,3,4,5}'
                 CHECK (cardinality(open_days) BETWEEN 1 AND 7
                        AND open_days <@ '{1,2,3,4,5,6,7}'::smallint[]),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CHECK (closes_at > opens_at)
);

ALTER TABLE clinic_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE clinic_settings FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON clinic_settings
    USING (clinic_id = current_clinic_id())
    WITH CHECK (clinic_id = current_clinic_id());

GRANT SELECT, INSERT, UPDATE ON clinic_settings TO clinicflow_app;
