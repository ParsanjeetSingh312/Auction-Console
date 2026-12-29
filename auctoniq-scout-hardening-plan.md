# SCOUT hardening — file-by-file implementation plan

**Date:** 2026-12-28 · **Phase:** Performance Enhancing · **Status:** stage 1 built on 2026-12-28, stages 2 to 6 on 2026-12-29
**Goal:** SCOUT is safe to expose publicly, gives answers whose figures can be traced to our data, and keeps its data across deploys.
**Deadline that matters:** IILMUN trial, 23–24 January 2027. Stages 1–4 should be finished before it.

---

## 1. Verification results

Every item was re-checked on 2026-12-28 against temporary copies of the databases. The ingest and the model replies were stubbed.

| ID | Severity | Finding | Verdict | How it was checked |
|---|---|---|---|---|
| V1 | Critical | Chat can start the admin-only ingest | **Confirmed** | `/research` without a key: 401. "please refresh the data" in chat: ingest and retrain both called |
| V2 | High | `/search` has no usage limit | **Confirmed** | 6 of 6 calls passed with a limit of 3; `/chat` was correctly cut off |
| V3 | Medium | Conversations have no owner | **Confirmed** | View, compact and delete all returned 200 to a stranger holding the ID |
| V4 | Medium | Forwarded IPs are trusted from anyone | **Confirmed in uvicorn** | With `*`, a made-up first address becomes the client's address. Also set in `api/main.py`, which is what Docker runs. A host that strips the header would block it |
| V5 | Low | "New chat" leaves graph checkpoints behind | **Confirmed** | 4 checkpoints left after deletion |
| Q1 | — | Drawer sends no team, purse or block context | **Confirmed, but partly by design** | See the correction below |
| Q2 | High | Invented figures are kept as evidence | **Confirmed** | "Strike rate 999.9 in IPL 2026" survived |
| Q3 | High | Filters are misread or silently dropped | **Confirmed** | All 8 phrasings listed in task 3.1 failed |
| Q4 | Medium | "Compare him with X" loses "him" | **Confirmed** | Only Gill kept |
| Q5 | Medium | A malformed model reply crashes the turn | **Confirmed** | `AttributeError` in `_clamp` |
| Q6 | Medium | Groq ignores SCOUT's time budget | **Confirmed** | `_complete_groq` takes no timeout; SDK default is a 60 s read timeout and 2 retries |
| D1 | High | Memory, knowledge and API-added news are lost on redeploy | **Confirmed from config** | None of the three paths is set on the Railway or Render disk |
| D2 | Medium | News feed is not connected and cannot run | **Confirmed** | `collect()` stops with `AttributeError: SCOUT_NEWS_SINCE` |
| D3 | Medium | Local training is out of date | **Confirmed** | 22 news records in the file, 0 in the trained brief |
| D4 | Medium | `/research` does not retrain | **Confirmed** | No training call in the route or in `research()` |

### Correction to the audit: Q1

The audit suggested connecting SCOUT to the live auction. `App.tsx` deliberately removes SCOUT from Live Bidding: an assistant open mid-lot "turns the auction into whoever asks it fastest". **This plan keeps that rule.** The server does not enforce it, though: `/advise` still accepts a team and a room. See decision A.

### Found during this check

| ID | Severity | Finding |
|---|---|---|
| N1 | Medium | `/chat` accepts history messages of any length and any `role` text, so one call can carry a very large prompt |
| N2 | Low | Provider error text is copied into the `notes` the API returns. It can include account details |
| N3 | Medium | Retraining deletes the knowledge collection before rebuilding it, so searches find nothing until it finishes |
| N4 | Medium | If one training run is in progress, a second request is dropped, not queued. Weekly refresh can hit this |
| N5 | Low | A "credible source" is matched anywhere in the link: `evil.example/?r=espncricinfo.com` passes |
| N6 | Low | "Best fitness among fast bowlers" and "good replacement for a finisher" are routed to news instead of a player search |
| N7 | Low | The feed's model call uses a task name Groq doesn't recognise, so it always falls back to rules when Groq is the only provider |

---

## 2. Decisions for you

| | Question | Recommendation |
|---|---|---|
| **A** | Should SCOUT use team and purse context? | **Not during live bidding.** Have the server refuse room context while that room's auction is running, so the fairness rule can't be bypassed by calling the API directly |
| **B** | Should `/search` share the free 10-per-2-hours allowance? | **Yes**, the same as `/chat`. Auctioneer, Delegate and admin accounts stay unlimited |
| **C** | Can the old `scout_checkpoints.db` be deleted? | **Yes, after stage 1 is live.** It holds old questions and answers. I will ask again before deleting any file |

---

## 3. Order of work

One file at a time: write the failing test, change the file, run that file's tests, move on. Each stage is one commit.

| Stage | Outcome | Fixes |
|---|---|---|
| 1. Close the holes | Safe to expose publicly | V1–V5, N1, N2 |
| 2. Never crash, never hang | Every turn returns an answer in budget | Q5, Q6 |
| 3. Understand the question | Filters and follow-ups mean what was asked | Q3, Q4, N6 |
| 4. Trust the answer | Every figure traces to our data | Q2 |
| 5. Keep and refresh data | Survives deploys, stays current | D1–D4, N3–N5, N7 |
| 6. Measure | Proof it improved, and a base for later fine-tuning | all |

---

## Stage 1 — Close the holes (done)

**Two rules added by the owner, 2026-12-28:**

1. **A delegate cannot leave a running auction.** Links, Back, "Leave seat" and "Log out" show "The delegate is already in the auction room". A refresh, a typed address or another tab leads back to the room and the same seat. Joining or opening another room is refused.
2. **While an auction runs, SCOUT is for its auctioneer, not its delegates.** The server refuses SCOUT, search, chat and the AUCTEAM report to anyone bidding in it, on any page or device. The auctioneer now has SCOUT on the Live Bidding page.

Both follow the seat, not the account type, and end when the auction finishes or its auctioneer has been gone for 15 minutes. A page cannot stop a tab from closing; the delegate is still held when they come back.
Files: `auction/room.py`, `auction/rooms.py`, `auction/ws.py`, `api/scout_quota.py`, `api/routes_aucteam.py`, `console/auctionLock.ts`, `components/Auction/AuctionLockGuard.tsx`, `App.tsx`, `pages/LiveAuction.tsx`.

**1.1 `ipl_auction_rag_backend/scout/graph/workflow.py`** (V1, V5)
- `classify_intent` never returns `research`. An ingest needs `intent="research"` set by server code; no public request has that field.
- A request to refresh gets a normal reply stating how current the data is.
- Compile the graph without a checkpointer. The supervisor already clears per-turn state and the conversation lives in `scout/memory.py`, so checkpoints only store extra copies of chats.
- *Done when:* "please refresh the data", "refresh my memory on Kohli" and "which openers sync well" never call the ingest, and no checkpoint file is written.

**1.2 `ipl_auction_rag_backend/scout/memory.py`** (V3)
- Add an `owner` column to `scout_threads`, with a migration for existing files.
- `load`, `remember`, `compact`, `clear` and `thread_usage` take the caller's owner. A signed-in user's thread opens only for that account; anyone else gets the same reply as for an unknown ID.
- Signed-out threads stay tied to their random ID. The first signed-in use claims one.

**1.3 `ipl_auction_rag_backend/api/routes_scout.py`** (V1, V3, N2, decision A)
- Pass the owner to `/advise`, `/advise/stream` and all `/thread` routes. Checking only the `/thread` routes is not enough, because asking a question on a thread also reads its history.
- Run one `/research` at a time; a second call gets 409.
- Refuse team context while that room's auction is running.
- Limit `thread_id` in `AdviseRequest` to the same characters the thread routes allow.

**1.4 `ipl_auction_rag_backend/api/schemas.py`** (N1)
- History `role` is `user` or `assistant` only; at most 20 messages of 4,000 characters.

**1.5 `ipl_auction_rag_backend/api/routes.py`** (V2, decision B)
- Add `use_scout_allowance` to `/search`.

**1.6 `ipl_auction_rag_backend/rag/llm_provider.py`** (N2)
- Log full provider errors; return a short, safe reason to callers.

**1.7 `ipl_auction_rag_backend/config/settings.py`, `ipl_auction_rag_backend/api/main.py`, `start.sh`** (V4)
- Replace `*` with a `FORWARDED_ALLOW_IPS` setting holding the proxy's address or range.
- *Risk:* a wrong value can break https links and secure cookies, or put every visitor in one shared quota. Check the address the host's proxy really uses, then test login and quota on the deployed site.

**1.8 `console/scoutOrchestrator.ts`, `components/Scout/ScoutDrawer.tsx`, `console/useScout.ts`** (V2, V3)
- Create thread IDs with `crypto.getRandomValues` instead of `Math.random`. (`crypto.randomUUID` is unavailable on plain-http LAN addresses.)
- Show the server's own "allowance used" message when `/search` returns 429.

**1.9 Tests: new `ipl_auction_rag_backend/tests/test_scout_access.py`**
- One test per V1–V5, N1 and N2, plus "user B cannot continue user A's thread".
- Change the existing test that expects "refresh the data" to mean `research`.

## Stage 2 — Never crash, never hang (done)

**2.1 `ipl_auction_rag_backend/rag/llm_provider.py`** (Q6)
- Pass the timeout to Groq and set its retries to 0, as the Anthropic path already does.
- Give the whole provider ladder one deadline. Before, each provider got the full timeout in turn.
- A provider with another behind it may use two thirds of the time left, so a hung one cannot starve the fallback. The limit is wall-clock time: a reply that trickles in is abandoned too.
- An unexpected error from one provider moves on to the next instead of ending the request.

**2.2 `ipl_auction_rag_backend/scout/agents/cricket_advisor.py`** (Q5)
- Clean the model's reply before `_clamp`: drop candidates that aren't objects, and convert numeric text such as `"5000"` to a number so one bad bid no longer discards the whole answer.
- The same clean-up covers `notes`, `evidence` and `risks` sent as text, and lines past their length limit. "12.5 Cr" is read as 1,250 lakh; a bid that is not one clear amount is left out and reported.
- *Done when:* text, null, nested lists and wrong types all produce a usable answer.

Tests: `tests/test_scout_resilience.py`.

## Stage 3 — Understand the question (done)

Measured on 131 questions (`evals/`), the same set for both: **58 fully right before, 131 after.** On 41 phrasings the parser had not seen, about 35 were right first time; the misses were fixed and added to the set.

Beyond the list below: career runs, "top bowlers by wickets", "lowest economy" and "cheapest" are now understood. The pool has no batting position, so "finisher" and "opener" search batters and say so.

**3.1 New `ipl_auction_rag_backend/scout/agents/constraint_parser.py`** (Q3)
- Move the parser out of the 1,049-line `cricket_advisor.py`; keep the old import working.

| Phrase | Today | After |
|---|---|---|
| non-overseas batters | overseas only | Indian only |
| not capped keepers | capped | uncapped |
| bowling average of 25 | batting average ≥ 25 | bowling average ≤ 25 |
| between 2 and 5 cr | ignored | 200–500 lakh |
| strike rate below 120 | ignored | strike rate ≤ 120 |
| economy above 9 | ignored | economy ≥ 9 |
| 150+ strike rate | ignored | strike rate ≥ 150 |
| top 3 all-rounders | 5 returned | 3 returned |

- Any number or condition it can't use is reported to the user, never dropped silently. "Left-arm spinners" is reported this way until the pool has a bowling-style filter.

**3.2 `ipl_auction_rag_backend/scout/schemas/queries.py`** — add `max_bat_sr`, `min_economy`, `max_bowl_avg`.

**3.3 `ipl_auction_rag_backend/scout/tools/search_engine.py`** — map the new fields to `bat_sr`, `economy` and `bowl_avg`; values stay bound parameters.

**3.4 `ipl_auction_rag_backend/scout/graph/workflow.py`** (Q4, N6)
- When a question both names a player and points back ("him", "them"), keep both.
- Treat "fitness" and "replacement" as news only when the question is about a particular player.

**3.5 Tests: new `ipl_auction_rag_backend/tests/test_constraint_parser.py`** — every row above, plus the phrasings that already work, so they can't regress.

## Stage 4 — Trust the answer (done)

A stand-in model put one real figure, one invented one and one of another player's on each of 465 cards. Before: all three reached the user every time. After: **465 real kept, 0 invented, 1 borrowed** (a chance match in a long season history). Claims about injuries, trades and suspensions need a news record.


**4.1 New `ipl_auction_rag_backend/scout/agents/evidence.py`** (Q2)
- For each candidate, collect the figures SCOUT was given about **that player**: pool row, season lines and news.
- Every number in `evidence` must match one of them, allowing for rounding and lakh/crore. A real figure belonging to another player fails.
- Failed lines are removed. If none are left, the card shows the player's real figures.

**4.2 `ipl_auction_rag_backend/scout/agents/cricket_advisor.py`** — run the check on `evidence`, `rationale` and `risks`. For the free-text `answer`, log failures first; enforce once stage 6 shows how often correct answers are flagged.

**4.3 `ipl_auction_rag_backend/scout/agents/news_desk.py`** — an answer may only name teams, dates and sources found in its records; otherwise use the record itself.

**4.4 `components/Scout/RichStatsResponse.tsx`** — show ignored filters and "answered without AI" in one short line. The drawer hides all notes today, so users can't tell.

**4.5 Tests: new `ipl_auction_rag_backend/tests/test_evidence.py`** — invented figure, another player's figure, rounding, unit conversion.

## Stage 5 — Keep and refresh data (done)

Built as below. Three things came out of running it on the real site:
- The feed's rules gave one player the wrong club and missed most trades. They now read each player's own clause, and leave a club out when it is unclear.
- The site's article list is in no useful order, so the feed reads the most recently changed first.
- `SCOUT_NEWS_USE_MODEL` is off by default. The Groq plan allows 8,000 tokens a minute, and a run of model calls would take them from people asking questions.


**5.1 `ipl_auction_rag_backend/config/settings.py`** — add `SCOUT_NEWS_SINCE` and a `SCOUT_STATE_DIR` for files that must survive a deploy.

**5.2 `deploy/docker-entrypoint.sh`, `render.yaml`** (D1) — put memory, knowledge, news, feed state, the stats status file and the Cricsheet archive on the persistent disk.

**5.3 `ipl_auction_rag_backend/scout/news.py`** (D1, N5)
- At startup, merge the news file shipped with the code into the one on disk. Without this, the disk copy would hide every later update from GitHub.
- Remember deleted records so the merge doesn't bring them back.
- Check the link's actual host name for credibility.

**5.4 `ipl_auction_rag_backend/scout/tools/ipl_news_feed.py`** (D2, N7) — commit it, fix its settings and task name, cap each run at 40 articles, and avoid duplicates of the 22 existing records.

**5.5 `ipl_auction_rag_backend/scout/knowledge.py`** (D3, N3, N4)
- Build the new collection beside the old one, then switch, so searches never hit an empty one.
- Queue one follow-up run when training is requested during training.
- Store a fingerprint of the news used, so stale training is detected.

**5.6 `ipl_auction_rag_backend/api/routes_scout.py`, `ipl_auction_rag_backend/api/main.py`** (D2–D4) — retrain after `/research`; add an admin-only route that collects news in the background; retrain at startup when the fingerprint is out of date.

**5.7 `ipl_auction_rag_backend/scripts/refresh_knowledge.py`** — ingest, research, collect news, train once at the end, and report failure if training didn't finish.

**5.8 Tests: new `ipl_auction_rag_backend/tests/test_scout_persistence.py`** — merge, deletions, queued training, and searching during a retrain.

**Found while testing:** retraining held up the web server, and a question asked during it took 62 s. The match archive is now read in a separate low-priority process (`scout/archive_worker.py`), and search time counts against SCOUT's limit. Measured during a retrain: answers in 8 to 23 s, the server itself under 0.07 s.

## Stage 6 — Measure (done)

| 131 golden questions | Before stage 3 | After stage 5 |
|---|---|---|
| Fully right | 58 | 131 |
| Filters | 47 of 100 | 100 of 100 |
| Conditions it can't check, admitted | 1 of 18 | 18 of 18 |
| Cards showing an invented figure | 430 of 430 | 0 of 465 |

These questions were used to build the fixes, so 131 of 131 shows nothing regressed; it is not a prediction for new questions. On unseen phrasings expect nearer 85%. Add misread questions to the set as they turn up.

Seven real answers were also checked (`--live 7`): no unsupported figure on a card or in an answer.


**6.1 New `ipl_auction_rag_backend/evals/scout_golden.jsonl`** — about 100 auction questions with the expected intent, filters and players, checked against the player database.

**6.2 New `ipl_auction_rag_backend/evals/run_scout_eval.py`** — scores routing, filters, player match, unsupported figures and response time. The default run uses no model and costs nothing; `--live` uses the real one.

Write 6.1 and take a baseline **before stage 3**, so the improvement is measured and not assumed.

---

## 4. Targets

| Measure | Now | Target |
|---|---|---|
| Ingests a visitor can start | any number | 0 |
| Model routes without a limit | 1 (`/search`) | 0 |
| Filter phrases above parsed correctly | 0 of 8 | 8 of 8 |
| Unsupported figures shown as evidence | not blocked | 0 in the golden set |
| Slowest turn | not bounded | within the turn's budget, plus 2 s |
| SCOUT data lost on redeploy | memory, knowledge, API news | none |

## 5. Not in this plan

- Fine-tuning with Unsloth: revisit once stage 6 gives a baseline and there are enough reviewed examples.
- Bringing SCOUT into live bidding.
- A site-wide daily AI spending cap. Useful later, because per-visitor limits don't stop many visitors at once.

## 6. Release check

1. Full backend and security test suites pass, along with the frontend build.
2. On the deployed site: log in, use up the free allowance, confirm a faked `X-Forwarded-For` doesn't reset it.
3. Redeploy, then confirm a conversation and an added news record are still there.
4. Confirm `ADMIN_API_KEY` is set in the host's environment.
