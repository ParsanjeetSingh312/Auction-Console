# AUCTONIQ — Security Audit

**Date:** 2026-12-08
**Scope:** `ipl_auction_rag_backend` (FastAPI, SQLite, ChromaDB, WebSockets) + React/Vite frontend
**Method:** ran the repo's own 4-phase security suite + manual code/architecture review + dependency audit + secret scan
**Rule honoured:** no code or architecture was changed. Every fix below is a *proposal* awaiting your approval.

---

## 1. Automated suite result

Ran the backend's built-in suite (`python -m pytest security`):

```
88 passed, 1 skipped (live), 1 failed   (106 s)
```

The suite covers: Phase 1 concurrency (asyncio lock / version-guard races), Phase 2 access control
(seat RBAC, franchise isolation, CORS, unauth surface), Phase 3 LLM red-team (adversarial input to SCOUT),
Phase 4 DAST/fuzzing + static analysis.

The single failure is a **static-analysis tripwire**, not an exploit — see S4.

`npm audit` (frontend) and a secret scan were run on top of the suite.

---

## 2. Findings, ranked

| # | Severity | Area | Finding | Fix affects production? |
|---|----------|------|---------|-------------------------|
| S1 | **High** | Frontend deps | `react-router` 6.x has 4 advisories (open redirect, ReDoS, SSR constructor-injection) | **Yes — breaking v6→v7 upgrade. Needs your call.** |
| S2 | **Critical (build-only)** | Frontend deps | `cross-spawn` 7.0.0–7.1.0 command/argument injection (Windows) | No — build-time tooling; fix via npm override |
| S3 | **Medium (deploy config)** | Backend auth | `/ingest` and `/scout/research` fall **open** if `ADMIN_API_KEY` is unset *and* no admin is signed in | No code change — set env var in prod |
| S4 | **Low (hygiene)** | Backend | New `accounts/notifications.py` has dynamic SQL not on the reviewed-modules allowlist (suite failure) | No — SQL is safe; add module to allowlist |
| S5 | **Low** | Backend | Scout free-tier quota keyed on `request.client.host`; spoofable X-Forwarded-For could rotate the key | No — abuse-of-free-tier only |
| S6 | **Informational** | Backend | FastAPI `/docs` + `/openapi.json` are exposed (defaults) | No — optional to disable in prod |

---

### S1 — react-router advisories (High)
`react-router-dom ^6.30.6`. Advisories: open redirect via backslash in `<Link>`/`useNavigate`,
polynomial ReDoS in `matchPath`/`matchRoutes`, arbitrary constructor injection in SSR hydration.
AUCTONIQ is client-only (no SSR), so the constructor-injection vector does not apply; the open-redirect
and ReDoS do.

**Fix:** `react-router-dom@7.18.7` — a **major, breaking** upgrade (v6→v7 API changes to routers/loaders).
**Why it needs your approval:** this is exactly the "architecture that affects production" you asked me to
leave alone. A v7 bump can change route config, data APIs and the 3D/animation route transitions.
**Lower-risk alternative:** stay on v6 and apply input hardening (reject `\` / control chars in any
user-influenced navigation target) — mitigates the open redirect without the breaking upgrade.

### S2 — cross-spawn command injection (Critical rating, build-only)
Transitive dependency. The CVE requires spawning batch files with attacker-controlled args — in a built,
static Vite SPA this code path is **not shipped to users**; it runs only in local/CI build tooling.
**Fix (safe, non-breaking):** add an npm `overrides` entry pinning `cross-spawn` to a patched `^7.0.6`.
No runtime behaviour changes.

### S3 — Admin endpoints open-when-unset (Medium, deployment)
`api/auth.py` by design leaves the admin gate **open with a warning** when `ADMIN_API_KEY` is empty, so
local dev can call `/ingest` freely. In production, if the key is unset *and* no admin account is logged in,
anyone who can reach the API can:
- `POST /api/v1/ingest` → rebuild/wipe the player pool (`reset=True`), and
- `POST /api/v1/scout/research` → spend real scrape-and-embed budget.

**Fix (no code change):** set `ADMIN_API_KEY` (and `ADMIN_EMAILS`/`ADMIN_PASSWORD`) in the Railway
environment. Optional code hardening: make an unset key **fail closed** when a production platform env
(`RAILWAY_*`/`RENDER_*`) is detected, while staying open on localhost — small, additive, needs your OK.

### S4 — Unreviewed dynamic SQL (Low, hygiene) — *this is the 1 test failure*
`notifications.py` builds two statements with f-strings. **Both are safe:** the only interpolated text is a
run of `?,?,?` placeholders; every value is bound as a parameter, and roles are filtered to `store.ROLES`
and ids cast to `int`. The suite flags it only because the module isn't on `_REVIEWED_SQL_MODULES`.
**Fix:** add `"notifications.py"` to that allowlist in `security/test_phase4_dast_fuzzing.py` (test-only).

### S5 — Quota key spoofable (Low)
`api/scout_quota.py` keys the SCOUT allowance on the account when logged in, else `request.client.host`.
Behind a proxy that trusts all `X-Forwarded-For`, an anonymous caller could rotate IPs to get extra free
queries. Logged-in delegate/auctioneer accounts are unlimited anyway, so impact is limited to free-tier abuse.
**Fix:** pin uvicorn `--forwarded-allow-ips` to the known proxy, or key anonymous quota on a coarser signal.

### S6 — API docs exposed (Informational)
`/docs` and `/openapi.json` are served (FastAPI defaults). The API is intentionally mostly-open for
spectators, so this is low-value, but disabling docs in production is a cheap hardening step if desired.

---

## 3. What is already solid (no action)

- **Passwords:** scrypt (n=2^14) with per-password random salt; constant-time verify; dummy-hash on
  unknown email to equalise login timing.
- **Sessions:** random 32-byte token in an **httpOnly, SameSite=Lax** cookie; only its SHA-256 is stored,
  so a DB leak can't be replayed; `Secure` set behind HTTPS; 30-day expiry swept on write.
- **Login throttling:** 10 failures per address/email per 10 min.
- **WebSocket trust boundary:** role is derived from the authenticated account on the handshake
  ("no field in which to lie"); `origin_allowed()` is a second lock on top of SameSite.
- **Room RBAC:** centralised `_require_auctioneer` / `_require_franchise` gates; account-role enforced
  server-side (a member can't seize an auctioneer chair).
- **NL→SQL:** tokenizing `validate_select_only` (blocks chaining, comments, non-SELECT keywords),
  enforced **twice** — before execution and again inside `execute_query`.
- **CORS:** locked to an explicit allowlist; the dangerous `["*"] + allow_credentials` combo was removed
  and documented against restoration.
- **Concurrency:** auction settlement behind an asyncio lock + version guard (Phase 1 suite green).
- **Secrets:** none committed; only `.env.example` tracked; `.gitignore` covers `.env*`, `*.db`, `*.sqlite`.
- **Frontend:** no `dangerouslySetInnerHTML` / `innerHTML` / `eval` sinks.

---

## 4. Recommended order (all await your approval)

1. **S3** — set `ADMIN_API_KEY` in Railway now (zero code, closes the biggest real exposure).
2. **S2** — add `cross-spawn` override (safe, non-breaking).
3. **S4** — allowlist `notifications.py` (turns the suite fully green).
4. **S1** — decide: breaking react-router v7 upgrade **or** v6 + input hardening.
5. **S5 / S6** — optional hardening.

---

## 5. BLA hardening — dry-run results (2026-12-08)

Ran `bla-agents@3.8.1 harden --dry-run` (Node v24.18.0 ✓). Nothing was written.

- **`bla harden . --dry-run` (whole repo) is the WRONG scope.** Auto-discovery
  swept in the backend Python source (`ipl_auction_rag_backend/**/*.py`), data
  files (`IPL AUCTION DATA.xlsx`, `aucteam-files.zip`) and **live `.env` files**.
  Hardening those would touch production backend architecture — out of bounds.
- **`bla harden ./dist --dry-run` is the correct scope:** exactly 43 artifacts —
  all shipped frontend JS chunks + `index.html`, nothing else. Not truncated.

**Recommendation if you later apply BLA:** target `./dist` only (or the Vite
bundler plugin, which processes only emitted chunks), never the repo root.
Applied status: **dry-run only**, per your choice. Nothing shipped.

### S7 — Stale secret-bearing `.env` backups on disk (Low, hygiene) — *surfaced by BLA*
`ipl_auction_rag_backend/` holds the live `.env` plus five stale copies:
`.env.backup-20260922-140321`, `.env.backup-preconsolidate-141808`,
`.env.backup-predburl-224741`, `.env.backup-prehermes-203514`,
`.env.bak-20261010-164354`. All are git-ignored (not committed) — good — but each
likely holds live API keys and they are multiplying. Any tool pointed at the repo
root (BLA included) copies them around.
**Fix:** delete the stale backups (keep only `.env` + `.env.example`); if any key
was ever exposed, rotate it. Left for you — I will not delete files holding secrets.

---

## 6. Mobile testing — local web-mode (2026-12-08)

Tool: `pierridotite/mobile-agent-testers` is GitHub-Actions-based (real iOS/Android
emulators or phone-browser web-mode; needs a repo + Claude token secret + model
spend). Per your choice, ran a **local phone-viewport pass** instead (built-in
browser at 375×812), which needs no GitHub/cost. The full agent run can be
scaffolded later.

**Screens checked (all render correctly at 375×812):**
- 3D stadium intro + "SKIP INTRO" — adapts to portrait ✓
- Create / Join auction room — cards stack cleanly ✓
- Log in / Create account — tabbed form, full-width controls ✓
- Backend reachable (API returned a proper 401 for logged-out `/me`) ✓

**Findings:**

### M1 — Nested `<button>` (real bug, mobile tap risk)
Console: `validateDOMNesting(...): <button> cannot appear as a descendant of
<button>`. `components/Auction/BlockView.tsx:32` renders a `<button>` inside the
`<button>` of `components/WarRoom/WarRoomTrigger.tsx` (via `BlockPreview`), on the
`Auctiq` landing hero. Invalid HTML; on touch the inner/outer handlers can swallow
or double-fire taps. **Fix:** make the inner element a non-button (e.g. `<span
role="button">` or restructure so the trigger isn't a button wrapping a button).
Low-risk, additive correction — awaiting your OK before I change UI code.

### M2 — 401 on load (benign, no action)
`/api/v1/accounts/me` returns 401 when logged out — the app's own "who am I"
probe. Expected; confirms backend connectivity.
