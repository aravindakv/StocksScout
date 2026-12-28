# Stock Scout

A multi-agent stock screener for NSE shares. It runs on your own computer with Docker and reads prices through Zerodha's Kite CLI. It combines strategies into a best-fit list, shows live prices, reads company accounts and headlines that you import, and suggests with reasons what to buy, keep or sell. It buys, sells and sets stop-losses after you confirm each plan.

Start with [docs/00-START-HERE.md](docs/00-START-HERE.md). Open in the browser: [the strategies and the Kite API](docs/strategies-and-kite-api.html), [the design](docs/design.html).

Real data by itself: `scripts/loader.sh install` once, then `docker compose up -d --build --wait`, and `kite auth login` once a day ([docs/11-docker.md](docs/11-docker.md), section 6).

Add a strategy: put a file into `plugins/strategies/` while the system runs ([docs/06-strategies.md](docs/06-strategies.md)).

Use your Claude subscription: [docs/18-language-model.md](docs/18-language-model.md).

Orders: [docs/16-orders.md](docs/16-orders.md). The order desk starts in practice mode.
