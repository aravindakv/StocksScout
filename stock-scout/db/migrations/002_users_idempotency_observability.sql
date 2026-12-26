-- People who may sign in. Owned by the gateway.
create schema gateway authorization gateway;
alter role gateway set search_path = gateway;
create table gateway.users (
    username       text primary key check (username ~ '^[a-z0-9_.-]{2,40}$'),
    password_hash  text not null,
    role           text not null check (role in ('viewer', 'analyst', 'admin')),
    disabled       boolean not null default false,
    created_at     timestamptz not null default now()
);
alter table gateway.users owner to gateway;

-- Who asked, and whether the answer may say which stocks are held.
alter table agents.jobs add column owner text not null default 'admin';
alter table agents.jobs add column may_see_holdings boolean not null default true;
-- The same key from the same person always means the same question.
alter table agents.jobs add column idempotency_key text;
create unique index jobs_idempotency on agents.jobs (owner, idempotency_key);
create index jobs_created on agents.jobs (created_at);

-- One row for each call to a language model.
create table agents.llm_calls (
    id              bigint generated always as identity primary key,
    job_id          uuid references agents.jobs(id) on delete cascade,
    agent           text not null,
    model           text not null,
    prompt_version  text not null,
    outcome         text not null,
    input_tokens    integer not null default 0,
    output_tokens   integer not null default 0,
    cost_usd        numeric(12, 6) not null default 0,
    latency_ms      integer not null default 0,
    created_at      timestamptz not null default now()
);
create index llm_calls_created on agents.llm_calls (created_at);
alter table agents.llm_calls owner to agents;

-- Which version of a strategy produced a result.
alter table screener.runs add column strategy_version text not null default '';
create index runs_created on screener.runs (created_at);
