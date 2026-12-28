-- What a company does and how large it is, to spread the money.
alter table marketdata.instruments add column sector text not null default '';
alter table marketdata.instruments add column size text check (size in ('Large', 'Mid', 'Small'));

-- Your own purchases and sales from Zerodha's tradebook. The tax depends on when you bought.
create table marketdata.trades (
    trade_id  text not null,
    symbol    text not null,
    day       date not null,
    side      text not null check (side in ('buy', 'sell')),
    quantity  double precision not null check (quantity > 0),
    price     double precision not null check (price >= 0),
    primary key (day, trade_id, symbol, side)
);
alter table marketdata.trades owner to marketdata;
