import numpy as np
import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from scout.common.contracts import Rule
from scout.common.rules import RuleError, check, evaluate

F = pd.DataFrame(
    {"close": [100, 50, np.nan], "sma200": [90, 60, 70], "rsi14": [30, 70, 50]}, index=list("ABC")
)
rule = TypeAdapter(Rule).validate_python


def hits(r) -> list[str]:
    return list(F.index[evaluate(rule(r), F)])


def test_operators():
    assert hits({"field": "close", "op": ">", "value": 60}) == ["A"]
    assert hits({"field": "close", "op": "<", "other": "sma200"}) == ["B"]
    assert hits({"field": "rsi14", "op": "between", "low": 40, "high": 60}) == ["C"]


def test_nesting():
    r = {"any": [{"field": "rsi14", "op": "<", "value": 40},
                 {"all": [{"field": "rsi14", "op": ">", "value": 60}, {"field": "close", "op": "<", "value": 60}]}]}  # fmt: skip
    assert hits(r) == ["A", "B"]


def test_missing_values_never_match():
    assert "C" not in hits({"field": "close", "op": ">", "value": 0})
    assert "C" not in hits({"field": "close", "op": "<=", "value": 1e9})


@pytest.mark.parametrize(
    "bad",
    [
        {"field": "close", "op": ">"},
        {"field": "close", "op": ">", "value": 1, "other": "sma200"},
        {"field": "close", "op": "between", "low": 5, "high": 1},
        {"field": "close", "op": "==", "value": 1},
        {"field": "__import__('os')", "op": ">", "value": 1},
        {"all": []},
    ],
)
def test_malformed_rules_are_rejected(bad):
    with pytest.raises(ValidationError):
        rule(bad)


def test_unknown_field_and_deep_nesting():
    with pytest.raises(RuleError, match="pe_ratio"):
        check([rule({"field": "pe_ratio", "op": "<", "value": 20})], F.columns)
    deep = {"field": "close", "op": ">", "value": 1}
    for _ in range(8):
        deep = {"all": [deep]}
    with pytest.raises(RuleError, match="nested"):
        check([rule(deep)], F.columns)


@given(st.floats(-1e6, 1e6), st.sampled_from(["<", "<=", ">", ">="]))
def test_agrees_with_python(value, op):
    got = evaluate(rule({"field": "rsi14", "op": op, "value": value}), F)
    assert list(got) == [eval(f"{x} {op} {value!r}") for x in F["rsi14"]]
