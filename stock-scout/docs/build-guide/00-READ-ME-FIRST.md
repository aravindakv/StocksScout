# Build Stock Scout yourself

You build the system in 16 steps. After each step something works, and you can test it alone: the tests of a step need only the files of that step and the ones before it.

| Step | You build | Tested with |
|---|---|---|
| [1](step-01-project.md) | Tools and the empty project | Python imports |
| [2](step-02-foundation.md) | Settings, data shapes, circuit breaker, app factory | Unit tests |
| [3](step-03-database.md) | Database with one closed area per service | A real Postgres |
| [4](step-04-kit.md) | The kit for strategies: fields, the gate, plug-in loading | Unit tests |
| [5](step-05-market-data.md) | Market data service, also for graphs, live prices, accounts and news | Postgres; the service alone |
| [6](step-06-strategies.md) | 13 strategies, and the engine that combines them | Unit tests |
| [7](step-07-screener.md) | Screener service, two backtests with capital gains tax, rules for suggestions | Postgres; the service alone |
| [8](step-08-agents.md) | The seven agents and their guardrails | Unit tests; a question without any service |
| [9](step-09-queue.md) | Queue, agents API, worker, and the program that asks Claude | Postgres, Redis; the real `claude` with an imitation of its API |
| [10](step-10-gateway.md) | Sign-in, roles, the web page with its graphs | Unit tests; the page alone |
| [11](step-11-orders.md) | Allocations; plans to buy, sell and set stop-losses | Postgres; the service alone |
| [12](step-12-collector.md) | Prices and holdings through Kite CLI, live prices, import of accounts and news | The real `kite` with an imitation of Kite's API |
| [13](step-13-order-desk.md) | The order desk that asks you to confirm | The same imitation. No real order |
| [14](step-14-docker.md) | Everything together in Docker | End-to-end tests |
| [15](step-15-resilience.md) | Failure drills, autoscaling, monitoring | Drills |
| [16](step-16-real-use.md) | Real prices, a real model, practice orders | You |

## How each step works

1. **Create** the files shown. The line above each listing is its path in the project.
2. **Test** the step with its command. Expected results are given.
3. **Try** it by hand and look at real output.
4. **Commit**, then go on. Do not start a step while the one before it fails.

The guides 01 to 18 in the project's `docs/` folder explain the reasons in more depth. Each step links to its guide.

## The checker

`check.py` in this folder compares your files with the guide and runs the test of a step. Call it from your project folder:

```bash
python3 ~/projects/build-guide/check.py 4
```

```text
Step 4: The kit for strategies
  files: 32 of 32 there, earlier steps included
  different from the guide: scout_sdk/fields.py, first in line 112
  test:  .venv/bin/python -m pytest -q …
  ...
Step 4 passed
```

A difference is only a hint: you may have changed something on purpose. If a test fails, look there first.

Some files are long and teach little, such as the style sheet. This creates the files of a step that are still missing, and never overwrites one of yours:

```bash
python3 ~/projects/build-guide/check.py 10 --write
```

**You got a newer version of this guide, and have begun already?** Replace the `build-guide` folder, commit your work, and bring everything up to the step that you have finished to the new state. This example is for step 10:

```bash
git add . && git commit -m "Before the update"
python3 ~/projects/build-guide/check.py 10 --update
git diff --stat                                  # what changed
```

It replaces files that differ, keeps your version of them in `old-files/`, and runs the test of that step. Your lists in `data/` and your `plugins/advice.yaml` stay as they are. The throwaway database needs the new tables too: stop what runs, then `scripts/alone.py db`, the services and `load` again. If `pyproject.toml` was replaced, repeat the `pip install` of step 1.

To see your progress over all steps:

```bash
python3 ~/projects/build-guide/check.py
```

## Prepare the folders

Unpack both packages next to each other, and build in a third folder:

```text
~/projects/
  build-guide/      this guide
  stock-scout/      the finished code, to look things up
  my-scout/         your own version, which you create in step 1
```

Do not run the finished version and your own in Docker at the same time: both use the project name `stock-scout`. Stop one with `docker compose down --volumes` first. That deletes its data, which are only invented prices until step 16.
