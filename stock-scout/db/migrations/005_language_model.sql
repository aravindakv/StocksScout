-- What the language model says about a headline. Empty until it has read it.
alter table marketdata.news add column kind text;
alter table marketdata.news add column serious boolean;
create index news_unread on marketdata.news (published desc) where kind is null;

-- A job can also explain one suggestion, and it knows whether the owner of the installation asked.
alter table agents.jobs add column symbol text;
alter table agents.jobs add column is_owner boolean not null default false;
