-- One schema and one login role per service. No role can read another service's tables.
create schema marketdata authorization marketdata;
create schema screener   authorization screener;
create schema agents     authorization agents;
alter role marketdata set search_path = marketdata;
alter role screener   set search_path = screener;
alter role agents     set search_path = agents;
revoke all on schema public from public;

create table marketdata.instruments (
    symbol            text primary key,
    name              text not null default '',
    instrument_token  bigint not null,
    active            boolean not null default true
);

create table marketdata.candles (
    symbol  text   not null references marketdata.instruments(symbol),
    date    date   not null,
    open    double precision not null,
    high    double precision not null,
    low     double precision not null,
    close   double precision not null,
    volume  bigint not null,
    primary key (symbol, date),
    check (low <= high and close > 0 and volume >= 0)
);

-- One row per symbol for each stored snapshot date. JSONB, so that a new feature
-- needs a code change but no schema migration.
create table marketdata.features (
    symbol  text  not null references marketdata.instruments(symbol),
    date    date  not null,
    data    jsonb not null,
    primary key (symbol, date)
);
create index features_date on marketdata.features (date);

-- Your own holdings. The latest sync replaces the previous one.
create table marketdata.holdings (
    symbol         text primary key,
    quantity       double precision not null,
    average_price  double precision not null,
    last_price     double precision not null,
    synced_at      timestamptz not null default now()
);

create table screener.custom_strategies (
    id          text primary key,
    name        text not null,
    definition  jsonb not null,
    created_at  timestamptz not null default now()
);

create table screener.runs (
    id           uuid primary key,
    strategy_id  text not null,
    request      jsonb not null,
    as_of        date not null,
    matched      integer not null,
    symbols      text[] not null,
    created_at   timestamptz not null default now()
);

create table agents.jobs (
    id           uuid primary key,
    question     text not null,
    status       text not null check (status in ('queued','running','done','refused','failed')),
    result       jsonb,
    created_at   timestamptz not null default now(),
    finished_at  timestamptz
);

-- Every message one agent sends another. This is the audit trail.
create table agents.messages (
    job_id      uuid not null references agents.jobs(id) on delete cascade,
    seq         integer not null,
    sender      text not null,
    recipient   text not null,
    kind        text not null,
    payload     jsonb not null,
    created_at  timestamptz not null default now(),
    primary key (job_id, seq)
);

alter table marketdata.instruments owner to marketdata;
alter table marketdata.candles owner to marketdata;
alter table marketdata.features owner to marketdata;
alter table marketdata.holdings owner to marketdata;
alter table screener.custom_strategies owner to screener;
alter table screener.runs owner to screener;
alter table agents.jobs owner to agents;
alter table agents.messages owner to agents;
