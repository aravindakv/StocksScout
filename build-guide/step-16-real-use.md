# Step 16: Real prices, a real model, real orders

**Goal:** daily use. There is no new code. Take the parts one at a time, and stop wherever you like: each is useful without the next.

## Part A: Real prices

**More about it:** `docs/05-kite-account.md`, sections 5 and 6

```bash
kite auth login                       # once a day
docker compose up -d --build --wait
scripts/loader.sh status              # installed in step 14; it loads everything by itself
```

Without the loader, `scripts/sync.sh` loads the prices once.

**Check:** the page shows the date of the last trading day. Pick three stocks and compare close, 52-week high and 200-day average with a chart in Kite. They must agree closely.

All companies on NSE are loaded, the largest first. That takes one to two hours the first time. For the sectors of about 750 companies, save the NIFTY Total Market list as `data/universe.csv` (`docs/05-kite-account.md`, section 5). To load only the stocks of that file, set `STOCKS=list` in `.env`.

## Part B: Live prices, accounts, news, suggestions

**More about it:** `docs/17-suggestions.md`

```bash
scripts/download.sh accounts --show INFY           # needs a free key, see below
cp ~/Downloads/tradebook-*.csv data/trades/         # from Zerodha Console, for the tax
```

The loader does the rest: live prices during market hours, sizes from AMFI and accounts once a day, NSE's announcements every hour, and your tradebooks. Each has its own command as well (guide 17).

For the accounts, get a free key at <https://indianapi.in> and write it into `.env`: `INDIANAPI_KEY=…`. The free plan has 500 requests a month, one for each stock. **Look at the first `--show` before you load the rest:** this program was written after public descriptions of the answers and has never seen a real one.

If a download is refused, save the file with your browser and import it: `scripts/import.sh news FILE`, `accounts FILE` or `sizes FILE`.

**Check:** compare the live price of three stocks with Kite, and their figures with Screener.in. Under **Holdings**, compare the tax with the tax P&L in Zerodha Console. Then open **Suggestions**, press **Check these rules on the past**, and read the first sentence before you trust any label.

## Part C: Your Claude subscription (optional)

**More about it:** `docs/18-language-model.md`

```bash
curl -fsSL https://claude.ai/install.sh | bash
claude auth login
scripts/claude.sh --check
```

Put `LLM_PROVIDER=claude-plan` into `.env`, run `docker compose up -d --wait`, and keep `scripts/claude.sh` open in a second window.

**Check:** the System button says "Your Claude subscription is connected". Measure it before you trust it:

```bash
LLM_PROVIDER=claude-plan .venv/bin/python scripts/evaluate_agents.py
```

Then press **Explain in plain words** below a suggestion, and compare each number in the text with the reasons above it.

## Part D: Practice orders

**More about it:** `docs/16-orders.md`, section 1

```bash
scripts/desk.sh
```

Send a plan from the page, review it in the desk, and type the confirmation, for example `TEST 2`.

Then open **Holdings** and practise a sale and a stop-loss as well.

**Check:** every order says "Nothing was sent". Your order book and your GTT list in Kite are unchanged. Do this on several days before you go on.

## Part E: One real share, in and out

**More about it:** `docs/16-orders.md`, sections 5 to 7. **From here on, you spend real money.**

1. Set `DESK_LIVE=true`, `DESK_MAX_ORDER_INR=2000` and `DESK_MAX_DAY_INR=5000`, and the same for the two `DESK_MAX_SELL_…` limits, in `.env`, and restart the desk. Its top line is now red.
2. Buy one share of a liquid stock whose price is below the limit.
3. When it is delivered, authorise it in Kite (Holdings, Authorise) unless you have a DDPI, and set a stop-loss. Look at it in Kite, and delete it there.
4. Sell the share.

**Check:** the order in Kite has the same stock, quantity and limit price that you confirmed. Press **Refresh** in the desk until it says `filled`, `rejected` or `cancelled`.

This path has been tested with the real Kite CLI against an imitation of Zerodha's server, never with a real account. Yours is the first. Set `DESK_LIVE=false` again afterwards.

Without a DDPI, a stop-loss works only on days on which you have authorised the shares.

## Before you act on a result

A match means that past prices met a rule. A suggestion means that more rules spoke for a stock than against it. Neither knows your finances. Backtest a combination, follow it on paper for some months, and read `docs/15-operations.md` for the legal limits before you share results with others.
