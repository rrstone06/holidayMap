-- Admin agent (Work Order 002, group F): OAuth for the MCP connector at /mcp, and a log of what the agent did.

CREATE TABLE oauth_clients (
    client_id       TEXT PRIMARY KEY,
    client_name     TEXT,
    redirect_uris   TEXT[]      NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE oauth_codes (
    code_hash       TEXT PRIMARY KEY,                     -- sha256 of the code; the code itself is never stored
    client_id       TEXT        NOT NULL REFERENCES oauth_clients ON DELETE CASCADE,
    redirect_uri    TEXT        NOT NULL,
    code_challenge  TEXT        NOT NULL,                 -- PKCE S256
    email           TEXT        NOT NULL,
    google_sub      TEXT        NOT NULL,
    expires_at      TIMESTAMPTZ NOT NULL,
    used_at         TIMESTAMPTZ
);

CREATE TABLE oauth_tokens (
    token_hash      TEXT PRIMARY KEY,
    kind            TEXT        NOT NULL CHECK (kind IN ('access', 'refresh')),
    client_id       TEXT        NOT NULL REFERENCES oauth_clients ON DELETE CASCADE,
    email           TEXT        NOT NULL,
    google_sub      TEXT        NOT NULL,
    expires_at      TIMESTAMPTZ NOT NULL,
    revoked_at      TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX oauth_tokens_expiry_idx ON oauth_tokens (expires_at);

-- Every decision and recommendation the agent makes, with its reason and the page it checked.
CREATE TABLE agent_actions (
    id              BIGSERIAL PRIMARY KEY,
    at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    admin_email     TEXT        NOT NULL,                 -- whose connector made the call
    queue           TEXT        NOT NULL,
    item_id         BIGINT      NOT NULL,
    kind            TEXT        NOT NULL CHECK (kind IN ('decision', 'recommendation')),
    action          TEXT        NOT NULL,
    reason          TEXT        NOT NULL,
    evidence_url    TEXT,
    outcome         TEXT        NOT NULL,
    done            BOOLEAN     NOT NULL                  -- decisions: the item left its queue
);
CREATE INDEX agent_actions_item_idx ON agent_actions (queue, item_id);
CREATE INDEX agent_actions_at_idx ON agent_actions (at);

INSERT INTO settings (key, value) VALUES ('agent_daily_decision_cap', '200') ON CONFLICT (key) DO NOTHING;
