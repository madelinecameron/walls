CREATE TABLE mistakes (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source     text NOT NULL,
    cause      text NOT NULL,
    embedding  vector(1536) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE mistake_occurrences (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    mistake_id    bigint REFERENCES mistakes (id),
    kind          text NOT NULL CHECK (kind IN (
        'bad_command', 'wrong_fact', 'wrong_action', 'misunderstood', 'needless_question',
        'repeated_work'
    )),
    what_happened text NOT NULL,
    correct       text,
    cause         text NOT NULL CHECK (cause IN (
        'outdated_tool', 'bad_tool_output', 'missing_docs', 'wrong_docs', 'infra',
        'no_way_to_check', 'missing_context', 'agent_error', 'unknown'
    )),
    source        text NOT NULL,
    evidence      text,
    found_by      text NOT NULL CHECK (found_by IN ('owner', 'failed', 'agent')),
    suggested_fix text,
    repo          text,
    client        text,
    machine       text,
    match_score   real,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX mistake_occurrences_mistake ON mistake_occurrences (mistake_id, created_at);
CREATE INDEX mistake_occurrences_unplaced ON mistake_occurrences (id) WHERE mistake_id IS NULL;
