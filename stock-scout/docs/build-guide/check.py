#!/usr/bin/env python3
"""Checks your progress in the build guide. Call it from your project folder:

  python3 PATH/check.py            progress over all steps
  python3 PATH/check.py 4          compare the files of step 4 and run its test
  python3 PATH/check.py 4 --write  first create the files of step 4 that are missing or empty
  python3 PATH/check.py 4 --update bring all files of steps 1 to 4 to the state of a newer guide

--write never overwrites a file of yours. --update does, but keeps your version in old-files/.
"""

import pathlib
import re
import subprocess
import sys

# Yours to change, so an update leaves them alone.
YOURS = {"data/universe.csv", "data/feeds.txt", "plugins/advice.yaml", "README.md"}
GUIDE = pathlib.Path(__file__).resolve().parent
LISTING = re.compile(r"^\*\*`([^`]+)`\*\*\n\n(`{3,4})\w*\n(.*?)\n\2\n", re.S | re.M)
TEST = re.compile(r"^```bash test\n(.*?)^```", re.S | re.M)


def steps() -> dict[int, tuple[str, dict[str, str], str]]:
    """Step number -> title, files with their text, test commands. Everything is read from the guide."""
    found = {}
    for file in sorted(GUIDE.glob("step-*.md")):
        text = file.read_text(encoding="utf-8")
        title = text.split("\n", 1)[0].split(": ", 1)[1]
        files = {m[1]: m[3] for m in LISTING.finditer(text)}
        found[int(file.name[5:7])] = (title, files, "".join(TEST.findall(text)))
    return found


def written(path: str) -> str:
    p = pathlib.Path(path)
    return p.read_text(encoding="utf-8").rstrip() if p.is_file() else ""


def difference(path: str, expected: str) -> int:
    """The first line that differs, or 0. Spaces at the end of lines do not count."""
    mine, guide = ([x.rstrip() for x in t.split("\n")] for t in (written(path), expected.rstrip()))
    for n, (a, b) in enumerate(zip(mine, guide, strict=False), 1):
        if a != b:
            return n
    return 0 if len(mine) == len(guide) else min(len(mine), len(guide)) + 1


def overview(all_steps: dict) -> int:
    for n, (title, files, _) in all_steps.items():
        there = sum(bool(written(f)) for f in files)
        mark = "done" if there == len(files) else "open" if there == 0 else "begun"
        print(f"{n:>3}  {mark:<6} {there:>2} of {len(files):>2} files  {title}" if files else f"{n:>3}  {'':<6} no files        {title}")
    return 0


def create(path: str, text: str) -> None:
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text + "\n", encoding="utf-8")
    if target.suffix == ".sh":
        target.chmod(0o755)


def bring_up_to_date(files: dict[str, str]) -> int:
    """Replaces every file that differs from the guide, and keeps a copy of what was there."""
    changed = 0
    for path, text in files.items():
        there = written(path)
        if there and (path in YOURS or not difference(path, text)):
            continue
        if there:
            copy = pathlib.Path("old-files") / path
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(pathlib.Path(path).read_bytes())
        create(path, text)
        print(f"  {'replaced' if there else 'created '} {path}")
        changed += 1
    print(f"  {changed} files changed. Your versions are in old-files/." if changed else "  Everything was up to date.")
    return changed


def main(args: list[str]) -> int:
    write, update = "--write" in args, "--update" in args
    numbers = [a for a in args if a not in ("--write", "--update")]
    all_steps = steps()
    if not pathlib.Path("pyproject.toml").is_file() and numbers != ["1"]:
        print("Call this from your project folder, the one with pyproject.toml. Begin with step 1.")
        return 2
    if not numbers and not write and not update:
        return overview(all_steps)
    if len(numbers) != 1 or not numbers[0].isdigit() or int(numbers[0]) not in all_steps:
        print(__doc__)
        return 2
    step = int(numbers[0])
    title, files, test = all_steps[step]
    print(f"Step {step}: {title}")
    if write:
        for path, text in files.items():
            if not written(path):
                create(path, text)
                print(f"  created {path}")
    needed = {f: t for n, (_, fs, _) in all_steps.items() if n <= step for f, t in fs.items()}
    if update:
        bring_up_to_date(needed)
    missing = [f for f in needed if not written(f)]
    print(f"  files: {len(needed) - len(missing)} of {len(needed)} there, earlier steps included")
    for path, text in needed.items():
        if path not in missing and (line := difference(path, text)):
            print(f"  different from the guide: {path}, first in line {line}")
    if missing:
        print("  missing: " + "\n           ".join(missing))
        return 1
    if not test:
        print("  This step is tested by hand. Its file says how.")
        return 0
    for command in test.strip().split("\n"):
        print(f"  test:  {command[:110]}{'…' if len(command) > 110 else ''}", flush=True)
        if subprocess.run(["bash", "-c", command], check=False).returncode:
            print(f"Step {step} FAILED. Look at the first error above, and at 'If it fails' in the guide.")
            return 1
    print(f"Step {step} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
