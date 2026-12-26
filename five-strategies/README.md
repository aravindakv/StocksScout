# Five more strategies for Stock Scout

| Strategy | File in `plugins/strategies/` | Needs | Backtest |
|---|---|---|---|
| Market filter (Nifty 200-day) | `market_regime.py` | NIFTYBEES in your stock list | Yes |
| Volatility-adjusted momentum | `vol_adjusted_momentum.py` | Prices | Yes |
| 52-week-high ranking | `high_52w_rank.py` | Prices | Yes |
| Piotroski F-score | `piotroski_f_score.py` | Screener.in file | No |
| Value composite | `value_composite.py` | Screener.in file | No |

The last two use company figures, and only today's figures are known. The backtest refuses them, because using them for earlier years would be looking into the future.

## Install

Commit your project to Git first. Unpack this folder **next to** `stock-scout`, not inside it.

```bash
python3 five-strategies/install.py stock-scout            # shows what would change
python3 five-strategies/install.py stock-scout --write    # makes the changes and runs the gate
```

All six plug-in files should say `OK`. The market filter also gets the warning `it matched more than half of the sample data`. That is expected: it lets all stocks through or none.

Then rebuild, because the core changed too, and calculate the new price fields:

```bash
cd stock-scout
.venv/bin/python -m pytest -q tests/unit/test_five_strategies.py    # 26 passed
docker compose up -d --build --wait
scripts/sync.sh --rebuild
```

If you are following the build guide, wait until you have the complete project.

**If you installed the first edition,** run the same two commands. `earnings_drift.py` and its helper `volume_shock.py` move to the backup folder, and the new strategy takes their place.

**Undo:** the old versions of changed files are in `stock-scout/.before-five-strategies/`. With Git, restore the commit from before.

### Why the core had to change

Copying plug-in files alone is not enough. The gate rejected any strategy that uses company figures, and the importer skipped the columns that these strategies need. The installer changes four files: `extra_fields.py`, `accounts.py`, `today.py` and `check.py`. It adds `scout_sdk/account_fields.py` and updates the tests. If one of the four looks different from what it expects, it changes nothing.

## Add the data

**1. NIFTYBEES, for the market filter.** Add one line to `data/universe.csv`, then run `scripts/sync.sh`:

- starter file: `Nifty 50 ETF,NIFTYBEES`
- NIFTY 500 file from NSE: `Nifty 50 ETF,,NIFTYBEES,EQ,`

Without it, the filter uses the share of stocks above their own 200-day average instead. NIFTYBEES is then in your list like any stock, so other strategies, such as Calm uptrend, can show it.

**2. Company figures, for F-score and value.** On Screener.in, run a broad screen such as `Market Capitalization > 1000`. With "Edit columns", add:

- Piotroski score
- Price to Earning, Price to book value, Price to Sales, Dividend yield

Exporting a whole screen as CSV was a paid Screener.in feature when I last checked. The free Excel file of a single company does not contain these figures, so without the export only the first three strategies work.

Export the CSV and import it:

```bash
scripts/import.sh accounts ~/Downloads/my-screen.csv
```

The output names every column it skipped. **If one from this list is skipped, its name in your file differs:** add that name, in small letters, to `NEW_COLUMNS` in `scout_sdk/account_fields.py` and rebuild. Import again after each results season.

## Use them

| Aim | Combine with **+** | Strategies that must match |
|---|---|---|
| Steady core | Value composite + Piotroski F-score | 2 of 2 |
| Trend core | Volatility-adjusted momentum + Calm uptrend + Market filter | 3 of 3 |
| Trend core, second version | 52-week-high ranking + Calm uptrend + Market filter | 3 of 3 |

**The market filter works only if all strategies must match.** Give it the lowest weight (0.1), because its ranking (most traded first) says nothing about quality.

## Good to know

- **Momentum or 52-week high, not both.** They find many of the same stocks. Back-test each with the market filter and keep one.
- **52-week-high ranking** is not the same as your `breakout_52w_high.py`. That one waits for a day of heavy trading near the high. This one compares all stocks and is meant to be held for months. In a falling market the closest stocks can still be far below their high.
- **Momentum:** this is my version of the idea behind NSE's index, not NSE's exact formula.
- **F-score:** the score comes from Screener.in and is not recalculated. Matches are ranked by price-to-book. Banks, lenders and insurers are recognised by the industry in the CSV; the Excel file of a single company has no industry, so there they are not left out.
- **Value:** there is no limit per industry. Look at the list before you spread money over it.
- **None of the five sells for you.** Exit ideas are in `nse-strategies.md`.
- The default numbers are starting points, not tuned values.
