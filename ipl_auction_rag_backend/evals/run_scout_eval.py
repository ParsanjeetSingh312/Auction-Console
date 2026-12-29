"""
run_scout_eval.py
How well SCOUT understands and answers a fixed set of auction questions.

    python -m evals.run_scout_eval                 no model, no cost, about ten seconds
    python -m evals.run_scout_eval --save NAME     also write evals/results/NAME.json
    python -m evals.run_scout_eval --live 10       ask the real model 10 of them (uses AI credits)

`scout_golden.jsonl` holds the questions and what a person means by each: where
it belongs, the filters, the players it is about, and whether it asks for
something the pool cannot check, which SCOUT must then say. The expected values
are written by hand, never copied from SCOUT's output.

What is scored without a model:

  routing    a player search or a news question
  filters    exactly the filters asked for, no more and no fewer
  players    the players the question is about, follow-ups included
  count      as many players as were asked for
  admitted   a condition the pool cannot check is reported, not dropped
  matches    the database returns the players that pass, by a second reading of
             the filters written here, apart from the SQL
  grounding  a stand-in model quotes one real figure, one invented one and one
             belonging to another player; only the real one may reach a card
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

GOLDEN = HERE / "scout_golden.jsonl"
INVENTED = 987.65

#: field -> (column, passes, whether a player with no figure passes)
RULES: dict[str, tuple[str, Any, bool]] = {
    "max_price_lakh": ("base_price", lambda v, x: v <= x, True),
    "min_price_lakh": ("base_price", lambda v, x: v >= x, False),
    "min_rating": ("rating", lambda v, x: v >= x, False),
    "min_bat_sr": ("bat_sr", lambda v, x: v >= x, False),
    "max_bat_sr": ("bat_sr", lambda v, x: v <= x, False),
    "min_bat_avg": ("bat_avg", lambda v, x: v >= x, False),
    "min_economy": ("economy", lambda v, x: v >= x, False),
    "max_economy": ("economy", lambda v, x: v <= x, False),
    "max_bowl_avg": ("bowl_avg", lambda v, x: v <= x, False),
    "min_runs": ("total_runs", lambda v, x: v >= x, False),
    "min_wickets": ("wickets", lambda v, x: v >= x, False),
    "min_matches": ("matches", lambda v, x: v >= x, False),
    "min_sr_vs_fast": ("sr_vs_fast", lambda v, x: v >= x, False),
    "min_sr_vs_spin": ("sr_vs_spin", lambda v, x: v >= x, False),
    "min_boundary_pct_spin": ("boundary_pct_spin", lambda v, x: v >= x, False),
    "min_boundary_pct_fast": ("boundary_pct_fast", lambda v, x: v >= x, False),
    "max_econ_vs_lhb": ("econ_vs_lhb", lambda v, x: v <= x, False),
    "max_econ_vs_rhb": ("econ_vs_rhb", lambda v, x: v <= x, False),
}


def load_golden() -> list[dict[str, Any]]:
    return [json.loads(line) for line in GOLDEN.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_pool() -> list[dict[str, Any]]:
    from db import get_player_db

    return [dict(r) for r in get_player_db().execute_query("SELECT * FROM players")]


def passes(row: dict[str, Any], filters: dict[str, Any]) -> bool:
    for name, wanted in filters.items():
        if name in ("role", "cap_status"):
            ok = row[name] == wanted
        elif name == "sort_by":  # an order, not a condition
            ok = True
        elif name == "overseas":
            ok = bool(row["overseas"]) is wanted
        else:
            column, test, unknown_passes = RULES[name]
            ok = unknown_passes if row[column] is None else test(row[column], wanted)
        if not ok:
            return False
    return True


# ---------------------------------------------------------------------------
# Understanding: the graph's first node, with the conversation supplied
# ---------------------------------------------------------------------------


async def understand(case: dict[str, Any], pool: list[dict[str, Any]]) -> dict[str, Any]:
    from scout import memory
    from scout.graph.workflow import supervisor_node

    ids = {p["player_name"]: p["id"] for p in pool}
    said = [{"id": ids[n], "name": n} for n in case.get("after", [])]
    remembered = memory.Memory(
        thread_id="eval",
        turns=[memory.Turn(question="earlier", answer="earlier", players=said)] if said else [],
        focus=said,
    )
    with mock.patch.object(memory, "load", lambda *a, **k: remembered):
        return await supervisor_node({"question": case["question"], "thread_id": "eval"})


def read_filters(state: dict[str, Any]) -> dict[str, Any]:
    dumped = state["constraints"].model_dump(exclude_none=True)
    return {k: v for k, v in dumped.items() if k not in ("limit", "exclude_player_ids", "player_ids")}


def score_understanding(
    case: dict[str, Any], state: dict[str, Any], pool: list[dict[str, Any]],
) -> dict[str, bool]:
    from scout.tools.search_engine import by_constraints

    names = {p["id"]: p["player_name"] for p in pool}
    constraints = state["constraints"]
    got = read_filters(state)
    marks = {"routing": state["intent"] == case["intent"]}
    if "filters" in case:
        marks["filters"] = got == case["filters"] and not constraints.player_ids
        if case["filters"]:
            wanted = {p["id"] for p in pool if passes(p, case["filters"])}
            everyone = constraints.model_copy(update={"limit": 20})
            refs, _, _ = by_constraints(everyone)
            found = {r.player_id for r in refs}
            marks["matches"] = found <= wanted and len(found) == min(20, len(wanted))
    if "players" in case:
        about = set(constraints.player_ids or []) or {s["id"] for s in state["subjects"]}
        marks["players"] = {names[i] for i in about} == set(case["players"])
    if "limit" in case:
        marks["count"] = constraints.limit == case["limit"]
    if case.get("reports_unused"):
        said = " ".join([*state["notes"], *(state.get("notices") or [])]).lower()
        marks["admitted"] = bool(re.search(r"could not|cannot|can't|no '.*' split|no split filter", said))
    return marks


# ---------------------------------------------------------------------------
# Grounding: a model that mixes true figures with false ones
# ---------------------------------------------------------------------------


def _figure(row: dict[str, Any]) -> tuple[str, float] | None:
    for column, label in (("bat_sr", "strike rate"), ("economy", "economy"), ("matches", "matches")):
        if row[column] is not None:
            return label, row[column]
    return None


async def grounding(case: dict[str, Any], state: dict[str, Any], pool: list[dict[str, Any]]) -> dict[str, int]:
    """Figures that reached a card: real ones kept, false ones let through."""
    from rag import llm_provider
    from scout.agents import cricket_advisor
    from scout.schemas.queries import AdvisorQuery
    from scout.tools import search_engine

    rows = {p["id"]: p for p in pool}
    told: dict[int, tuple[str, str, str]] = {}

    def model(system: str, messages: list[dict[str, str]], *, on_answer=None, **_: Any) -> str:
        cards = []
        for pid in dict.fromkeys(int(i) for i in re.findall(r"\] id=(\d+) ", messages[-1]["content"])):
            mine = _figure(rows[pid])
            if mine is None:
                continue
            label, value = mine
            column = {"strike rate": "bat_sr", "economy": "economy", "matches": "matches"}[label]
            held = {v for v in rows[pid].values() if isinstance(v, (int, float))}
            other = next(
                p[column] for p in pool
                if p[column] is not None and p["id"] != pid
                and all(abs(p[column] - h) > 1.5 for h in held)
            )
            told[pid] = (f"{label} {value}", f"{label} {INVENTED}", f"{label} {other}")
            cards.append({
                "player_id": pid, "player_name": rows[pid]["player_name"], "role": rows[pid]["role"],
                "rationale": f"A strong pick with a {label} of {INVENTED}.", "evidence": list(told[pid]),
                "risks": [],
            })
        if on_answer:
            on_answer("groq")
        return json.dumps({"answer": "These players match.", "candidates": cards})

    query = AdvisorQuery(question=case["question"], constraints=state["constraints"])
    with mock.patch.object(llm_provider, "complete", model), \
            mock.patch.object(search_engine, "semantic", lambda *a, **k: []):
        reply = await cricket_advisor.advise(query)
    tally = {"cards": 0, "real_kept": 0, "invented": 0, "borrowed": 0}
    for card in reply.candidates:
        if card.player_id not in told:
            continue
        real, invented, borrowed = told[card.player_id]
        text = " | ".join([card.rationale, *card.evidence, *card.risks])
        tally["cards"] += 1
        tally["real_kept"] += real in text
        tally["invented"] += str(INVENTED) in text
        tally["borrowed"] += borrowed in text
    return tally


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------


async def offline() -> dict[str, Any]:
    pool, cases = load_pool(), load_golden()
    score: dict[str, list[int]] = {}
    failures: list[dict[str, Any]] = []
    cards = {"cards": 0, "real_kept": 0, "invented": 0, "borrowed": 0}
    slowest = 0.0
    for case in cases:
        started = time.perf_counter()
        state = await understand(case, pool)
        slowest = max(slowest, time.perf_counter() - started)
        marks = score_understanding(case, state, pool)
        for name, good in marks.items():
            tally = score.setdefault(name, [0, 0])
            tally[0] += good
            tally[1] += 1
        if not all(marks.values()):
            failures.append({
                "id": case["id"], "question": case["question"],
                "missed": [n for n, good in marks.items() if not good],
                "got": {"intent": state["intent"], "filters": read_filters(state),
                        "limit": state["constraints"].limit,
                        "players": [s["name"] for s in state["subjects"]]},
            })
        if state["intent"] == "advise" and state["recommendation"] is None and read_filters(state):
            for name, count in (await grounding(case, state, pool)).items():
                cards[name] += count
    return {
        "questions": len(cases), "fully_right": len(cases) - len(failures),
        "score": {n: f"{a}/{b}" for n, (a, b) in score.items()},
        "grounding": cards, "slowest_seconds": round(slowest, 2), "failures": failures,
    }


async def live(count: int, pause: float) -> dict[str, Any]:
    """Real answers to `count` of the questions, spread across the topics."""
    from scout.graph.state import ScoutInput
    from scout.graph.workflow import run

    cases = [c for c in load_golden() if "after" not in c]
    step = max(1, len(cases) // count)
    answers = []
    for case in cases[::step][:count]:
        if answers:
            await asyncio.sleep(pause)  # free tiers allow a few thousand tokens a minute
        started = time.perf_counter()
        output = await run(ScoutInput(question=case["question"]))
        rec = output.recommendation
        answers.append({
            "question": case["question"], "seconds": round(time.perf_counter() - started, 1),
            "engine": output.engine_used, "cards": len(rec.candidates) if rec else 0,
            "answer": rec.answer if rec else None, "notices": output.notices,
            "removed": [n for n in output.notes if "unsupported line" in n],
            "answer_doubts": [n for n in output.notes if n.startswith("Figures in the answer")],
        })
        show_live(answers[-1])
    return {"live": answers}


def show_live(r: dict[str, Any]) -> None:
    print(f"- {r['question']}\n    {r['seconds']}s {r['engine']} {r['cards']} card(s)  {r['answer'] or ''}"[:420])
    for line in [*r["notices"], *r["removed"], *r["answer_doubts"]]:
        print(f"      ! {line}")
    sys.stdout.flush()


def report_live(result: dict[str, Any]) -> None:
    rows = result["live"]
    print(f"{len(rows)} answered; slowest {max(r['seconds'] for r in rows)}s; "
          f"{sum(bool(r['removed']) for r in rows)} had card lines removed; "
          f"{sum(bool(r['answer_doubts']) for r in rows)} answer(s) with a figure not in the data")


def report(result: dict[str, Any], *, detail: bool) -> None:
    print(f"{result['fully_right']} of {result['questions']} questions fully right")
    for name, value in result["score"].items():
        print(f"  {name:<10} {value}")
    g = result["grounding"]
    print(f"  grounding  {g['cards']} cards: {g['real_kept']} kept the real figure, "
          f"{g['invented']} showed an invented one, {g['borrowed']} another player's")
    print(f"  slowest understanding: {result['slowest_seconds']}s")
    if detail:
        for miss in result["failures"]:
            print(f"- {miss['id']} {miss['question']!r}: {', '.join(miss['missed'])}  got {miss['got']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Score SCOUT on the golden questions.")
    parser.add_argument("--save", metavar="NAME", help="write evals/results/NAME.json")
    parser.add_argument("--live", type=int, metavar="N", help="ask the real model N questions; uses AI credits")
    parser.add_argument("--pause", type=float, default=30.0, help="seconds between live questions")
    parser.add_argument("--quiet", action="store_true", help="totals only")
    args = parser.parse_args()
    if args.live:
        result = asyncio.run(live(args.live, args.pause))
        report_live(result)
    else:
        result = asyncio.run(offline())
        report(result, detail=not args.quiet)
    if args.save:
        target = HERE / "results" / f"{args.save}.json"
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        print(f"saved {target.relative_to(HERE.parent)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
