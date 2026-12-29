"""
test_evidence.py
Stage 4: a figure on a card is one SCOUT holds about that player.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from rag import llm_provider
from scout.agents import cricket_advisor as ca
from scout.agents import evidence, news_desk
from scout.agents.evidence import Checker, Facts, news_problem, unsupported
from scout.graph.state import RetrievedRef
from scout.schemas.queries import WITHOUT_AI, AdvisorQuery, Candidate, Constraints, TeamContext
from scout.tools.search_engine import RetrievalResult


def facts(*numbers, money=()) -> Facts:
    return Facts(numbers=set(map(float, numbers)), money=set(map(float, money)))


@pytest.mark.parametrize("claim", [
    "Strike rate 170.05", "strikes at 170.1", "SR 170", "SR170", "170+ strike rate", "over 160 against pace",
    "1,556 runs", "1556 runs in 53 matches", "nearly 175 strike rate", "HS 105*", "1x100 5x50",
    "base price 2 Cr", "base price \u20b9200 lakh", "available at Rs 2 crore", "a T20 great, 5th in the order",
    "bowls his 4 overs", "a No. 3 batter", "no figures here",
])
def test_true_figures_pass_however_they_are_written(claim):
    assert unsupported(claim, facts(170.05, 1556, 53, 105, 1, 100, 5, 50, money=[200])) == []


@pytest.mark.parametrize("claim,missing", [
    ("Strike rate 999.9", ["999.9"]), ("strikes at 170.5", ["170.5"]), ("SR 171", ["171"]),
    ("SR999", ["999"]), ("over 120", ["120"]), ("1,656 runs", ["1,656"]), ("base price 3 Cr", ["3 Cr"]),
    ("200 matches", ["200"]), ("170.05 and 88.8", ["88.8"]), ("nearly 250", ["250"]),
])
def test_false_figures_are_named(claim, missing):
    assert unsupported(claim, facts(170.05, 1556, 53, money=[200])) == missing


# ---------------------------------------------------------------------------
# Whole cards
# ---------------------------------------------------------------------------

REFS = [
    RetrievedRef(player_id=901, player_name="Asha Rao", scored_by="keyword",
                 text="Asha Rao (India), Batter, matches 60, strike rate 148.2, base price 150 lakh."),
    RetrievedRef(player_id=902, player_name="Bina Sen", scored_by="keyword",
                 text="Bina Sen (India), Batter, matches 41, strike rate 131.7, base price 50 lakh."),
]


@pytest.fixture(autouse=True)
def only_these_players(monkeypatch):
    from scout import knowledge, news

    monkeypatch.setattr(evidence, "_pool_rows", lambda ids: {})
    monkeypatch.setattr(knowledge, "player_record", lambda pid: None)
    monkeypatch.setattr(knowledge, "load", lambda: {
        "profile": {"bands": [{"p25": 133.3, "median": 141.5, "p75": 151.9}]}})
    monkeypatch.setattr(news, "load_news", lambda: [])


def card(**changes) -> Candidate:
    return Candidate(**{
        "player_id": 901, "player_name": "Asha Rao", "role": "Batter",
        "rationale": "Strikes at 148.2 across 60 matches.", "evidence": ["strike rate 148.2"], "risks": [], **changes})


def clean(changed: Candidate, team=None, question="fast scorers"):
    return Checker(REFS, question, Constraints(), team).clean(changed)


def test_a_true_card_is_untouched():
    original = card()
    assert clean(original) == (original, [])


def test_another_players_real_figure_fails():
    fixed, problems = clean(card(evidence=["strike rate 131.7", "matches 60"]))
    assert fixed.evidence == ["matches 60"] and problems == ["quoted 131.7"]


def test_a_comparison_may_quote_the_player_it_names():
    line = "Quicker than Bina Sen, who strikes at 131.7"
    assert clean(card(evidence=[line]))[0].evidence == [line]


def test_the_false_sentence_goes_and_the_true_one_stays():
    fixed, _ = clean(card(rationale="Strikes at 148.2. Averages 71.3 in finals. Has 60 matches behind him."))
    assert fixed.rationale == "Strikes at 148.2. Has 60 matches behind him."


def test_a_card_left_with_nothing_shows_the_real_figures():
    fixed, _ = clean(card(rationale="Averages 71.3 in finals.", evidence=["average 71.3"], risks=["out for 9 weeks"]))
    assert any("148.2" in line for line in fixed.evidence) and fixed.risks == []
    assert "71.3" not in fixed.rationale and "Asha Rao" in fixed.rationale


def test_an_injury_needs_a_record(monkeypatch):
    from scout import news

    claim = "Recovering from a hamstring injury"
    assert clean(card(risks=[claim]))[0].risks == []
    assert clean(card(risks=["No injury concerns"]))[0].risks == [], "nor may it be ruled out from memory"

    item = news.NewsItem(player_name="Asha Rao", player_id=901, kind="injury", season=2027,
                         summary="Hamstring injury, out for 3 weeks.", source_url="https://www.iplt20.com/x")
    monkeypatch.setattr(news, "load_news", lambda: [item])
    assert clean(card(risks=[claim, "Out for 3 weeks", "Out for 9 weeks"]))[0].risks == [claim, "Out for 3 weeks"]


def test_benchmarks_and_team_figures_may_be_quoted():
    team = TeamContext(team_id=1, name="Mumbai Indians", code="MI", purse_left_lakh=3_000, max_bid_lakh=2_400,
                       squad_size=10, overseas_count=4)
    lines = ["148.2 against a pool median of 141.5", "fits a 24 Cr ceiling", "worth up to 9 Cr", "one of 15 slots left"]
    fixed, problems = clean(card(evidence=lines, suggested_max_bid_lakh=900), team=team)
    assert fixed.evidence == lines, problems
    assert clean(card(evidence=["strikes at 141.5"]))[1], "a benchmark is not his own figure"


def advise(monkeypatch, reply: dict, **query):
    async def retrieve(*a, **k):
        return RetrievalResult(refs=list(REFS))

    def model(*a, on_answer=None, **k):
        on_answer("groq")
        return json.dumps(reply)

    monkeypatch.setattr(ca, "retrieve_for", retrieve)
    monkeypatch.setattr(llm_provider, "complete", model)
    return asyncio.run(ca.advise(AdvisorQuery(question="fast scorers", **query)))


def test_the_advisor_cleans_what_it_returns(monkeypatch):
    raw = card(evidence=["strike rate 148.2", "strike rate 999.9"]).model_dump()
    result = advise(monkeypatch, {"answer": "Asha Rao strikes at 148.2.", "candidates": [raw]})
    assert result.candidates[0].evidence == ["strike rate 148.2"]
    assert any("removed 1 unsupported" in n for n in result.notes)


def test_unchecked_cards_are_never_shown(monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("no disk")

    monkeypatch.setattr(ca, "Checker", broken)
    result = advise(monkeypatch, {"answer": "x", "candidates": [card(evidence=["strike rate 999.9"]).model_dump()]})
    assert result.engine_used == "local_analyst" and "999.9" not in result.model_dump_json()


def test_the_user_is_told_when_no_ai_answered(monkeypatch):
    async def retrieve(*a, **k):
        return RetrievalResult(refs=list(REFS))

    def down(*a, **k):
        raise llm_provider.LLMError("down")

    monkeypatch.setattr(ca, "retrieve_for", retrieve)
    monkeypatch.setattr(llm_provider, "complete", down)
    state = {"question": "fast scorers", "intent": "advise", "notices": ["SCOUT could not filter by age."]}
    notices = asyncio.run(ca.cricket_advisor_node(state))["notices"]
    assert notices == ["SCOUT could not filter by age.", WITHOUT_AI]


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------

RECORD = ("Asha Rao: traded from Mumbai Indians to Delhi Capitals ahead of IPL 2027. The move was confirmed. "
          "[source: ESPNcricinfo, reported 12 Nov 2026]")


@pytest.mark.parametrize("answer", [
    "Asha Rao was traded to Delhi Capitals before IPL 2027, ESPNcricinfo reported on 12 November 2026.",
    "She moved from MI to DC.", "SCOUT has no recorded reason for the move.",
])
def test_news_from_the_record_passes(answer):
    assert news_problem(answer, RECORD, "where did Asha Rao go?") is None


@pytest.mark.parametrize("answer,why", [
    ("She was traded to Chennai Super Kings.", "team"), ("She joined GT.", "team"),
    ("Cricbuzz reported the move to Delhi Capitals.", "source"),
    ("She moved to Delhi Capitals on 12 March 2026.", "date"), ("She moved for 18 Cr.", "quotes 18 Cr"),
])
def test_news_beyond_the_record_fails(answer, why):
    assert why in news_problem(answer, RECORD, "where did Asha Rao go?")


def test_a_failed_news_answer_is_replaced_by_the_record(monkeypatch):
    monkeypatch.setattr(news_desk, "_records", lambda *a: ([], [RECORD], ["Asha Rao"]))
    monkeypatch.setattr(news_desk, "_cards", lambda *a: [])
    monkeypatch.setattr(llm_provider, "available", lambda: True)
    monkeypatch.setattr(llm_provider, "complete", lambda *a, **k: '{"answer": "She was traded to Chennai Super Kings."}')
    result = asyncio.run(news_desk.answer_news(
        "where did Asha Rao go?", subjects=[], knowledge=None, history=[], memory_summary=None, team=None))
    assert "Chennai" not in result.answer and result.engine_used == "local_analyst"
