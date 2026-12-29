"""
test_scout_resilience.py
Stage 2: a slow provider or a badly formed reply never costs the user an answer.

Two halves. The provider ladder keeps ONE clock across every rung, and a rung
that breaks in an unexpected way still hands over to the next. The advisor
tidies whatever JSON it is given before anything reads it.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import types

import pytest

from rag import llm_provider
from rag.llm_provider import LLMError
from scout.agents import cricket_advisor as ca
from scout.graph.state import RetrievedRef
from scout.schemas.queries import AdvisorQuery, TeamContext
from scout.tools.search_engine import RetrievalResult


# ---------------------------------------------------------------------------
# The provider ladder
# ---------------------------------------------------------------------------


@pytest.fixture
def two_rungs(monkeypatch):
    monkeypatch.setattr(llm_provider, "provider_chain", lambda: ["groq", "gemini"])


def dispatch_with(monkeypatch, **rungs):
    """Stand in for `_dispatch`; records the time limit each rung was given."""
    given: dict[str, float] = {}

    def fake(provider, system, messages, task, temperature, max_tokens, timeout, json_object=False):
        given[provider] = timeout
        return rungs[provider](timeout)

    monkeypatch.setattr(llm_provider, "_dispatch", fake)
    return given


def ask(timeout: float, **kwargs) -> str:
    return llm_provider.complete("s", [{"role": "user", "content": "q"}], timeout=timeout, **kwargs)


def test_groq_gets_the_time_limit_and_does_not_retry(monkeypatch):
    seen = {}

    class FakeGroq:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            message = types.SimpleNamespace(content="hello")
            reply = types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)])
            self.chat = types.SimpleNamespace(
                completions=types.SimpleNamespace(create=lambda **k: reply))

    monkeypatch.setitem(sys.modules, "groq", types.SimpleNamespace(Groq=FakeGroq))
    monkeypatch.setattr(llm_provider, "provider_chain", lambda: ["groq"])

    assert ask(5.0) == "hello"
    assert 4.0 < seen["timeout"] <= 5.0
    assert seen["max_retries"] == 0


def test_a_hung_first_provider_leaves_time_for_the_second(monkeypatch, two_rungs):
    given = dispatch_with(monkeypatch, groq=lambda t: time.sleep(10), gemini=lambda t: "saved")
    started = time.perf_counter()
    assert ask(3.0) == "saved"
    assert time.perf_counter() - started < 3.0
    assert given["groq"] + given["gemini"] <= 3.05


def test_the_whole_ladder_stops_at_one_deadline(monkeypatch, two_rungs):
    dispatch_with(monkeypatch, groq=lambda t: time.sleep(10), gemini=lambda t: time.sleep(10))
    started = time.perf_counter()
    with pytest.raises(LLMError, match="took too long"):
        ask(2.0)
    assert time.perf_counter() - started < 2.5


def test_a_fast_failure_hands_its_unused_time_on(monkeypatch, two_rungs):
    def refuse(_):
        raise LLMError("down")

    given = dispatch_with(monkeypatch, groq=refuse, gemini=lambda t: "ok")
    assert ask(10.0) == "ok"
    assert given["gemini"] > 9.0


def test_no_time_left_asks_nobody(monkeypatch, two_rungs):
    given = dispatch_with(monkeypatch, groq=lambda t: "x", gemini=lambda t: "x")
    with pytest.raises(LLMError):
        ask(0.0)
    assert given == {}


def test_an_unexpected_error_still_reaches_the_next_provider(monkeypatch, two_rungs):
    def broken(_):
        raise KeyError("candidates-secret")

    dispatch_with(monkeypatch, groq=broken, gemini=lambda t: "ok")
    answered = []
    assert ask(5.0, on_answer=answered.append) == "ok"
    assert answered == ["gemini"]

    dispatch_with(monkeypatch, groq=broken, gemini=broken)
    with pytest.raises(LLMError) as failure:
        ask(5.0)
    assert "secret" not in str(failure.value)


def test_a_refusal_is_not_shopped_around(monkeypatch, two_rungs):
    def refuse(_):
        raise LLMError("blocked", retriable=False)

    given = dispatch_with(monkeypatch, groq=refuse, gemini=lambda t: "ok")
    with pytest.raises(LLMError, match="blocked"):
        ask(5.0)
    assert "gemini" not in given


# ---------------------------------------------------------------------------
# The advisor's reading of a reply
# ---------------------------------------------------------------------------

TEAM = TeamContext(team_id=1, name="Mumbai Indians", code="MI", purse_left_lakh=3_000,
                   max_bid_lakh=2_400, squad_size=10, overseas_count=4)


def good(player_id=1, **changes) -> dict:
    return {
        "player_id": player_id, "player_name": f"Player {player_id}", "role": "All-Rounder",
        "rationale": "Strikes quickly and bowls four overs.", "evidence": ["bat_sr 145.0"],
        "suggested_max_bid_lakh": 900, "risks": [], **changes,
    }


def answer_from(monkeypatch, reply, team=TEAM):
    async def fake_retrieve(*a, **k):
        return RetrievalResult(refs=[
            RetrievedRef(player_id=i, player_name=f"Player {i}",
                         text=f"Player {i}, All-Rounder, bat_sr 145.0", score=0.9)
            for i in range(1, 6)
        ])

    raw = reply if isinstance(reply, str) else json.dumps(reply)
    monkeypatch.setattr(ca, "retrieve_for", fake_retrieve)

    def fake(*a, on_answer=None, **k):
        on_answer("groq")
        return raw

    monkeypatch.setattr(llm_provider, "complete", fake)
    return asyncio.run(ca.advise(AdvisorQuery(question="a finisher", team=team)))


@pytest.mark.parametrize("team", [TEAM, None])
@pytest.mark.parametrize("candidates", [
    ["Player 1"], [None, good()], [[good()]], good(), "Player 1", 7, None, [3, good()], {"a": 1}, True,
])
def test_any_shape_of_candidates_gives_an_answer(monkeypatch, candidates, team):
    result = answer_from(monkeypatch, {"answer": "Go for Player 1.", "candidates": candidates}, team)
    assert result.answer == "Go for Player 1."


def test_good_candidates_survive_bad_neighbours(monkeypatch):
    result = answer_from(monkeypatch, {
        "answer": "Two good ones.", "candidates": [None, "x", good(1), [good(2)], 5]})
    assert [c.player_id for c in result.candidates] == [1, 2]
    assert result.engine_used == "groq"


@pytest.mark.parametrize("bid,expected", [
    (900, 900), ("900", 900), ("1,200", 1_200), (" 900 lakh ", 900), ("₹12 Cr", 1_200),
    ("12.5 crore", 1_250), (900.4, 900),
    ("5000", 2_400), ("50 Cr", 2_400),        # over the ceiling: reduced, not dropped
    ("lots", None), (-5, None), (True, None), ([900], None), ({}, None), (None, None),
    (float("nan"), None), (float("inf"), None), pytest.param("9" * 5000, None, id="huge"),
    ("5-10 Cr", None),                         # a range is not a bid
])
def test_bids_are_read_or_left_out(monkeypatch, bid, expected):
    result = answer_from(monkeypatch, {
        "answer": "Yes.", "candidates": [good(suggested_max_bid_lakh=bid)]})
    [card] = result.candidates
    assert card.rationale == good()["rationale"], "the model's card was thrown away over its bid"
    assert card.suggested_max_bid_lakh == expected


def test_text_where_a_list_belongs(monkeypatch):
    result = answer_from(monkeypatch, {
        "answer": "Yes.", "notes": "small sample",
        "candidates": [good(evidence="bat_sr 145.0", risks="thin sample")]})
    [card] = result.candidates
    assert card.evidence == ["bat_sr 145.0"] and card.risks == ["thin sample"]
    assert "small sample" in result.notes


@pytest.mark.parametrize("notes", [5, None, {"a": 1}, [1, None, ["x"], "kept"], True])
def test_odd_notes_do_not_break_the_answer(monkeypatch, notes):
    result = answer_from(monkeypatch, {"answer": "Yes.", "notes": notes, "candidates": [good()]})
    assert result.answer == "Yes." and result.engine_used == "groq"


def test_overlong_text_is_cut_not_refused(monkeypatch):
    result = answer_from(monkeypatch, {
        "answer": "y" * 5_000, "refresh_cycles": "many",
        "candidates": [good(rationale="z" * 900, evidence=[f"e{i}" for i in range(12)],
                            risks=[f"r{i}" for i in range(9)])]})
    assert len(result.answer) == 4_000 and result.engine_used == "groq"
    [card] = result.candidates
    assert (len(card.rationale), len(card.evidence), len(card.risks)) == (600, 8, 6)


@pytest.mark.parametrize("reply", [
    "", "null", "[]", "no idea", "{", '{"answer": null}', '{"answer": {"text": "x"}}',
    '{"answer": 5, "candidates": "x"}', pytest.param('{"a":' * 20_000 + "1" + "}" * 20_000, id="deep"),
])
def test_an_unusable_reply_falls_back_to_the_rules(monkeypatch, reply):
    result = answer_from(monkeypatch, reply)
    assert result.answer and result.candidates
    assert result.engine_used == "local_analyst"


def test_a_slow_search_comes_out_of_the_same_clock(monkeypatch):
    """A busy processor must not turn a 3 second limit into a minute."""
    from scout.schemas.queries import Constraints
    from scout.tools import search_engine

    monkeypatch.setattr(search_engine, "semantic", lambda *a, **k: time.sleep(8) or [])
    given = {}

    def model(*a, timeout, on_answer=None, **k):
        given["timeout"] = timeout
        raise LLMError("no time")

    monkeypatch.setattr(llm_provider, "complete", model)

    async def ask_it():
        started = time.perf_counter()
        result = await ca.advise(AdvisorQuery(question="bowlers", constraints=Constraints(role="Bowler")), timeout=3.0)
        return result, time.perf_counter() - started

    loop = asyncio.new_event_loop()  # closed without waiting for the abandoned search
    result, took = loop.run_until_complete(ask_it())
    assert took < 4 and given["timeout"] < 2.5
    assert len(result.candidates) == 5, "the filter's players are still shown"


@pytest.mark.parametrize("question,role", [("bowlers", "Bowler"), ("who suits a slow pitch?", None)])
def test_scout_answers_without_its_search_model(monkeypatch, question, role):
    """The model file cannot be read: the player database still answers."""
    from scout.schemas.queries import Constraints
    from scout.tools import search_engine

    def missing(*a, **k):
        raise OSError("no such model")

    def down(*a, **k):
        raise LLMError("down")

    monkeypatch.setattr(search_engine, "semantic", missing)
    monkeypatch.setattr(llm_provider, "complete", down)
    result = asyncio.run(ca.advise(AdvisorQuery(question=question, constraints=Constraints(role=role))))
    assert len(result.candidates) == 5
    assert any("similarity search is unavailable" in n for n in result.notes)
    assert not any("no such model" in n for n in result.notes)


# ---------------------------------------------------------------------------
# The search index
# ---------------------------------------------------------------------------


def test_the_index_can_be_opened_by_many_threads_at_once(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from db import chroma_manager

    monkeypatch.setattr(chroma_manager, "get_embedding_model", lambda: None)
    for attempt in range(5):  # the window is short, so open several fresh folders
        folder = str(tmp_path / str(attempt))
        with ThreadPoolExecutor(8) as pool:
            counts = list(pool.map(
                lambda _: chroma_manager.ChromaManager(folder).get_document_count(), range(8)))
        assert counts == [0] * 8
