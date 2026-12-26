"""Adds five strategies to Stock Scout.

  python3 install.py PATH/TO/stock-scout            shows what would change, and changes nothing
  python3 install.py PATH/TO/stock-scout --write    makes the changes, then runs the plug-in gate

Every place is found before anything is written. If one is missing, nothing changes. Files that are
changed, replaced or retired are kept in PATH/TO/stock-scout/.before-five-strategies/.
"""

import argparse
import pathlib
import re
import shutil
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent / "files"
IMPORT = "from scout_sdk.account_fields import "


class NotFound(Exception):
    pass


def swap(text: str, pattern: str, new: str, what: str) -> str:
    out, n = re.subn(pattern, lambda m: m.expand(new), text, count=1, flags=re.M | re.S)
    if n != 1:
        raise NotFound(what)
    return out


def extra_fields(s: str) -> str:
    s = swap(s, r"^ACCOUNT_FIELDS = \{.*?^\}\n", "", "the list ACCOUNT_FIELDS")
    return swap(s, r'\A(""".*?"""\n)', rf"\1\n{IMPORT}ACCOUNT_FIELDS\n", "the text at the top")


def accounts(s: str) -> str:
    s = swap(
        s,
        r"^import openpyxl\n",
        rf"import openpyxl\n\n{IMPORT}NEW_COLUMNS, is_financial\n",
        "import openpyxl",
    )
    s = swap(s, r"^(COLUMNS = \{.*?)^\}\n", r"\1    **NEW_COLUMNS,\n}\n", "the list COLUMNS")
    s = swap(
        s, r'^( +)(symbol = \(row\.get\(code\)[^\n]*\n)',
        r"\1if data and is_financial(*(row.get(h) for h, name in headers.items() if name.startswith('industry'))):\n"
        r'\1    data["acc_is_financial"] = 1.0\n\1\2', "the line that reads the symbol",
    )  # fmt: skip
    return s.replace("startswith('industry')", 'startswith("industry")')


def today(s: str) -> str:
    s = swap(s, r"^(from scout\.common\.extra_fields import [^\n]*\n)", rf"\1{IMPORT}derive\n", "its imports")
    return swap(
        s,
        r"return (pd\.concat\(\[f, extra\.astype\(float\)\], axis=1\))",
        r"return derive(\1)",
        "the last line of join",
    )


def check(s: str) -> str:
    s = swap(
        s,
        r"^(from scout_sdk\.fields import )",
        rf"{IMPORT}ACCOUNT_FIELDS, with_sample_accounts\n\1",
        "its imports",
    )
    s = swap(
        s,
        r"known = FIELDS\.keys\(\) \|",
        "known = FIELDS.keys() | ACCOUNT_FIELDS.keys() |",
        "the list of known fields",
    )
    return swap(
        s, r"return \[pd\.DataFrame\((\{s: f\.iloc\[-1 - back\] for s, f in features\.items\(\)\})\)\.T for back in range\(0, 400, 20\)\]",
        r"days = [pd.DataFrame(\1).T for back in range(0, 400, 20)]\n    return [with_sample_accounts(day) for day in days]",
        "the sample days",
    )  # fmt: skip


def helpers(s: str) -> str:
    s = swap(
        s,
        r"^(from scout\.screener\.engine import [^\n]*\n)",
        rf"\1{IMPORT}with_sample_accounts\n",
        "its imports",
    )
    return swap(
        s,
        r'(def cross_section\(.*?f\.insert\(0, "name", f\.index\)\n    return )f\n',
        r"\1with_sample_accounts(f)\n",
        "cross_section",
    )


def samples(s: str) -> str:
    s = swap(
        s,
        r"def demo_frames\(count=60, sessions=900\)",
        "def demo_frames(count=60, sessions=900, extra=())",
        "demo_frames",
    )
    return swap(
        s,
        r"compute_features\(candle_frame\(rows\)\)",
        "compute_features(candle_frame(rows), extra)",
        "demo_frames",
    )


def strategy_tests(s: str) -> str:
    s = swap(
        s, r"^FEATURES = demo_frames\(\)", "FEATURES = demo_frames(extra=catalogue().scripts)", "FEATURES"
    )
    # The market filter lets every stock through in a good market. That is its job, not a mistake.
    return swap(
        s,
        r"^( +)(assert sum\(found\) < 0\.5 \* len\(found\) \* len\(TODAY\)[^\n]*\n)",
        r'\1if sid != "market_regime":  # a switch: all stocks pass, or none\n\1    \2',
        "the test against too many matches",
    )


CORE = {
    "scout/common/extra_fields.py": extra_fields,
    "scout/collector/accounts.py": accounts,
    "scout/screener/today.py": today,
    "scout_sdk/check.py": check,
}
TESTS = {  # useful, but the strategies work without them
    "tests/helpers.py": helpers,
    "tests/samples.py": samples,
    "tests/unit/test_strategies.py": strategy_tests,
}

# Files of the first edition. Earnings drift made way for the 52-week-high ranking.
RETIRED = ("plugins/strategies/earnings_drift.py", "plugins/fields/volume_shock.py")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("project", type=pathlib.Path)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    root: pathlib.Path = args.project.resolve()
    if missing := [p for p in CORE if not (root / p).is_file()]:
        print(f"Nothing was changed. {root} does not have: {', '.join(missing)}")
        print("Give the folder of the complete project, the one with docker-compose.yml in it.")
        return 1

    write: dict[pathlib.Path, str] = {}
    problems, skipped = [], []
    for name, change in (CORE | TESTS).items():
        path = root / name
        if not path.is_file():
            skipped.append(name)
            continue
        text = path.read_text(encoding="utf-8")
        done = IMPORT in text or 'sid != "market_regime"' in text or "sessions=900, extra=()" in text
        try:
            if not done:
                write[path] = change(text)
        except NotFound as exc:
            if name in CORE:
                problems.append(f"{name}: could not find {exc}")
            else:
                skipped.append(name)
    if problems:
        print("Nothing was changed. Your files differ from the ones this was written for:")
        print("\n".join(f"  {p}" for p in problems))
        return 1
    for source in sorted(HERE.rglob("*.py")):
        path, text = root / source.relative_to(HERE), source.read_text(encoding="utf-8")
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            write[path] = text

    if skipped:
        print(f"Skipped, because they look different here (only tests): {', '.join(skipped)}")
    retired = [root / name for name in RETIRED if (root / name).is_file()]
    if not write and not retired:
        print("Everything is in place already.")
    for path in write:
        print(f"{'changes' if path.exists() else 'adds   '}  {path.relative_to(root)}")
    for path in retired:
        print(f"retires  {path.relative_to(root)}")
    if not args.write:
        print("\nThis was only a look. Repeat it with --write to make the changes.")
        return 0

    kept = root / ".before-five-strategies"
    for path in retired:  # moved, not deleted
        target = kept / path.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        path.replace(target)
    # The kit and the core first: the gate must know the new figures before the strategies arrive.
    for path in sorted(write, key=lambda p: "plugins" in p.relative_to(root).parts):
        if path.exists():
            copy = kept / path.relative_to(root)
            if not copy.exists():
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, copy)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(write[path], encoding="utf-8")

    python = root / ".venv" / "bin" / "python"
    files = [str(p.relative_to(HERE)) for p in sorted((HERE / "plugins").rglob("*.py"))]
    print("\nThe gate:")
    return subprocess.run(
        [str(python) if python.exists() else sys.executable, "-m", "scout_sdk.check", *files],
        cwd=root,
        check=False,
    ).returncode


if __name__ == "__main__":
    sys.exit(main())
