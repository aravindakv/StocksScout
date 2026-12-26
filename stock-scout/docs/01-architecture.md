# 01 Architecture

## Overview

```mermaid
flowchart LR
  subgraph PC["Your computer"]
    Kite["Kite CLI<br/>(holds the login)"] --> Collector
    subgraph Docker
      LB["Load balancer<br/>nginx"] --> GW["Gateway ×2-4<br/>sign-in, rate limits, web page"]
      GW --> SC["Screener ×2-4<br/>strategies, criteria, backtests"]
      GW --> MD["Market data<br/>candles, fields, holdings"]
      GW --> OR["Orders<br/>allocations, plans"]
      GW --> AG["Agents API"]
      AG --> Q[("Redis<br/>job queue")]
      Q --> W["Agent worker ×1-4"]
      W --> SC
      W --> MD
      SC --> MD
      PL["plugins folder<br/>your strategies and fields"] --> SC
      PL --> MD
      MD --> DB[("PostgreSQL<br/>one schema per service")]
      SC --> DB
      AG --> DB
    end
    Browser --> LB
    Collector -- "candles, holdings" --> LB
    Desk["Order desk<br/>you confirm here"] -- "fetches plans" --> LB
    Desk -- "confirmed orders" --> Kite
  end
  Kite <-.-> Z["Zerodha"]
  W <-. "optional, with an API key" .-> O["Claude API or OpenAI"]
  CP["scripts/claude.sh"] <-. "optional, fetches questions" .-> LB
  CP <-. "your subscription" .-> CL["Claude"]
```

## The services

| Service | Job | Owns |
|---|---|---|
| Collector | Runs `kite` on the host and pushes candles, holdings and live prices; imports your files with accounts and news | nothing |
| Load balancer | Spreads requests over the gateway replicas | nothing |
| Gateway | The only way in: sign-in, roles, rate limits, a fixed list of routes | schema `gateway`, rate counters in Redis |
| Market data | Stores candles, live prices, accounts and headlines; calculates the fields | schema `marketdata` |
| Screener | Runs strategies, criteria, backtests and the rules for suggestions | schema `screener` |
| Orders | Suggests allocations and stores order plans. It has no connection to Kite | schema `orders` |
| Order desk | Runs on the host. Shows a plan with live figures, asks for confirmation, then buys, sells or sets stop-losses (guide 16) | a journal in your home folder |
| Agents API | Accepts questions and returns answers | schema `agents`, the queue |
| Agent worker | Runs the agents, one question at a time. When idle, it lets the model read new headlines | nothing |
| Claude program | Optional. Runs on the host, fetches questions for the model and asks Claude with your subscription (guide 18) | your Claude login |

Gateway, screener, market data and worker keep no state of their own, so you can run several of each. Strategies are not part of any service: they are files in `plugins/`, loaded while the system runs (guide 06).

## The agents

A question passes through seven agents. Each hands a typed message to the next, and every message is stored, so you can see later why an answer came out as it did.

```mermaid
flowchart LR
  U([Question]) --> G[Guard] --> P[Planner] --> S[Screener] --> H[Portfolio] --> A[Analyst] --> C[Critic]
  C -- "problems found" --> A
  C -- "approved" --> O[Composer] --> R([Answer])
  G -- "refused" --> O
```

| Agent | Uses a language model | Task |
|---|---|---|
| Guard | no | Refuses orders, secrets and attempts to change the rules |
| Planner | if the words are not clear | Turns the question into one to four strategies, their settings and extra criteria |
| Screener | no | Runs the screen through the screener service |
| Portfolio | no | Marks stocks that you hold already |
| Analyst | yes | Explains the result in plain words |
| Critic | no | Compares every number in the text with the data, and sends mistakes back |
| Composer | no | Puts the answer together |

The model never fetches data, never calculates and never decides what matches. It translates a question into settings, and a result into sentences. If it is unavailable, both steps have a fallback without a model.

## Decisions and their reasons

**The Kite login stays outside Docker.** A Kite session can place orders. It therefore stays in the Kite CLI on your computer, and the collector pushes data inwards. If a container were ever compromised, it would hold prices, not your trading account.

**Orders are prepared in Docker and confirmed outside.** The web page can only store a plan. The program that can order runs next to Kite CLI, shows the plan again with live prices, and waits until you type the confirmation. A stolen web password, a faulty plug-in or a tricked agent can therefore never buy anything.

**Kite CLI instead of Kite Connect.** Zerodha released its official command-line program in 2026. It uses your normal login, returns historical candles as JSON, and needs no paid API plan. Its price is a daily login by hand, because sessions end at about 06:00 each morning. That suits a system that runs once a day after the market closes.

**Python for all services.** The agent and data libraries (LangGraph, pandas) are at home in Python, and one language keeps a one-person project manageable. The services talk over HTTP with the shapes in `scout/common/contracts.py`. If you want Kotlin in the project, the gateway is the best candidate to rewrite in Spring Boot or Ktor: it contains no data work, and the other services would not notice.

**One database server, separate schemas.** Each service signs in with its own role and cannot read the tables of another. This gives the independence of separate databases without running a server for each on a laptop.

**A queue in front of the agents.** An answer can take half a minute. The queue lets the web page return at once, absorbs bursts, and gives the autoscaler a clear signal.

**Agents inside one worker process.** The agents exchange typed messages in memory instead of over the network. Seven network services would add failures and no benefit, because the agents always run one after another. The message types in `messages.py` would let you split them later.

**No Kubernetes.** Docker Compose runs everything on one computer. Guide 12 adds the one thing it lacks, an autoscaler.
