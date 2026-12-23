CREATE TABLE owner_requests (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action_key  text NOT NULL,
    hard_stop   text NOT NULL,
    status      text NOT NULL CHECK (status IN (
        'pending', 'sent_back', 'approve', 'decline', 'reply', 'withdrawn'
    )),
    decision_id bigint,
    request     jsonb NOT NULL,
    answer      text,
    why         text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);

CREATE INDEX owner_requests_pending ON owner_requests (action_key) WHERE status = 'pending';
