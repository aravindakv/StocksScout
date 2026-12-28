# 15 Daily use and maintenance

## The daily routine

```bash
kite auth login          # once a day, in the morning if you want live prices
```

That is all, if the loader is installed (guide 11, section 6). Open <http://localhost:8080>. A line at the top says what is being loaded, or that Kite wants you to sign in. The date beside the title is the date of the prices.

| Command | What it does |
|---|---|
| `scripts/loader.sh status` | Is it running, and what did it do last |
| `scripts/loader.sh log` | Follow every step |
| `scripts/loader.sh stop`, `start`, `restart` | For tests with invented stocks, or after a change in the code |

By hand, without the loader: `scripts/sync.sh` after 16:00, `scripts/live.sh` during market hours, and `scripts/download.sh all`.

## Backups

**`scripts/backup.sh`**

```bash
#!/usr/bin/env bash
# Writes a compressed database dump to backups/ and keeps the newest 14.
#   scripts/backup.sh
#   scripts/backup.sh restore backups/scout-20260105-1830.dump
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "${1:-}" == "restore" ]]; then
  file="${2:?name the dump to restore}"
  [[ -f "$file" ]] || { echo "no such file: $file" >&2; exit 1; }
  read -r -p "Replace ALL data in the database with $file? Type yes: " answer
  [[ "$answer" == "yes" ]] || { echo "nothing changed"; exit 1; }
  docker compose stop gateway marketdata screener agents worker
  docker compose exec -T postgres pg_restore -U postgres -d scout --clean --if-exists --single-transaction < "$file"
  docker compose up -d
  exit 0
fi

umask 077 # the dump contains your holdings
mkdir -p backups
file="backups/scout-$(date +%Y%m%d-%H%M%S).dump"
docker compose exec -T postgres pg_dump -U postgres -d scout --format=custom > "$file.part"
mv "$file.part" "$file" # a dump that failed half way never gets the final name
ls -1t backups/scout-*.dump | tail -n +15 | xargs -r rm --
echo "wrote $file ($(du -h "$file" | cut -f1))"
```


```bash
scripts/backup.sh
scripts/backup.sh restore backups/scout-20261224-214317.dump
```

Prices can always be loaded again. What you would miss are your saved strategies and the question log.

## What is deleted by itself

| Data | After |
|---|---|
| Questions, agent messages, model calls | 90 days |
| Order plans in the database | 1 year |
| Headlines | 90 days |
| Live prices | Used for 10 minutes, then ignored |
| History of runs | 1 year |
| Metrics | 35 days |
| Backups | When there are more than 14 |

## Upgrades

| What | How | Then |
|---|---|---|
| Kite CLI | `kite upgrade` | `pytest tests/contract` |
| Python packages | `.venv/bin/pip install -U -e ".[…]"` and `docker compose build --no-cache` | All tests |
| nginx, Redis, Prometheus | Change the version in `docker-compose.yml` | End-to-end tests |
| PostgreSQL, new main version | Backup, `docker compose down --volumes`, change the version, start, restore | End-to-end tests |

## Troubleshooting

| You see | Cause | Do this |
|---|---|---|
| `no values yet for live_…` | The live program does not run | `scripts/live.sh` during market hours |
| `no values yet for acc_…` | No accounts imported | `scripts/download.sh accounts` or `scripts/import.sh accounts FILE` |
| A sale or a triggered stop-loss is rejected for lack of authorisation | No DDPI, and the shares were not authorised that day | Guide 16, section 5 |
| A new strategy does not appear | It was rejected | System button, or `python -m scout_sdk.check FILE` |
| `no values yet for …` | A new field was never calculated | `scripts/sync.sh --rebuild` |
| `your role (…) does not allow this` | The role lacks the permission | `scout.gateway.users role NAME ROLE` |
| `Kite is not ready. Run kite auth login` | The session has ended | Sign in, then sync again |
| `the sector of your stocks is not known yet` | No column `Industry` in the list | Guide 05, section 5, then sync |
| `the size of your stocks is not known yet` | AMFI's list is missing | `scripts/download.sh sizes` |
| `not_downloaded … answered 403` | The site refuses programs | Save the file with your browser and use `scripts/import.sh` |
| `three answers without figures` | The free service changed its answers | `scripts/download.sh accounts --show INFY`, and look at the stored answer |
| The tax shows two amounts | The day of the purchase is not known | Guide 16, "The tax of a sale" |
| `only_your_list` in the sync output | AMFI's list of companies could not be loaded | `scripts/download.sh sizes`, or by hand (guide 17); then sync |
| `not_on_nse` in the sync output | Symbol renamed or delisted | Update `data/universe.csv` |
| `no market data yet` | Nothing loaded yet | `scripts/loader.sh status`; by hand `scripts/sync.sh`, or `scripts/sync.sh --demo` for invented stocks |
| `run scripts/make_env.py first` | No `.env` | Create it |
| `password authentication failed` in the logs | `.env` was replaced, the database is older | Restore the old `.env`, or `docker compose down --volumes` and start again |
| `port is already allocated` | Port 8080 is taken | Set `PORT=8070` in `.env`. The order desk uses 8090 |
| "Written without the language model (… daily budget reached)" | The day's budget is used | Wait, or raise `DAILY_BUDGET_USD` |
| "Written without the language model (… AuthenticationError)" | Wrong API key | Correct `.env`, then `docker compose up -d worker` |
| "Written without the language model (… claude.sh …)" | The Claude program is not running | `scripts/claude.sh`; more in guide 18, part 7 |
| A question stays on "The agents are working" | Worker is down | `docker compose ps`, `docker compose logs worker` |
| Fewer stocks than expected | The ₹5 crore limit or the one-year minimum | Lower "Least traded value" |
| `CloudflareBlocked` | Kite's protection blocked the request | Wait some minutes, then try once |

## Security

- Never commit `.env`, and never share `~/.config/kite/config.json`. If the Kite file leaks, run `kite auth logout` at once; it cancels the session.
- Keep the page on `localhost`. To use it from your phone, connect both devices with a VPN such as WireGuard or Tailscale, serve it over HTTPS, and set `COOKIE_SECURE=true`. Do not open a port in your router.
- `docker compose down` when you do not need the system.

## Legal limits

This is general information, not legal advice.

- **For yourself only.** This matters more since the system gives suggestions. In India, anyone who gives others research or recommendations on securities as a service generally needs to be registered with SEBI as a research analyst. Screening for your own decisions is a different matter. Ask a professional before you share results publicly, offer the page to others or charge for it.
- **Price data** comes from the exchanges through Zerodha, for your own use. Do not republish it.
- **Orders.** Since 1 April 2026, orders through Zerodha's Kite Connect API must come from a registered static IP address, among other rules ([Zerodha](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip)). For orders through Kite CLI, which this system uses, a Zerodha employee answered that no static IP address is needed ([comments of 23 December 2026](https://zerodha.com/z-connect/featured/introducing-kite-cli)). Rules like this change, so ask Zerodha if an order is refused for that reason.

## Ideas for later

- A history of company accounts, so that rules on them can be tested on the past.
- A history of index members, which would remove most of the survivorship bias.
- A weekly summary of how last month's picks have done since.
- Alerts when a stock enters a saved strategy.
- A target price together with the stop-loss. Kite's two-leg GTT would be the way to add it.
