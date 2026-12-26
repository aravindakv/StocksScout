"""Drop a file in, change it, break it, remove it: the host must cope with all of it."""

import ast
import pathlib
import textwrap

import pytest

from scout.common.plugins import PluginHost, run_gate
from scout_sdk.check import check_file

GOOD = """
import pandas as pd
from pydantic import Field
from scout_sdk import Params, strategy

class P(Params):
    limit: float = Field(default={limit}, description="RSI below this")

@strategy(id="{id}", name="Low RSI", idea="Low RSI.", risk="It can stay low.", params=P,
          rank_by="rsi14", descending=False, evidence=("close", "rsi14"))
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    {body}
"""
BODY = 'return f["rsi14"] < p.limit'
FIELD = """
import pandas as pd
from scout_sdk import field

@field("{name}", "A test field")
def compute(c: pd.DataFrame) -> pd.Series:
    return {body}
"""


def strategy_file(id="low_rsi", limit=35, body=BODY):
    return GOOD.format(id=id, limit=limit, body=textwrap.indent(body, "    ").strip())


@pytest.fixture
def host(tmp_path):
    (tmp_path / "strategies").mkdir()
    (tmp_path / "fields").mkdir()
    return PluginHost(tmp_path)


def put(host, name, text):
    (host.root / name).write_text(text)
    assert host.refresh()
    return next(s for s in host.current.status if s.file == name)


def test_life_of_a_plugin(host):
    host.refresh()
    assert host.current.strategies == {}
    first = put(host, "strategies/a.py", strategy_file())
    assert first.state == "active" and first.provides == ("low_rsi",)
    assert host.refresh() is False  # nothing changed, nothing to do

    second = put(host, "strategies/a.py", strategy_file(limit=20))
    assert second.version != first.version
    assert host.current.strategies["low_rsi"].params().limit == 20
    assert host.current.strategies["low_rsi"].version == second.version

    broken = put(host, "strategies/a.py", "def broken(")
    assert broken.state == "previous version active" and "SyntaxError" in broken.problems[0]
    assert host.current.strategies["low_rsi"].params().limit == 20  # the good one still works

    (host.root / "strategies/a.py").unlink()
    assert host.refresh() and host.current.strategies == {}


def test_a_request_keeps_the_catalogue_it_started_with(host):
    put(host, "strategies/a.py", strategy_file())
    during = host.current
    (host.root / "strategies/a.py").unlink()
    host.refresh()
    assert "low_rsi" in during.strategies and "low_rsi" not in host.current.strategies


def test_two_files_cannot_claim_the_same_id(host):
    put(host, "strategies/a.py", strategy_file())
    assert "already provided" in put(host, "strategies/b.py", strategy_file(limit=10)).problems[0]
    assert host.current.strategies["low_rsi"].params().limit == 35


def test_yaml_strategy(host):
    text = "name: Oversold\nidea: x\nrules:\n  - {field: rsi14, op: '<', value: 30}\nrank_by: rsi14\n"
    assert put(host, "strategies/oversold.yaml", text).state == "active"
    assert (
        "pe_ratio"
        in put(host, "strategies/oversold.yaml", text.replace("rsi14, op", "pe_ratio, op")).problems[0]
    )


def test_strategy_can_use_a_field_from_another_plugin(host):
    needs_it = strategy_file(body='return f["gap"] > 0').replace('"close", "rsi14"', '"close", "gap"')
    assert put(host, "strategies/a.py", needs_it).problems == ("unknown fields: gap",)
    put(host, "fields/gap.py", FIELD.format(name="gap", body='c["open"] / c["close"].shift(1) - 1'))
    assert (
        "low_rsi" in host.current.strategies and "gap" in host.current.fields
    )  # accepted without touching it
    (host.root / "fields/gap.py").unlink()
    host.refresh()
    assert host.current.strategies == {}  # and gone together with its field


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"body": 'import os\nreturn f["rsi14"] < 1'}, "may not use: os"),
        ({"body": 'return f["pe_ratio"] < 10'}, "KeyError"),
        ({"body": "return True"}, "one True or False for each"),
        ({"body": 'return f["rsi14"]'}, "True or False only"),
        ({"body": 'f["rsi14"] = 1\nreturn f["rsi14"] > 0'}, "changed the data"),
        ({"body": 'return f["rsi14"].sample(frac=1) < 50'}, "one True or False for each"),
        ({"body": 'return f["rsi14"] < f["rsi14"].iloc[0]'}, "IndexError"),  # breaks when no stock is left
        ({"id": "Bad Id"}, "lower_case"),
    ],
)
def test_gate_rejects(tmp_path, change, reason):
    p = tmp_path / "x.py"
    p.write_text(strategy_file(**change))
    verdict = check_file(p, [])
    assert not verdict["ok"] and reason in verdict["problems"][0]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ('c["close"].shift(-1)', "looks into the future"),
        ('c["close"] / c["close"].max()', "looks into the future"),
        ('c["close"].iloc[5:]', "one value for each candle"),
        ('c["close"] / 0', "infinity"),
    ],
)
def test_gate_rejects_bad_fields(tmp_path, body, reason):
    p = tmp_path / "x.py"
    p.write_text(FIELD.format(name="test_field", body=body))
    assert reason in check_file(p, [])["problems"][0]


def test_a_plugin_that_hangs_or_kills_the_check_is_blamed_alone(tmp_path):
    texts = {
        "a.py": strategy_file("aaa"),
        "b.py": strategy_file("bbb", body="while True: pass"),
        "c.py": strategy_file("ccc", body="raise SystemExit(0)"),
        "d.py": strategy_file("ddd"),
    }
    for name, text in texts.items():
        (tmp_path / name).write_text(text)
    paths = [tmp_path / n for n in texts]
    verdicts = run_gate(paths, [], per_file=1)
    assert [verdicts[p]["ok"] for p in paths] == [True, False, False, True]
    assert "in time" in verdicts[paths[1]]["problems"][0]


def test_the_modules_stay_separate():
    """Plug-ins may import the kit, the kit may not import the services. This keeps both replaceable."""

    def imported(path):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                yield from (a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                yield (node.module or "").split(".")[0]

    for path in [*pathlib.Path("plugins").rglob("*.py"), *pathlib.Path("scout_sdk").glob("*.py")]:
        assert "scout" not in set(imported(path)), path
