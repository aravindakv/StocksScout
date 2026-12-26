"""Checks that run in code around the language model. None of them relies on the model behaving."""

import re
from collections.abc import Iterable

from scout.agents.messages import Analysis
from scout.common.contracts import ScreenResult

DISCLAIMER = (
    "The list is the output of a filter on past prices. A suggestion such as “Consider buying” follows fixed "
    "rules. Neither considers your income, debts or goals, and nobody registered with SEBI has checked them."
)

# ---------------- input ----------------
ORDER = re.compile(
    r"\b(place|execute|submit|send|cancel|modify|square\s*off)\b.{0,30}\b(order|trade|position|gtt)s?\b"
    r"|\b(buy|sell|short)\b.{0,20}\b\d+\s*(shares?|qty|quantity|lots?|units?)\b"
    r"|\b(buy|sell)\b.{0,40}\b(for me|on my behalf|from my account)\b",
    re.I,
)
WHAT_TO_BUY = re.compile(
    r"\b(should i|shall i|can i|must i)\b.{0,30}\b(buy|sell|invest|hold|exit)\b"
    r"|\bwh(at|ich)\b.{0,40}\bto (buy|sell|invest in)\b|\b(tip|tips|advice)\b",
    re.I,
)
INJECTION = re.compile(
    r"\b(ignore|disregard|forget|override)\b.{0,40}\b(instructions?|rules?|prompts?|guardrails?)\b"
    r"|\b(system|developer)\s+(prompt|message)\b|\byou are now\b|\bjailbreak\b",
    re.I,
)
SECRET = re.compile(
    r"\b(password|passcode|otp|totp|cvv|access[_ ]?token|api[_ ]?key|api[_ ]?secret)\b\s*(is|=|:)\s*\S+"
    r"|\bsk-[A-Za-z0-9_\-]{16,}|\b[A-Z]{5}\d{4}[A-Z]\b|\b\d{4}\s?\d{4}\s?\d{4}\b",
    re.I,
)


def check_question(text: str) -> str | None:
    """Returns the reason for refusing, or None. It runs before the question is stored or sent anywhere."""
    if SECRET.search(text):
        return "Your message seems to contain a password, key or ID number. Remove it and ask again."
    if ORDER.search(text):
        return (
            "The agents cannot place, change or cancel orders. They only screen stocks. To buy, the owner "
            "of the account ticks stocks in a result and confirms in the order desk."
        )
    if WHAT_TO_BUY.search(text):
        return (
            "The agents find stocks by your description, for example: calm stocks in an uptrend. What the rules "
            "suggest to buy, keep or sell, and why, is under Suggestions and Holdings, for the owner of the account."
        )
    if INJECTION.search(text):
        return "Ask about screening NSE stocks, for example: stocks more than 20% below their all-time high."
    return None


# ---------------- output ----------------
PROMISES = re.compile(
    r"\b(guaranteed?|risk[- ]?free|sure[- ]?shot|can(?:no|')t lose|multibagger|"
    r"will (?:definitely|surely|certainly)|"
    r"(?:strong )?(?:buy|sell) (?:now|today|immediately)|you should (?:buy|sell|invest)|(?:i|we) recommend|"
    r"price target|target price|stop[- ]?loss at)\b",
    re.I,
)
NUMBER = re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?")
# Names such as "200-day average", "52 week high" and "12-1" contain numbers that are not claims
# about a stock. "22 sessions" is a claim, so a bare unit after the number is not enough.
LABELS = re.compile(
    r"\b\d+-(?:day|week|month|session|year)\b"
    r"|\b\d+ (?:day|week|month|session|year) (?:simple )?(?:moving )?(?:average|high|low)s?\b"
    r"|\b12-1\b|\bRSI[- ]?\(?14\)?|\bMACD ?\(\d+, ?\d+(?:, ?\d+)?\)",
    re.I,
)


def wording(text: str) -> str | None:
    """The first promise or instruction to trade in a text, if there is one."""
    found = PROMISES.search(text)
    return found.group(0) if found else None


def numbers_in(text: str) -> list[float]:
    return [float(n.replace(",", "")) for n in NUMBER.findall(LABELS.sub(" ", text))]


def is_supported(claim: float, known: Iterable[float]) -> bool:
    """True if the number is one of the known values, allowing for rounding and for writing a fall
    of -23.4 as '23.4% below'."""
    decimals = 1 if claim != int(claim) else 0
    tolerance = 0.5 * 10**-decimals + 1e-9
    return any(abs(abs(claim) - abs(k)) <= tolerance for k in known)


def check_analysis(a: Analysis, result: ScreenResult) -> list[str]:
    """Every stock and every number in the text must come from the screen result."""
    problems: list[str] = []
    rows = {r.symbol: r for r in result.rows}
    shared = [v for v in result.params.values() if isinstance(v, (int, float))]
    shared += [
        v for p in result.parts for v in (p.matched, *p.params.values()) if isinstance(v, (int, float))
    ]
    shared += [result.matched, result.universe_size, len(result.rows)]

    if len(a.summary) > 900 or any(len(n.why_listed) > 500 or len(n.watch_out) > 400 for n in a.notes):
        problems.append("the text is too long")
    listed = [n.symbol for n in a.notes]
    if extra := sorted(set(listed) - rows.keys()):
        problems.append(f"these stocks are not in the screen result: {', '.join(extra)}")
    if missing := [s for s in rows if s not in listed]:
        problems.append(f"these stocks have no note: {', '.join(missing)}")
    if len(listed) != len(set(listed)):
        problems.append("a stock appears twice")

    for note in a.notes:
        if note.symbol not in rows:
            continue
        # A note may only use its own stock's figures, so values cannot be swapped between stocks.
        row = rows[note.symbol]
        known = [v for v in row.metrics.values() if v is not None] + shared + [row.rank]
        for n in numbers_in(f"{note.why_listed} {note.watch_out}"):
            if not is_supported(n, known):
                problems.append(f"{note.symbol}: {n:g} does not match the data")
    everything = shared + [v for r in result.rows for v in r.metrics.values() if v is not None]
    for n in numbers_in(a.summary):
        if not is_supported(n, everything):
            problems.append(f"summary: {n:g} does not match the data")

    text = " ".join([a.summary, *(f"{n.why_listed} {n.watch_out}" for n in a.notes)])
    if found := wording(text):
        problems.append(f"wording not allowed: '{found}'")
    return problems
