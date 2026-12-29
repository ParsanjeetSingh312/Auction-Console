"""
test_constraint_parser.py
Stage 3: a question means what the person asked.

The golden questions (evals/scout_golden.jsonl) are the main check, and every
one of them must pass. The rest are cases the file cannot express.
"""
from __future__ import annotations

import asyncio

import pytest

from evals.run_scout_eval import load_golden, load_pool, score_understanding, understand
from scout import memory
from scout.agents import constraint_parser as cp
from scout.agents.constraint_parser import parse_constraints, parse_question
from scout.graph.workflow import classify_intent
from scout.schemas.queries import Constraints
from scout.tools.search_engine import constraints_to_sql


@pytest.fixture(scope="module")
def pool():
    return load_pool()


@pytest.mark.parametrize("case", load_golden(), ids=lambda c: c["id"])
def test_golden_question(case, pool):
    state = asyncio.run(understand(case, pool))
    marks = score_understanding(case, state, pool)
    assert all(marks.values()), f"{case['question']!r}: {marks}, got {state['constraints']}"


@pytest.fixture
def nobody_named(monkeypatch):
    monkeypatch.setattr(cp, "_pool_names", lambda: [])


@pytest.mark.parametrize("phrase,field,value", [
    ("under 15 cr", "max_price_lakh", 1500), ("no more than 15 cr", "max_price_lakh", 1500),
    ("15 cr or less", "max_price_lakh", 1500), ("<=15cr", "max_price_lakh", 1500),
    ("15 cr or more", "min_price_lakh", 1500), ("not below 15 cr", "min_price_lakh", 1500),
    ("above \u20b91.5 crore", "min_price_lakh", 150), ("at least 80 lakhs", "min_price_lakh", 80),
])
def test_every_way_of_saying_a_limit(nobody_named, phrase, field, value):
    parsed = parse_question(f"bowlers {phrase}")
    assert getattr(parsed.constraints, field) == value and parsed.unused == []


@pytest.mark.parametrize("question,mentions", [
    ("left-arm pacers", "bowling style"), ("batters aged under 25 years", "age"),
    ("batters under 200", '"200"'), ("batters priced under 200", "crore or lakh"),
    ("bowlers with fewer than 10 matches", "matches under 10"), ("50 bowlers", "20 players at a time"),
    ("powerplay bowlers with economy under 8", "powerplay"), ("captaincy options among batters", "captaincy"),
])
def test_what_cannot_be_used_is_said(nobody_named, question, mentions):
    parsed = parse_question(question)
    assert any(mentions in u for u in parsed.unused), parsed.unused
    assert all(n.startswith("SCOUT could not filter by") for n in parsed.notices)


def test_contradicting_prices_are_reported_and_the_rest_is_kept(nobody_named):
    parsed = parse_question("overseas bowlers above 5 cr and under 2 cr")
    assert parsed.constraints.role == "Bowler" and parsed.constraints.overseas is True
    assert parsed.constraints.max_price_lakh is None and parsed.unused


@pytest.mark.parametrize("question", [
    "", "?", "9" * 400, "under " * 80, "<= >= <=", "cr cr cr", "not not not overseas", "\u20b9", "1,2,3,4 5-6-7 to to",
    "between and cr", "top 0 batters", "SR of . above", "batters '; DROP TABLE players; --", "5 5 5 5 lakh to 2",
])
def test_nonsense_never_raises(nobody_named, question):
    assert isinstance(parse_question(question).constraints, Constraints)


def test_parsing_a_hostile_question_is_quick(nobody_named):
    import time

    started = time.perf_counter()
    for text in ("1 " * 250, "not " * 120, "a" * 500, "9," * 250, "between 1 and " * 35, " " * 500):
        parse_question(text[:500])
    assert time.perf_counter() - started < 1.0


def test_new_filters_are_bound_and_the_order_is_a_known_column():
    sql, params = constraints_to_sql(Constraints(
        max_bat_sr=120, min_economy=9, max_bowl_avg=25, min_runs=500, sort_by="economy"))
    for clause in ('"bat_sr" <= ?', '"economy" >= ?', '"bowl_avg" <= ?', '"total_runs" >= ?'):
        assert clause in sql
    assert {120, 9, 25, 500} <= set(params)
    assert "ORDER BY economy IS NULL, economy ASC" in sql
    with pytest.raises(ValueError):
        Constraints(sort_by="id; DROP TABLE players")


def test_the_old_entry_point_still_works(nobody_named):
    from scout.agents import cricket_advisor

    assert cricket_advisor.parse_constraints is parse_constraints
    constraints, found = parse_constraints("left-arm spinners under 1 cr")
    assert constraints.max_price_lakh == 100 and "could not use: bowling style" in found


@pytest.mark.parametrize("question,named,expected", [
    ("compare him with Shubman Gill", ["Shubman Gill"], True),
    ("is Gill better than him?", ["Shubman Gill"], True),
    ("tell me about Gill and his average", ["Shubman Gill"], False),
    ("tell me about Gill", ["Shubman Gill"], False),
    ("compare them", [], False),
])
def test_a_pronoun_belongs_to_the_right_player(question, named, expected):
    assert memory.points_past(question, named) is expected


@pytest.mark.parametrize("question,about,intent", [
    ("is he a good fit for my squad?", True, "advise"), ("is he fit to play?", True, "news"),
    ("replacement options for our keeper", False, "advise"), ("suggest a replacement for Kohli", True, "advise"),
    ("who is Kohli's replacement?", True, "news"), ("who got injured?", False, "news"),
])
def test_news_is_about_someone(question, about, intent):
    assert classify_intent(question, about_a_player=about) == intent


def test_the_model_is_told_what_was_not_checked(monkeypatch):
    """The words reach the prompt, so a card cannot claim "left-arm"."""
    import json

    from rag import llm_provider
    from scout.agents import cricket_advisor as ca
    from scout.graph.state import RetrievedRef
    from scout.schemas.queries import AdvisorQuery
    from scout.tools.search_engine import RetrievalResult

    seen = {}

    def model(system, messages, **_):
        seen["prompt"] = messages[-1]["content"]
        return json.dumps({"answer": "ok", "candidates": []})

    async def one(*a, **k):
        return RetrievalResult(refs=[RetrievedRef(player_id=1, player_name="P", text="P, Bowler, economy 7.1")])

    monkeypatch.setattr(llm_provider, "complete", model)
    monkeypatch.setattr(ca, "retrieve_for", one)
    parsed = parse_question("left-arm bowlers under 1 cr")
    asyncio.run(ca.advise(AdvisorQuery(
        question="left-arm bowlers under 1 cr", constraints=parsed.constraints, unchecked=parsed.notices)))
    assert "NOT CHECKED: SCOUT could not filter by bowling style." in seen["prompt"]
