"""
evidence.py
Is what the model wrote about a player in our data about that player?

A model handed a table still misquotes it: it rounds from memory, moves one
player's figure to another, or supplies a season it was never shown. Asking it
not to is not a check. This module is the check. Every number in a claim must
be found in what SCOUT holds about **that player**: the pool row, the season
lines, the news records. A real figure belonging to somebody else fails.

**It reads form, not meaning.** It proves that 170.05 is one of Travis Head's
figures, not that the sentence uses it correctly, and a small whole number can
match by chance. It removes invented figures; it does not grade prose.

A claim that he is injured, traded or unavailable carries no number to check,
so it needs a news record about him instead.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from scout.graph.state import RetrievedRef
from scout.schemas.queries import Candidate, Constraints, TeamContext

logger = logging.getLogger(__name__)

_NUMBER = re.compile(r"\d+(?:,\d{2,3})*(?:\.\d+)?")
_MONEY = re.compile(
    r"(?:\u20b9|\brs\.?|\binr)?\s*(\d+(?:,\d{2,3})*(?:\.\d+)?)\s*(cr(?:ores?)?|l|lakhs?|lacs?)\b", re.IGNORECASE)
#: Numbers that name a thing and measure nothing: T20, U19, 5th, top 3, No. 4,
#: "his 4 overs", "the last 2 seasons".
_NAMES_ONLY = re.compile(
    r"\b[tu]-?\d\d\b|\b\d+(?:st|nd|rd|th)\b|\b(?:top|no\.?|number|position)[ -]\d{1,2}\b"
    r"|\b[1-4][ -]overs?\b|\b(?:last|past|previous) \d{1,2} (?:seasons?|years?|ipls?)\b",
    re.IGNORECASE,
)
#: "over 150", "nearly 700", "150+": true of a figure near it on that side.
_ABOVE = re.compile(r"(?:over|above|more than|beyond|exceed\w*|at least|>=?|upwards of)\s*$", re.IGNORECASE)
_BELOW = re.compile(r"(?:under|below|less than|nearly|almost|just short of|<=?)\s*$", re.IGNORECASE)
#: How far from a bound the real figure may be: "over 150" is fair of 163, not of 290.
_NEAR = 0.15

#: A claim about availability or a move, which only a news record can support.
_NEWS_CLAIM = re.compile(
    r"\binjur\w*|\bruled out\b|\bsurgery\b|\bhamstring\b|\bsuspen(?:ded|sion)\b|\bwithdr[ae]w\w*|"
    r"\bunavailable\b|\btraded\b|\bfitness (?:concern|issue|doubt)\w*",
    re.IGNORECASE,
)
_BENCHMARK = re.compile(r"\b(?:median|percentile|quartile|benchmark|pool)\b", re.IGNORECASE)


@dataclass
class Facts:
    """The figures that may be quoted, and whether any news backs a claim."""

    numbers: set[float] = field(default_factory=set)
    #: Amounts, in lakh: "2 Cr" and "200 lakh" are the same figure.
    money: set[float] = field(default_factory=set)
    has_news: bool = False

    def read(self, text: str | None) -> None:
        """Take in every figure a source text states."""
        text = text or ""
        for value, unit in _MONEY.findall(text):
            self.money.add(_lakh(value, unit))
        self.numbers.update(_value(n) for n in _NUMBER.findall(text))

    def __or__(self, other: Facts) -> Facts:
        return Facts(self.numbers | other.numbers, self.money | other.money, self.has_news or other.has_news)


def _value(text: str) -> float:
    return float(text.replace(",", ""))


def _lakh(value: str, unit: str) -> float:
    return _value(value) * (100 if unit.lower().startswith("c") else 1)


def _matches(shown: str, facts: Iterable[float]) -> bool:
    """`shown` is one of the facts at the precision it was written with."""
    value = _value(shown)
    places = len(shown.partition(".")[2])
    slack = 0.5 * 10 ** -places + 1e-9
    return any(abs(fact - value) <= slack for fact in facts)


def unsupported(claim: str, facts: Facts) -> list[str]:
    """The figures in `claim` that no fact supports, as written."""
    missing: list[str] = []
    text = _NAMES_ONLY.sub(lambda m: " " * len(m.group(0)), claim or "")

    def bounded(shown: str, start: int, end: int, known: Iterable[float], scale: float = 1.0) -> bool:
        value = _value(shown) * scale
        before, after = text[:start], text[end:]
        if _ABOVE.search(before) or re.match(r"\s*(?:\+|plus\b|or more\b)", after):
            return any(value <= fact <= value * (1 + _NEAR) for fact in known)
        if _BELOW.search(before):
            return any(value * (1 - _NEAR) <= fact <= value for fact in known)
        return False

    taken: list[tuple[int, int]] = []
    for hit in _MONEY.finditer(text):
        taken.append(hit.span())
        amount = _lakh(hit.group(1), hit.group(2))
        # Written to the paisa of the unit used: 1.15 Cr is 115 lakh, give or take half of 0.01 Cr.
        slack = (0.5 if hit.group(2).lower().startswith("c") else 0.05) + 1e-9
        scale = 100.0 if hit.group(2).lower().startswith("c") else 1.0
        if not any(abs(m - amount) <= slack for m in facts.money) \
                and not bounded(hit.group(1), hit.start(1), hit.end(), facts.money, scale):
            missing.append(hit.group(0).strip())
    for hit in _NUMBER.finditer(text):
        if any(a <= hit.start() < b for a, b in taken):
            continue
        before = text[hit.start() - 1] if hit.start() else " "
        if before.isalpha() and before not in "xX" and not re.search(r"\bsr$", text[:hit.start()], re.IGNORECASE):
            continue  # part of a word, not a figure
        if not _matches(hit.group(0), facts.numbers) \
                and not bounded(hit.group(0), hit.start(), hit.end(), facts.numbers):
            missing.append(hit.group(0))
    return missing


# ---------------------------------------------------------------------------
# What is known
# ---------------------------------------------------------------------------


def _pool_rows(ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    from db import get_player_db

    marks = ",".join("?" * len(ids))
    rows = get_player_db().execute_query(f"SELECT * FROM players WHERE id IN ({marks})", tuple(ids))
    return {int(r["id"]): dict(r) for r in rows}


def facts_about(refs: list[RetrievedRef]) -> dict[int, Facts]:
    """
    Everything SCOUT holds about each player it retrieved, by id.

    A source that cannot be read is left out: the retrieved text, which is what
    the model was shown, is always there.
    """
    from scout import knowledge, news

    ids = list(dict.fromkeys(r.player_id for r in refs if r.player_id is not None))
    try:
        rows = _pool_rows(ids)
    except Exception as exc:  # noqa: BLE001 - checked against the retrieved text alone
        logger.warning("evidence check could not read the pool: %s", exc)
        rows = {}
    items = news.load_news()

    known: dict[int, Facts] = {}
    for ref in refs:
        if ref.player_id is None:
            continue
        facts = known.setdefault(ref.player_id, Facts())
        facts.read(ref.text)
        row = rows.get(ref.player_id)
        if row and row["player_name"] != ref.player_name:
            row = None  # the pool was replaced since this was retrieved
        for column, value in (row or {}).items():
            if column in ("id", "updated_at") or isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            facts.money.add(float(value)) if column == "base_price" else facts.numbers.add(float(value))
        record = knowledge.player_record(ref.player_id) or {}
        if record.get("name") != ref.player_name:
            record = {}
        for line in [*(record.get("seasons") or []), *(record.get("franchises") or []), *(record.get("events") or [])]:
            facts.read(line)
        facts.numbers.add(float(len(record.get("seasons") or [])))
        for item in news.items_for([ref.player_name], [], items):
            facts.read(item.headline())
            facts.has_news = True
    return known


def facts_for_everyone(question: str, constraints: Constraints, team: TeamContext | None) -> Facts:
    """Figures that may be quoted about any player: the question's own and the team's."""
    shared = Facts()
    shared.read(question)
    for name, value in constraints.model_dump(exclude_none=True).items():
        if name in ("max_price_lakh", "min_price_lakh"):
            shared.money.add(float(value))
        elif name.startswith(("min_", "max_")):
            shared.numbers.add(float(value))
    if team is not None:
        shared.money.update((float(team.purse_left_lakh), float(team.max_bid_lakh)))
        shared.numbers.update(map(float, (
            team.squad_size, team.max_squad, team.min_squad, team.squad_slots_left,
            team.overseas_count, team.max_overseas, team.overseas_slots_left)))
    return shared


def _benchmarks() -> set[float]:
    """The pool's own bands, which the training brief tells the model to judge by."""
    from scout import knowledge

    bands = (knowledge.load().get("profile") or {}).get("bands") or []
    return {float(b[k]) for b in bands for k in ("p25", "median", "p75") if b.get(k) is not None}


# ---------------------------------------------------------------------------
# Enforcing it
# ---------------------------------------------------------------------------


class Checker:
    """Checks one reply. Built once: the facts are read from disk and the pool."""

    def __init__(
        self, refs: list[RetrievedRef], question: str, constraints: Constraints, team: TeamContext | None,
        knowledge: str | None = None,
    ) -> None:
        self.refs = {r.player_id: r for r in reversed(refs) if r.player_id is not None}
        self.known = facts_about(refs)
        self.shared = facts_for_everyone(question, constraints, team)
        self.benchmarks = _benchmarks()
        self.knowledge = knowledge

    def _named_in(self, line: str) -> list[int]:
        """Other players the line names, whose figures it may therefore quote."""
        return [
            pid for pid, ref in self.refs.items()
            if re.search(rf"\b{re.escape(ref.player_name.split()[-1])}\b", line)
        ]

    def problem(self, line: str, player_id: int, extra: Facts | None = None) -> str | None:
        """Why this line about this player cannot be shown, or None."""
        own = self.known.get(player_id, Facts())
        facts = own | self.shared
        if extra is not None:
            facts = facts | extra
        for other in self._named_in(line):
            facts = facts | self.known[other]
        if _BENCHMARK.search(line):
            facts = facts | Facts(numbers=set(self.benchmarks))
        missing = unsupported(line, facts)
        if missing:
            return "quoted " + ", ".join(missing[:3])
        if _NEWS_CLAIM.search(line) and not own.has_news:
            return "claimed news with no record"
        return None

    def real_figures(self, player_id: int) -> list[str]:
        """The player's own figures, for a card left with none."""
        text = self.refs[player_id].text
        return [part.strip(" .") for part in text.split(",") if re.search(r"\d", part)][:4] or ["from the player pool"]

    def clean(self, card: Candidate) -> tuple[Candidate, list[str]]:
        """The card without its unsupported lines, and what was wrong with them."""
        bid = Facts()
        if card.suggested_max_bid_lakh is not None:
            bid.money.add(float(card.suggested_max_bid_lakh))
        problems: list[str] = []

        def keep(lines: list[str]) -> list[str]:
            good = []
            for line in lines:
                why = self.problem(line, card.player_id, bid)
                problems.append(why) if why else good.append(line)
            return good

        evidence = keep(card.evidence)
        risks = keep(card.risks)
        rationale = " ".join(keep(_sentences(card.rationale)))
        if not problems:
            return card, []
        if len(rationale) < 10:
            rationale = f"{card.player_name} is a match for your question. The figures below are from SCOUT's data."
        return card.model_copy(update={
            "evidence": evidence or self.real_figures(card.player_id),
            "rationale": rationale, "risks": risks,
        }), problems

    def doubts(self, answer: str) -> list[str]:
        """Figures in the free-text answer that nothing SCOUT was given supports."""
        facts = self.shared | Facts(numbers=set(self.benchmarks))
        for known in self.known.values():
            facts = facts | known
        facts.read(self.knowledge)
        facts.numbers.update(float(n) for n in range(len(self.refs) + 1))  # "these five players"
        return unsupported(answer, facts)


def _sentences(text: str) -> list[str]:
    # A full stop inside "8.75" or "No. 4" does not end a sentence.
    return [s for s in re.split(r"(?<=[.!?;])(?<!No\.)(?<!Rs\.)\s+(?=\S)", text) if s.strip()]


# ---------------------------------------------------------------------------
# News answers
# ---------------------------------------------------------------------------

_TEAMS: dict[str, str] = {
    "chennai super kings": "csk", "csk": "csk", "mumbai indians": "mi", "royal challengers bengaluru": "rcb",
    "royal challengers bangalore": "rcb", "rcb": "rcb", "kolkata knight riders": "kkr", "kkr": "kkr",
    "sunrisers hyderabad": "srh", "srh": "srh", "rajasthan royals": "rr", "delhi capitals": "dc",
    "delhi daredevils": "dc", "punjab kings": "pbks", "kings xi punjab": "pbks", "pbks": "pbks",
    "lucknow super giants": "lsg", "lsg": "lsg", "gujarat titans": "gt",
}
#: Two-letter codes are read only in capitals: "mi", "dc" and "gt" are also words.
_SHORT_TEAMS = {"MI": "mi", "RR": "rr", "DC": "dc", "GT": "gt"}
_SOURCES = re.compile(
    r"\b(espncricinfo|cricinfo|cricbuzz|iplt20|bcci|ndtv|times of india|hindustan times|indian express|"
    r"sky sports|bbc|reuters|pti|twitter|instagram|star sports|sportstar|the hindu|wisden)\b", re.IGNORECASE)
_MONTH = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)(?:uary|ruary|ch|il|e|y|ust|t(?:ember)?|ober|ember)?"
    r"(?=\s+\d|\b\.?\s*,?\s*20\d\d)", re.IGNORECASE)


def _teams_in(text: str) -> set[str]:
    lowered = text.lower()
    found = {code for name, code in _TEAMS.items() if re.search(rf"\b{re.escape(name)}\b", lowered)}
    return found | {code for short, code in _SHORT_TEAMS.items() if re.search(rf"\b{short}\b", text)}


def news_problem(answer: str, records: str, question: str) -> str | None:
    """
    Why a news answer goes beyond its records, or None.

    It may name only the teams, dates, figures and publishers that the records
    or the question do.
    """
    given = f"{records}\n{question}"
    teams = _teams_in(answer) - _teams_in(given)
    if teams:
        return "names a team that is not in the records: " + ", ".join(sorted(teams)).upper()
    publishers = {s.lower() for s in _SOURCES.findall(answer)} - {s.lower() for s in _SOURCES.findall(given)}
    if publishers - ({"cricinfo"} if "cricinfo" in given.lower() else set()):
        return "names a source that is not in the records"
    if {m.lower() for m in _MONTH.findall(answer)} - {m.lower() for m in _MONTH.findall(given)}:
        return "gives a date that is not in the records"
    facts = Facts()
    facts.read(given)
    missing = unsupported(answer, facts)
    return "quotes " + ", ".join(missing[:3]) if missing else None


__all__ = ["Checker", "Facts", "facts_about", "news_problem", "unsupported"]
