-- Applied idempotently at startup by every replica (guarded by an advisory lock).

CREATE TABLE IF NOT EXISTS rule_versions (
    version     integer PRIMARY KEY,
    rules       jsonb       NOT NULL,
    checksum    text        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- single-row pointer; publishing = insert version + move pointer in one transaction
CREATE TABLE IF NOT EXISTS active_version (
    id       boolean PRIMARY KEY DEFAULT true CHECK (id),
    version  integer NOT NULL REFERENCES rule_versions (version)
);

CREATE TABLE IF NOT EXISTS quotes (
    id            text PRIMARY KEY,
    version       integer     NOT NULL REFERENCES rule_versions (version),
    customer_id   text,
    lines         jsonb       NOT NULL,   -- the cart exactly as priced
    customer_ctx  jsonb       NOT NULL,   -- snapshot used for pricing (replay needs it)
    total         bigint      NOT NULL,
    result        jsonb       NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS orders (
    id            text PRIMARY KEY,
    idem_key      text UNIQUE NOT NULL,
    quote_id      text REFERENCES quotes (id),
    customer_id   text,
    status        text NOT NULL CHECK (status IN ('PROCESSING', 'PENDING', 'CONFIRMED', 'ABANDONED')),
    total         bigint,
    result        jsonb,
    response      jsonb,                  -- exact response body, returned on idempotent replay
    created_at    timestamptz NOT NULL DEFAULT now(),
    confirmed_at  timestamptz
);
CREATE INDEX IF NOT EXISTS orders_visits ON orders (customer_id, confirmed_at) WHERE status = 'CONFIRMED';

-- one row per (customer, promotion): the row lock is what makes "exactly one" hold across replicas
CREATE TABLE IF NOT EXISTS customer_claims (
    customer_id  text        NOT NULL,
    promo_id     text        NOT NULL,
    status       text        NOT NULL CHECK (status IN ('PENDING', 'CONSUMED', 'RELEASED')),
    order_id     text        NOT NULL,
    limit_days   integer     NOT NULL,
    claimed_at   timestamptz NOT NULL,
    expires_at   timestamptz NOT NULL,   -- only meaningful while PENDING
    PRIMARY KEY (customer_id, promo_id)
);

CREATE TABLE IF NOT EXISTS order_returns (
    order_id     text   NOT NULL REFERENCES orders (id),
    line_id      text   NOT NULL,
    refund       bigint NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (order_id, line_id)
);
