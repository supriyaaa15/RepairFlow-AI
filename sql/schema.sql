CREATE TABLE IF NOT EXISTS customers (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL,
    language text NOT NULL CHECK (language IN ('en', 'hi')),
    opted_out_at timestamptz
);

CREATE TABLE IF NOT EXISTS technicians (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL
);

CREATE TABLE IF NOT EXISTS technician_slots (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    technician_id integer NOT NULL REFERENCES technicians (id),
    service_date date NOT NULL,
    start_hour smallint NOT NULL CHECK (start_hour BETWEEN 9 AND 13),
    UNIQUE (technician_id, service_date, start_hour),
    UNIQUE (id, service_date)
);

CREATE TABLE IF NOT EXISTS waitlist_entries (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id integer NOT NULL REFERENCES customers (id),
    service_date date NOT NULL,
    acceptable_hours smallint[] NOT NULL CHECK (
        cardinality(acceptable_hours) > 0
        AND array_ndims(acceptable_hours) = 1
        AND array_position(acceptable_hours, NULL) IS NULL
        AND acceptable_hours <@ ARRAY[9, 10, 11, 12, 13]::smallint[]
    ),
    auto_book_consent boolean NOT NULL DEFAULT false,
    queued_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'promoted')),
    UNIQUE (customer_id, service_date),
    UNIQUE (id, customer_id, service_date)
);

CREATE TABLE IF NOT EXISTS visits (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id integer NOT NULL REFERENCES customers (id),
    service_date date NOT NULL,
    slot_id integer NOT NULL,
    status text NOT NULL DEFAULT 'held' CHECK (status IN ('held', 'confirmed', 'review', 'cancelled')),
    review_reason text,
    waitlist_entry_id integer UNIQUE,
    CHECK ((status = 'review') = (review_reason IS NOT NULL)),
    FOREIGN KEY (slot_id, service_date) REFERENCES technician_slots (id, service_date),
    FOREIGN KEY (waitlist_entry_id, customer_id, service_date)
        REFERENCES waitlist_entries (id, customer_id, service_date)
);

CREATE UNIQUE INDEX IF NOT EXISTS visits_active_slot ON visits (slot_id) WHERE status <> 'cancelled';
CREATE UNIQUE INDEX IF NOT EXISTS visits_active_customer_day
    ON visits (customer_id, service_date) WHERE status <> 'cancelled';

CREATE TABLE IF NOT EXISTS call_responses (
    event_id uuid PRIMARY KEY,
    attempt_id uuid NOT NULL,
    visit_id integer NOT NULL REFERENCES visits (id),
    response_kind text NOT NULL CHECK (
        response_kind IN ('key', 'invalid_key', 'no_answer', 'text', 'skipped_opt_out', 'decision')
    ),
    keypad_value text,
    reason text,
    received_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((response_kind IN ('key', 'invalid_key')) = (keypad_value IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS workflow_attempts (
    attempt_id uuid PRIMARY KEY,
    visit_id integer NOT NULL,
    request jsonb NOT NULL,
    result jsonb NOT NULL
);
