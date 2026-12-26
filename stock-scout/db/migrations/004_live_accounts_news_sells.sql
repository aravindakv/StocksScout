-- Live prices: only the latest one for each stock.
create table marketdata.quotes (
    symbol          text primary key references marketdata.instruments(symbol) on delete cascade,
    price           double precision not null check (price > 0),
    previous_close  double precision not null check (previous_close > 0),
    open            double precision,
    at              timestamptz not null
);

-- Company accounts from files that the user imported.
create table marketdata.accounts (
    symbol       text primary key references marketdata.instruments(symbol) on delete cascade,
    data         jsonb not null,
    source       text not null,
    imported_at  timestamptz not null default now()
);

-- Headlines only, with a link to the full text.
create table marketdata.news (
    id         bigint generated always as identity primary key,
    symbol     text not null references marketdata.instruments(symbol) on delete cascade,
    title      text not null,
    url        text not null,
    source     text not null,
    published  timestamptz not null,
    unique (symbol, url, title)
);
create index news_by_stock on marketdata.news (symbol, published desc);
alter table marketdata.quotes owner to marketdata;
alter table marketdata.accounts owner to marketdata;
alter table marketdata.news owner to marketdata;

-- Plans can now also sell holdings, or protect them with a stop-loss.
alter table orders.plans add column kind text not null default 'buy' check (kind in ('buy', 'sell', 'stop'));
alter table orders.lines add column trigger_price numeric(14, 4) check (trigger_price > 0);
