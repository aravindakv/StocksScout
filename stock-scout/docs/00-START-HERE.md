# Stock Scout: start here

Stock Scout is a web application that runs on your own computer. It reads daily prices and your holdings from Zerodha through the official Kite CLI, filters and ranks NSE stocks with 13 strategies plus any that you add, combines several of them into a best-fit list, and lets a group of AI agents answer questions such as *"stocks that did not cross the 200-day average and all-time high"*.

It shows live prices during the day, reads company accounts and headlines from files that you import, and suggests what to buy, keep or sell, with its reasons. It can buy, sell and set stop-losses after you confirm. The part in Docker cannot place orders at all. Only the order desk on your computer can, one plan at a time, after you type a confirmation. It starts in practice mode, in which nothing is sent.

## Two documents to read in the browser

- [strategies-and-kite-api.html](strategies-and-kite-api.html) explains all 13 strategies with charts, how to combine them, the way from a result to an order, and which Kite functions exist and are used.
- [design.html](design.html) explains requirements, page design, architecture, data flow, orders, scaling, expiry times, idempotency, observability, service targets, grounding and roles, with diagrams. It is the "why"; the guides below are the "how".

## The guides

Work through them in order. Each ends with a checkpoint that you can run before you go on.

| Guide | You get |
|---|---|
| [01 Architecture](01-architecture.md) | The services, the agents, and why they are split this way |
| [02 Install the tools](02-install-tools.md) | Docker, Python, Kite CLI, the project folder |
| [03 Shared foundation](03-foundation.md) | Logging, health checks, circuit breaker, retries, database roles |
| [04 Market data](04-market-data.md) | The database and the fields that strategies use |
| [05 Connect your Kite account](05-kite-account.md) | Login, the wrapper that can only read, the daily sync |
| [06 Strategies as plug-ins](06-strategies.md) | The 13 strategies, and how to add your own while the system runs |
| [07 Your own criteria and backtests](07-criteria-and-backtests.md) | Combining strategies and criteria, saving them, testing them on the past |
| [08 Agents and language model](08-agents.md) | The LangGraph agents, the queue, the budget |
| [09 Guardrails](09-guardrails.md) | What the system refuses, and how invented numbers are caught |
| [10 Gateway and web page](10-gateway-and-web.md) | Sign-in, roles, rate limits, the browser page |
| [11 Run it with Docker](11-docker.md) | The complete system on your computer |
| [12 Load balancing, failures, autoscaling](12-resilience.md) | Drills that show each mechanism working |
| [13 Testing](13-testing.md) | The test framework and what each layer proves |
| [14 Costs](14-costs.md) | What it costs per month |
| [15 Daily use and maintenance](15-operations.md) | Backups, upgrades, troubleshooting, legal limits |
| [16 Orders](16-orders.md) | Buying, selling and stop-losses through the order desk; practice mode first |
| [17 Live prices, accounts, news, suggestions](17-suggestions.md) | What feeds a suggestion, and how to change its rules |
| [18 Claude subscription and language model](18-language-model.md) | Connect your Claude plan, and see where a model works and where it does not |

## Two ways to use them

**Run it first.** Unpack `stock-scout.zip`, then follow guides 02 and 11. With the built-in demo data you need neither a Kite login nor a language model.

**Build it yourself.** Follow [the build guide](build-guide/00-READ-ME-FIRST.md). It has 16 steps, each with its files, its own test and something to try by hand. The guides here explain the same code by topic; use them when you want to know why.

## Quick start

After guide 02, in the project folder:

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[marketdata,screener,agents,gateway,orders,collector,dev]"
.venv/bin/python scripts/make_env.py        # asks for a user name and password
docker compose up -d --build --wait
scripts/sync.sh --demo                      # 60 invented stocks
```

Open <http://localhost:8080> and sign in.

## What it costs

| Setup | Per month |
|---|---|
| Everything on your computer, no language model | ₹0 |
| With your Claude subscription | ₹0 extra, within your plan's limits |
| With the Claude API, about 10 questions every trading day | about ₹360 to ₹710 |
| The most the default budget limit allows | about ₹1,440 |

Kite CLI provides historical prices without the ₹500-a-month Kite Connect plan. Guide 14 shows the arithmetic.

## What was tested, and what was not

Tested while writing these guides:

- The automated tests, including against a real PostgreSQL.
- The complete Docker setup: every service, the load balancer, the autoscaler, backup and restore, and adding a strategy to the running system.
- The collector with the real Kite CLI 0.2.11, built from Zerodha's source, against an imitation of Kite's API.
- The way to your Claude subscription with the real Claude Code 2.1.358, against an imitation of the Claude API and with an invented login.
- The order desk with the same Kite CLI, in practice mode and with orders placed at the imitation, never at Zerodha.

Not tested, because it was not possible there:

- **A login to a real Zerodha account.** Your first real sync is the first one.
- **A real order, sale or stop-loss.** Begin in practice mode, then with a single share.
- **Files from Screener.in and real news feeds.** The importers were tested with files built after public descriptions of the formats. Compare your first import with the website.
- **Your Claude login, and answers from a real model.** Run `scripts/evaluate_agents.py` as guide 18 shows before you rely on them.
- **The official Docker images.** Docker Hub was not reachable, so locally built images with PostgreSQL 16, Redis 7.0, nginx 1.24 and Prometheus 2.45 took their place. The Compose file asks for newer versions of each.

## Before you act on a result

A match means that past prices met a rule. A suggestion means that more rules spoke for a stock than against it. Neither knows your finances. The backtest in guide 07 often shows that a strategy is no better than picking at random, and it is there to be believed when it does.
