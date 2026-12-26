alter table marketdata.instruments add column tick_size double precision not null default 0.05;

-- Order plans. A plan is a proposal: nothing in Docker can turn it into an order. The order desk
-- on the host reads it, shows it to you, and places the orders after you confirmed them there.
create schema orders authorization orders;
alter role orders set search_path = orders;

create table orders.plans (
    id               uuid primary key,
    owner            text not null,
    idempotency_key  text not null,
    status           text not null default 'waiting' check (status in ('waiting', 'claimed', 'cancelled')),
    as_of            date not null,
    created_at       timestamptz not null default now(),
    expires_at       timestamptz not null,
    claimed_at       timestamptz,
    unique (owner, idempotency_key)
);

create table orders.lines (
    plan_id      uuid not null references orders.plans(id) on delete cascade,
    line         integer not null,
    symbol       text not null,
    name         text not null,
    quantity     integer not null check (quantity > 0),
    last_close   numeric(14, 4) not null,
    limit_price  numeric(14, 4) not null check (limit_price > 0),
    tick_size    numeric(10, 4) not null,
    state        text not null default 'waiting',
    order_id     text,
    message      text not null default '',
    updated_at   timestamptz not null default now(),
    primary key (plan_id, line),
    unique (plan_id, symbol)
);
alter table orders.plans owner to orders;
alter table orders.lines owner to orders;
