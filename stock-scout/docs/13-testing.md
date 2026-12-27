# 13 Testing

## The layers

| Layer | Runs against | Takes | Proves |
|---|---|---|---|
| Unit | Nothing outside Python | 1 min | Each rule, formula and guardrail |
| Contract | The real `kite` program, imitated APIs | 3 s | That we call Kite, Claude Code and the model APIs correctly, and send an order exactly as confirmed |
| Integration | A real PostgreSQL | 15 s | SQL, split detection, access rights, idempotency, users, order plans |
| End to end | The running system | 1½ min | That the parts work together, roles, adding a plug-in |
| Evaluation | The real model | 1 min | How well the planner understands questions |
| Load | The running system | as you like | Behaviour under pressure |

```bash
# unit and contract
.venv/bin/python -m pytest -q

# integration
docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q -m integration
docker compose -f docker-compose.test.yml down

# end to end, with demo data loaded
SCOUT_PASSWORD='your password' .venv/bin/python -m pytest -q -m e2e
```

Contract tests skip themselves if `kite` is not installed.

## The tests that matter most

| Test | What would happen without it |
|---|---|
| `test_no_look_ahead` | A formula peeks into the future, and every backtest lies |
| `test_only_five_read_commands_can_run` | A later change gives the collector the ability to trade |
| `test_nothing_is_sent_without_the_exact_words` | A stray click buys shares |
| `test_lost_answer_stops_the_rest_and_is_settled_by_the_tag` | A broken connection buys twice |
| `test_more_than_you_hold_cannot_be_sold` | A sale without shares ends in an auction with a penalty |
| `test_a_second_stop_loss_for_a_share_is_refused` | Two triggers sell the same shares twice |
| `test_live_prices_and_accounts_can_be_criteria_but_not_in_the_backtest` | Today's knowledge makes the past look brilliant |
| `test_live_order_reaches_kite_with_exactly_these_fields` | You confirm one thing, and Kite gets another |
| `test_ungrounded_or_promising_text_fails` | Invented numbers reach you as facts |
| `test_gate_rejects_bad_fields` | A plug-in of yours peeks into the future |
| `test_every_route_names_the_expected_permission` | A new route is open to everyone |
| `test_twenty_copies_of_one_request_make_one_job` | A shaky connection costs you the same answer twice |
| `test_a_split_is_detected_and_nothing_is_written` | A bonus issue looks like a crash |
| `test_pure_noise_is_reported_as_unproven` | The backtest praises luck |
| `test_a_stock_that_simply_rose_earns_no_praise` | A rising stock makes every strategy look good |
| `test_budget_stops_the_call_before_it_is_made` | The limit is noticed after the money is spent |
| `test_holdings_are_marked_but_quantities_never_reach_the_model_or_the_log` | Your portfolio leaves the computer |

## How models are tested

A test that calls a real model costs money and gives a different result each time. So the code around the model is tested with a scripted one, which can be told to lie, to fail or to be too expensive. The quality of the real model is measured separately, with `scripts/evaluate_agents.py`.

## Static checks

```bash
.venv/bin/ruff check scout scout_sdk plugins scripts tests
.venv/bin/ruff format --check scout scout_sdk plugins scripts tests
.venv/bin/mypy scout scout_sdk plugins scripts --ignore-missing-imports
.venv/bin/python -m pytest -q --cov=scout --cov-report=term-missing
```

## Before every commit

```bash
cat > .git/hooks/pre-commit <<'EOF'
#!/bin/sh
set -e
.venv/bin/ruff check scout scout_sdk plugins scripts tests
.venv/bin/python -m pytest -q
EOF
chmod +x .git/hooks/pre-commit
```

## When you find a bug

Write the test that fails because of it, then fix it. One example from this project: the worker logged a connection error every eight seconds although Redis was fine. The client gave up after five seconds, exactly as long as the worker waited for a job. No unit test showed it; the running system did. That is why the end-to-end layer exists.
