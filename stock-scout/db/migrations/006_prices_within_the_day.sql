-- Prices in steps of five minutes, for the graphs of one day and five days. Kept for about two weeks.
create table marketdata.minutes (
    symbol  text not null references marketdata.instruments(symbol) on delete cascade,
    at      timestamptz not null,
    open    double precision not null,
    high    double precision not null,
    low     double precision not null,
    close   double precision not null check (close > 0),
    volume  bigint,                          -- unknown while the price comes from the live program
    live    boolean not null default false,  -- true: put together today, to be replaced after the close
    primary key (symbol, at)
);
alter table marketdata.minutes owner to marketdata;
