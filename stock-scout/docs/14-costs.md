# 14 Costs

Prices were checked on 24 December 2026, those for Claude on 26 December, at ₹92.7 to the dollar. Look them up again before you rely on them.

## Summary

| Setup | Per month |
|---|---|
| All services local, no language model | **₹0** |
| Plus your Claude subscription | **₹0 extra**, within the limits of your plan |
| Plus the Claude API, 220 questions a month | **about ₹360 to ₹710** |
| Plus an API, daily budget used up every day | **about ₹1,440 at most** |

## What is free

| Item | Cost | Note |
|---|---|---|
| Kite CLI, historical prices included | ₹0 | Works with the normal Kite login |
| Docker Engine on Linux | ₹0 | |
| PostgreSQL, Redis, nginx, Prometheus, Python, LangGraph | ₹0 | |
| Disk space | about 3 GB of data for all companies on NSE | Estimated from a test with 2,400 stocks of six years each, which took 1.2 GB |

### Compared with Kite Connect

The other official way to get prices is the Kite Connect API, at ₹500 a month for each API key ([Zerodha](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/how-do-i-sign-up-for-kite-connect)). Its free "Personal" plan has no price data. You would need the paid plan for live prices inside your own services, or to serve an app that logs in through a web page. For a screen after market close, Kite CLI is enough.

### Company accounts

Exporting a whole screen from Screener.in as a CSV was a feature of its paid plan when this was written; see its website for the price. The Excel file of a single company comes from the company's page. `scripts/download.sh accounts` uses IndianAPI instead, whose free plan has [500 requests a month](https://tapetide.com/compare/best-api-indian-stock-market-data), one for each stock. The system works without all of them and then judges prices only.

### Tax

The largest cost of a strategy that trades often is capital gains tax: 20% of the gain on shares held up to 12 months. The backtest shows it (guide 07), and Holdings shows it before you sell (guide 16).

## Your Claude subscription

No extra bill, as long as paid usage beyond your limits is off in your Claude settings. Each call uses up some of the limits that you share with your chats (guide 18). A typical day needs about 20 calls: five questions with two calls each, five explanations, and a few for headlines. `CLAUDE_CALLS_PER_DAY=150` is the upper limit.

## The Claude API

Prices per million tokens ([Anthropic](https://platform.claude.com/docs/en/about-claude/pricing)):

| Model | Input | Output |
|---|---|---|
| Claude Haiku 5.5 | $0.10 | $0.50 |
| Claude Sonnet 5.6 | $2.00 | $10.00 |
| Claude Opus 5.6 | $4.00 | $20.00 |

| Task | Input tokens | Output tokens | Cost |
|---|---|---|---|
| Understand a question, Haiku | 2,000 | 1,000 | $0.0007 |
| Explain a screen, Sonnet | 1,000 | 1,500 | $0.0170 |
| **One question together** | | | **$0.0177, about ₹1.64** |
| Explain one suggestion, Sonnet | 1,300 | 1,200 | $0.0146, about ₹1.35 |
| Read 40 headlines, Haiku | 1,500 | 1,500 | $0.0009, about ₹0.08 |

If the critic sends the text back once, the analyst runs twice: $0.0347, about ₹3.22. The input sizes follow from the real prompts. The output sizes are estimates that include hidden reasoning, and they decide the bill. Check yours after some days with the metric `llm_spend_today_usd`, or in the Claude Console.

| Questions a month | No corrections | Every text corrected once |
|---|---|---|
| 22 (one per trading day) | ₹36 | ₹71 |
| 220 | ₹361 | ₹708 |

The daily budget of $0.50 is enough for about 28 questions without corrections. Questions that need no model, and answers from memory, cost nothing and are not counted here. Taxes come on top if they are charged to your account. Max, Ultra and Team plans include monthly credits for the API (guide 18).

OpenAI works as well. `gpt-6-luna` costs the same as Haiku, and `gpt-6.1-terra` ($1.00 and $5.00) about half as much as Sonnet.

### The upper limit

`DAILY_BUDGET_USD=0.50` stops all calls for the rest of the day (UTC) once $0.50 is used. In a month of 31 days that is at most $15.50, about ₹1,440. The system then continues without a model.

### Ways to pay less

- Set `ANALYST_MODEL=claude-haiku-5-5`. A question then costs about $0.0016, or ₹0.14. Expect more corrections by the critic.
- Run screens yourself and use the agents only for questions that are hard to express.
- Stay with `LLM_PROVIDER=stub`. Screens, criteria and backtests never use a model.

## Trading costs

If you place orders, brokerage, taxes and charges apply as usual. The order desk shows them before you confirm, as Kite calculates them. The backtest assumes 0.15% per purchase and per sale; change `cost_pct_per_trade_side` to match your own.
