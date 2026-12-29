"""
ipl_news_feed.py
The player-news ledger's automatic source: the IPL's own media advisories on
iplt20.com.

**Why this site.** Every trade, injury replacement and withdrawal in the IPL is
announced by the league itself as a press release on iplt20.com, and the site
lets an identified crawler read its news (robots.txt, checked 2026-11-16:
`Allow: /`, with only /api/, /admin/, /e2e/ and /webview/ disallowed). It is
the primary source the other credible sites report from. ESPNcricinfo and
Cricbuzz both refuse an identified crawler, so they are not read here.

**When it runs.** From `POST /api/v1/scout/news/collect` (administrators), which
`scripts/refresh_knowledge.py` calls every week.

**How it reads.** The site publishes every article in a sitemap. Each run
reads the sitemap, picks the articles whose address says trade, replacement,
ruled out, injury, retention or release, and fetches only the ones it has not
read before (`news_feed_state.json`), politely -- one request every
SCOUT_REQUEST_DELAY seconds, as SCOUT's own user agent, honouring robots.txt.

**How it extracts, and why the summary is the league's own words.** The
advisories are formulaic ("CSK sign Akash Madhwal as a replacement for Ayush
Mhatre", "X and Y complete trade between DC and LSG"). Each record's summary is
the sentence from the advisory that states the event, copied rather than
paraphrased, so a record can never say more than the league did. The sentences
are found by rule. With SCOUT_NEWS_USE_MODEL a model reads the advisory first;
every name it returns must appear in the advisory's text, and every summary
must too, or the record is dropped.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.robotparser
from dataclasses import dataclass
from datetime import date, datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any

from config.settings import get_settings

logger = logging.getLogger(__name__)

BASE = "https://www.iplt20.com"
#: Advisories read in one run. The first run has a season to catch up on and
#: takes a few; at one page every two seconds this is about a minute and a half.
MAX_ARTICLES = 40
SITEMAP_INDEX = f"{BASE}/sitemap.xml"
SOURCE_NAME = "IPL (iplt20.com)"

#: Article addresses worth reading: the events a bidder's availability hangs on.
_CANDIDATE = re.compile(
    r"trade|traded|replace|replacement|ruled-out|injur|withdraw|retain|retention|"
    r"released|returns-to|moves-to|joins|sign",
    re.IGNORECASE,
)
#: Addresses that match the words above and are not about a player.
_NOT_PLAYER_NEWS = re.compile(
    r"bcci|rfp|tender|sponsor|coach|media-rights|fan-park|match-report|preview|quotation|"
    r"proposal|title-|partner|ceremony|auction-list|register",
    re.IGNORECASE,
)
#: Addresses that name a season too old to matter to this auction.
_OLD_SEASON = re.compile(r"(?:ipl|season)-?(20(?:0\d|1\d|2[0-4]))|vivo|pepsi|dream11|dlf", re.IGNORECASE)

#: Current franchises and the short forms the advisories use.
TEAMS: dict[str, str] = {
    "chennai super kings": "Chennai Super Kings", "csk": "Chennai Super Kings",
    "mumbai indians": "Mumbai Indians", "mi": "Mumbai Indians",
    "royal challengers bengaluru": "Royal Challengers Bengaluru",
    "royal challengers bangalore": "Royal Challengers Bengaluru", "rcb": "Royal Challengers Bengaluru",
    "kolkata knight riders": "Kolkata Knight Riders", "kkr": "Kolkata Knight Riders",
    "sunrisers hyderabad": "Sunrisers Hyderabad", "srh": "Sunrisers Hyderabad",
    "rajasthan royals": "Rajasthan Royals", "rr": "Rajasthan Royals",
    "delhi capitals": "Delhi Capitals", "dc": "Delhi Capitals",
    "punjab kings": "Punjab Kings", "pbks": "Punjab Kings",
    "lucknow super giants": "Lucknow Super Giants", "lsg": "Lucknow Super Giants",
    "gujarat titans": "Gujarat Titans", "gt": "Gujarat Titans",
}
_TEAM_RE = re.compile(
    r"\b(" + "|".join(sorted((re.escape(k) for k in TEAMS), key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

#: Capitalised words that start a "name" but are not people.
_NOT_A_NAME = {
    "Chennai", "Mumbai", "Royal", "Kolkata", "Sunrisers", "Rajasthan", "Delhi", "Punjab",
    "Lucknow", "Gujarat", "Indian", "Premier", "League", "Tata", "TATA", "IPL", "INR", "The",
    "Australian", "England", "English", "South", "New", "West", "Sri", "Afghanistan",
    "Karnataka", "Kerala", "Tamil", "Uttar", "Madhya", "Andhra", "Himachal", "Jammu",
    "Syed", "Ranji", "Vijay", "Colonel", "Board", "Control", "Cricket", "India", "He",
    "In", "A", "An", "Following", "Known", "Having", "Left", "Right", "Media", "Advisory",
    "Super", "Kings", "Indians", "Challengers", "Knight", "Riders", "Royals", "Capitals",
    "Giants", "Titans", "Hyderabad", "Bengaluru", "Bangalore", "Trophy", "Mushtaq", "Ali",
}
_WORD = r"[A-Z][a-z'\u2019-]+"
#: "Sam Curran", "T. Natarajan", "M Siddharth", "Quinton de Kock".
_NAME = re.compile(
    rf"\b((?:[A-Z]\.?\s)+{_WORD}(?:\s{_WORD})?|{_WORD}(?:\s+(?:(?:de|van|du|ul|ur)\s+)?{_WORD}){{1,3}})\b")


@dataclass
class Article:
    url: str
    title: str
    published: date | None
    keywords: str
    body: list[str]

    @property
    def text(self) -> str:
        return " ".join(self.body)


# ---------------------------------------------------------------------------
# Fetching, politely
# ---------------------------------------------------------------------------


class FeedUnavailable(RuntimeError):
    """The site could not be read. Nothing was recorded, so the next run tries again."""


class _Client:
    """One host, one user agent, robots.txt honoured, a delay between requests."""

    def __init__(self) -> None:
        import httpx

        settings = get_settings()
        self.agent = settings.SCOUT_USER_AGENT
        self.delay = max(1.0, settings.SCOUT_REQUEST_DELAY)
        self.http = httpx.Client(
            timeout=settings.SCOUT_SCRAPE_TIMEOUT, headers={"User-Agent": self.agent},
            follow_redirects=True,
        )
        self.robots = urllib.robotparser.RobotFileParser()
        self._last = 0.0
        robots = self.get(f"{BASE}/robots.txt", check=False)
        if robots is None:
            # Its rules are unknown, so nothing is fetched.
            self.http.close()
            raise FeedUnavailable("iplt20.com's robots.txt could not be read")
        self.robots.parse(robots.splitlines())

    def get(self, url: str, *, check: bool = True) -> str | None:
        if check and not self.robots.can_fetch(self.agent, url):
            logger.info("robots.txt disallows %s", url)
            return None
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        try:
            response = self.http.get(url)
        except Exception as exc:  # noqa: BLE001 - one page, not the run
            logger.warning("fetch failed %s: %s", url, exc)
            return None
        if response.status_code != 200:
            logger.warning("fetch %s returned %s", url, response.status_code)
            return None
        return response.text

    def close(self) -> None:
        self.http.close()


def _article_urls(client: _Client, since: date) -> list[str]:
    """
    Every article changed since `since`, the latest change first.

    The sitemap is in no useful order and gives the day a page last changed, not
    the day it was published, so an old article can appear here; its own date is
    checked once it is read.
    """
    index = client.get(SITEMAP_INDEX) or ""
    maps = [u for u in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", index)
            if u.startswith(BASE + "/") and "/sitemaps/articles-" in u]
    changed: dict[str, str] = {}
    for sitemap in maps:
        for entry in re.findall(r"<url>(.*?)</url>", client.get(sitemap) or "", re.DOTALL):
            loc = re.search(r"<loc>\s*([^<\s]+/news/article/[^<\s]+)\s*</loc>", entry)
            stamp = re.search(r"<lastmod>\s*(\d{4}-\d\d-\d\d[^<\s]*)", entry)
            if loc and loc.group(1).startswith(BASE + "/"):
                changed[loc.group(1)] = stamp.group(1) if stamp else "9999"  # undated: worth a look
    if not changed:
        raise FeedUnavailable("iplt20.com's list of articles could not be read")
    recent = [(stamp, url) for url, stamp in changed.items() if stamp >= since.isoformat()]
    return [url for _, url in sorted(recent, reverse=True)]


def candidates(urls: list[str]) -> list[str]:
    """The article addresses that look like player news from recent seasons."""
    out = []
    for url in urls:
        slug = url.rsplit("/", 1)[-1]
        if _CANDIDATE.search(slug) and not _NOT_PLAYER_NEWS.search(slug) and not _OLD_SEASON.search(slug):
            out.append(url)
    return out


def parse_article(url: str, page: str) -> Article:
    """Headline, publish date, keywords and the advisory's own paragraphs."""
    title = unescape((re.search(r"<title>([^<]*)</title>", page) or [None, ""])[1]).strip()
    stamp = re.search(r'"datePublished":"([^"]+)"', page)
    published = None
    if stamp:
        try:
            published = datetime.fromisoformat(stamp.group(1)).date()
        except ValueError:
            published = None
    keywords = (re.search(r'"keywords":"([^"]*)"', page) or [None, ""])[1]

    cleaned = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    lines = [unescape(ln).strip() for ln in re.sub(r"<[^>]+>", "\n", cleaned).splitlines()]
    lines = [" ".join(ln.split()) for ln in lines if ln.strip()]
    # The body follows the last repeat of the headline and runs until the
    # "more news" rail, whose entries are headlines: short, no full stop.
    start = max((i for i, ln in enumerate(lines) if ln == title), default=-1) + 1
    body: list[str] = []
    for line in lines[start:]:
        if len(line) < 60 and not line.endswith("."):
            if body:
                break
            continue
        body.append(line.replace("�", "'"))
    return Article(url=url, title=title, published=published, keywords=keywords, body=body[:12])


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _season(article: Article) -> int | None:
    """
    The IPL season an advisory is about, by when it was published.

    Not by the years it mentions, which are mostly a player's history. The IPL
    ends by the start of June; whatever is announced after that is for the next.
    """
    if article.published:
        return article.published.year + (1 if article.published.month >= 6 else 0)
    ipl = [int(y) for y in re.findall(r"IPL\s+(20[2-3]\d)", f"{article.title} {article.text}")]
    return max(ipl) if ipl else None


def _team(text: str) -> str | None:
    match = _TEAM_RE.search(text)
    return TEAMS[match.group(1).lower()] if match else None


def _only_team(text: str) -> str | None:
    """The franchise a text names, when it names exactly one."""
    named = {TEAMS[m.group(1).lower()] for m in _TEAM_RE.finditer(text)}
    return named.pop() if len(named) == 1 else None


def _sentences(article: Article) -> list[str]:
    out: list[str] = []
    for para in article.body:
        out += [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", para) if s.strip()]
    return out


def _names(text: str) -> list[str]:
    found = []
    for match in _NAME.finditer(text):
        name = match.group(1).strip()
        words = name.replace(".", " ").split()
        if not words or words[0] in _NOT_A_NAME or any(w in _NOT_A_NAME for w in words[1:2]):
            continue
        if _TEAM_RE.fullmatch(name):
            continue
        found.append(name)
    return list(dict.fromkeys(found))


#: What an advisory says of a player who is moving. The past tense is left out
#: on purpose: "had joined PBKS", "moved to GT ahead of IPL 2022" are history.
_MOVES = re.compile(
    r"\b(?:will(?: \w+)? (?:move|join|rejoin|represent|return)|(?:has|have) been traded|"
    r"(?:also )?(?:moves|joins|rejoins|returns|moving|join|move)|(?<!being )traded)\b"
)


def _trades(article: Article, everyone: list[str]) -> list[dict[str, Any]]:
    """
    Who moved where, read clause by clause: the player named last before the
    verb, and the first franchise after it.
    """
    title = article.title
    if not re.search(r"\btrade[ds]?\b|\breturns to\b|\bmoves to\b", title, re.IGNORECASE):
        return []
    called: dict[str, str] = {}
    for name in everyone:
        called[name] = name
        called.setdefault(name.split()[-1], name)
        if len(name.split()[0].rstrip(".")) > 2:
            called.setdefault(name.split()[0], name)
    if not called:
        return []
    mention = re.compile(r"\b(" + "|".join(sorted(map(re.escape, called), key=len, reverse=True)) + r")\b")
    # "Trade between DC and LSG": whoever joins one of the two left the other.
    pair: set[str] = set()
    for text in (title, _sentences(article)[0] if article.body else ""):
        if len(pair) != 2:
            pair = {TEAMS[m.group(1).lower()] for m in _TEAM_RE.finditer(text)}

    found: dict[str, dict[str, Any]] = {}
    for para in article.body:
        subject: list[str] = []
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", para):
            for clause in re.split(r",? while |; |, with ", sentence):
                verb = _MOVES.search(clause)
                before = clause[:verb.start()] if verb else clause
                names = [called[m.group(1)] for m in mention.finditer(before)]
                if names:
                    # "Khaleel Ahmed and Nathan Ellis join": both. Otherwise the last.
                    both = verb and re.search(r" and [^,]*$", before) and len(set(names)) > 1
                    subject = list(dict.fromkeys(names))[-2:] if both else [names[-1]]
                elif not re.search(r"\b(?:he|He)\b", before):
                    subject = subject if verb is None else []
                if not verb or not subject:
                    continue
                after = clause[verb.end():]
                source = re.search(rf"\bfrom (?:the )?{_TEAM_RE.pattern}", after, re.IGNORECASE)
                goal = _team(after[:source.start()] if source else after)
                if goal is None:
                    continue
                origin = _team(source.group(0)) if source else None
                if origin is None and len(pair) == 2 and goal in pair:
                    origin = next(iter(pair - {goal}))
                if origin == goal:
                    continue
                for name in subject:
                    found.setdefault(name, _record(
                        name, "trade", sentence.strip(), article, from_team=origin, to_team=goal))
    return list(found.values())


def _record(name: str, kind: str, summary: str, article: Article, **extra: Any) -> dict[str, Any]:
    return {
        "player_name": name, "kind": kind, "season": _season(article), "summary": summary[:600],
        "reported_on": article.published, "source_name": SOURCE_NAME, "source_url": article.url,
        **{k: v for k, v in extra.items() if v},
    }


def extract_by_rule(article: Article) -> list[dict[str, Any]]:
    """
    Events stated in an advisory, found by the advisories' own fixed phrasing.

    Every record's summary is a sentence of the advisory itself. A player is
    only recorded where a sentence names him alongside the event.
    """
    records: list[dict[str, Any]] = []
    sentences = _sentences(article)
    title = article.title
    everyone = _names(title + ". " + article.text)
    # "Pacer Asha Rao" at the start of a sentence is Asha Rao.
    everyone = [n for n in everyone if not any(n != other and n.endswith(" " + other) for other in everyone)]
    by_surname = {n.split()[-1]: n for n in everyone}

    def full(name: str) -> str:
        return by_surname.get(name.split()[-1], name) if len(name.split()) == 1 else name

    def sentence_with(*needles: str) -> str | None:
        for s in sentences:
            if all(n.lower() in s.lower() for n in needles):
                return s
        return None

    # --- replacements: "X ... replacement for (injured) Y" -----------------
    rep = re.search(
        r"(?P<new>[A-Z][\w.'’ -]+?)\s+(?:named|as|signs?|joins?|to replace|replaces)\b.*?"
        r"(?:replacement for|replace|in place of)\s+(?:the\s+)?(?:injured\s+)?(?P<old>[A-Z][\w.'’ -]+?)$",
        title,
    )
    pairs: list[tuple[str, str]] = []
    if rep:
        new = re.sub(r"^(?:.*\b(?:sign|signs|name|names|pick|picks|add|adds)\s+)", "", rep.group("new")).strip()
        pairs.append((new, rep.group("old").strip()))
    for s in sentences:
        for m in re.finditer(
            r"(?P<new>(?:[A-Z][a-z'’-]+\s?){1,3}) will join (?P<team>[A-Z]{2,4}|[A-Z][a-z]+(?: [A-Z][a-z]+){1,2})"
            r".*?replacement for (?:the injured |injured )?(?P<old>(?:[A-Z][a-z'’-]+\s?){1,3})",
            s,
        ):
            pairs.append((m.group("new").strip(), m.group("old").strip(" .")))
    for part in re.split(r",\s+(?=[A-Z])", title):
        swap = (re.search(rf"^(?P<new>{_NAME.pattern}) replaces (?P<old>{_NAME.pattern})", part)
                or re.search(rf"^(?P<new>{_NAME.pattern}) joins .*in place of (?P<old>{_NAME.pattern})", part))
        if swap:
            pairs.insert(0, (swap.group("new"), swap.group("old")))
    seen: set[str] = set()
    for new, old in dict.fromkeys(pairs):
        new, old = full(new), full(old)
        if new in seen or old in seen or not {new, old} <= set(everyone):
            continue
        seen |= {new, old}

        def about(name: str, *words: str) -> str | None:
            return sentence_with(name.split()[-1], *words) or sentence_with(name.split()[0], *words)

        out_line = about(old, "ruled out") or about(old, "injur") or about(old)
        in_line = about(new, "replace") or about(new) or title
        # The franchise from words about these two alone: an advisory often
        # announces two clubs' replacements together.
        clause = next((c for c in re.split(r",\s+(?=[A-Z])", title) if old in c or new in c), title)
        team = _only_team(clause) or _only_team(out_line or "") or _only_team(in_line) or _only_team(article.text)
        if out_line:
            said = out_line.lower()
            kind = "ruled_out" if "ruled out" in said else "injury" if "injur" in said else "unavailable"
            records.append(_record(old, kind, out_line, article, from_team=team))
        records.append(_record(new, "replacement", in_line, article, to_team=team))

    records.extend(r for r in _trades(article, everyone))

    # --- anyone else the advisory says was ruled out -----------------------
    for s in sentences:
        if "ruled out" not in s.lower():
            continue
        for name in _names(s):
            name = full(name)
            # Any record is enough: "before being ruled out" is an aside in a trade.
            if any(r["player_name"] == name for r in records):
                continue
            if len(name.split()) >= 2:
                records.append(_record(name, "ruled_out", s, article))
    return records


_LLM_SYSTEM = """You read one official IPL media advisory and list the player events it states.
Reply with JSON only: {"records": [{"player_name": str, "kind": str, "from_team": str|null,
"to_team": str|null, "summary": str}]}.
kind is one of: trade, retained, released, signed, replacement, injury, ruled_out, withdrawn, unavailable, suspension, returned.
Rules: only events the advisory states; player_name exactly as written in the advisory;
summary must be one sentence copied word for word from the advisory; teams as full franchise names.
A trade gives one record per player moved. A replacement gives one record for the player coming
in (replacement) and one for the player going out (ruled_out or injury, as the advisory says)."""


def extract_by_model(article: Article) -> list[dict[str, Any]] | None:
    """The same events, read by a model. None when no model answers."""
    from rag import llm_provider

    if not llm_provider.available():
        return None
    try:
        raw = llm_provider.complete(
            _LLM_SYSTEM,
            [{"role": "user", "content": f"HEADLINE: {article.title}\n\nADVISORY:\n" + "\n".join(article.body)}],
            task="research", temperature=0.0, max_tokens=900, timeout=25.0, json_object=True,
        )
        match = re.search(r"\{.*\}", raw or "", re.DOTALL)
        parsed = json.loads(match.group(0)) if match else {}
    except Exception as exc:  # noqa: BLE001 - the rule extractor stands in
        logger.info("model extraction failed for %s: %s", article.url, exc)
        return None

    text = f"{article.title} {article.text}".lower()
    out = []
    listed = parsed.get("records")
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("player_name") or "").strip()
        summary = " ".join(str(item.get("summary") or "").split())
        # Grounding: the name and the sentence must both be in the advisory.
        if len(name.split()) < 2 or name.lower() not in text:
            continue
        if not summary or summary.lower().rstrip(".") not in text:
            continue
        out.append(_record(
            name, str(item.get("kind") or "other"), summary, article,
            from_team=_team(str(item.get("from_team") or "")), to_team=_team(str(item.get("to_team") or "")),
        ))
    return out


# ---------------------------------------------------------------------------
# A run
# ---------------------------------------------------------------------------


def _state_path() -> Path:
    return get_settings().state_file("news_feed_state.json")


def load_state() -> dict[str, Any]:
    """What has been read, and how the last run went."""
    try:
        state = json.loads(_state_path().read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except Exception:  # noqa: BLE001 - no state is a first run
        return {}


def _save_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)


def read_new(
    processed: dict[str, Any], *, since: date, max_articles: int, use_model: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """
    Records from advisories not in `processed`: (records, what was read, notes).

    Blocking: network and sleeps. Newest first, so a capped run reads what
    matters now and leaves the older ones to the next.
    """
    records: list[dict[str, Any]] = []
    read: dict[str, Any] = {}
    client = _Client()
    try:
        listed = candidates(_article_urls(client, since))
        fresh = [u for u in listed if u not in processed]
        for url in fresh[:max_articles]:
            page = client.get(url)
            if page is None:
                continue  # not marked as read, so the next run tries it again
            article = parse_article(url, page)
            if article.published and article.published < since:
                read[url] = {"date": str(article.published), "records": 0, "skipped": "older than cutoff"}
                continue
            found = (extract_by_model(article) if use_model else None) or extract_by_rule(article)
            records.extend(found)
            read[url] = {"date": str(article.published), "title": article.title, "records": len(found)}
    finally:
        client.close()
    notes = [f"{len(listed)} player-news advisories listed, {len(fresh)} not read before, {len(read)} read now."]
    if len(fresh) > max_articles:
        notes.append(f"{len(fresh) - max_articles} are left for the next run.")
    return records, read, notes


_running = threading.Lock()


def is_running() -> bool:
    return _running.locked()


def collect(*, max_articles: int = MAX_ARTICLES) -> dict[str, Any]:
    """
    One run: read the new advisories and add their events to the news ledger.

    Blocking. Never raises: what went wrong is in the returned status, which is
    also kept for `load_state`. An advisory counts as read only once its
    records are saved.
    """
    from scout import news

    if not _running.acquire(blocking=False):
        return {"state": "running"}
    try:
        settings = get_settings()
        state = load_state()
        processed = state.setdefault("processed", {})
        status: dict[str, Any] = {"at": datetime.now(timezone.utc).isoformat()}
        try:
            records, read, notes = read_new(
                processed, since=date.fromisoformat(settings.SCOUT_NEWS_SINCE),
                max_articles=max_articles, use_model=settings.SCOUT_NEWS_USE_MODEL,
            )
            items = []
            for record in records:
                try:
                    items.append(news.NewsItem.model_validate(record))
                except Exception as exc:  # noqa: BLE001 - one bad record, not the run
                    logger.warning("skipped a collected record: %s", str(exc)[:160])
            added = news.add_collected(items)
            processed.update(read)
            notes.append(f"{len(items)} event(s) found, {added} new to the ledger.")
            status.update(state="ok", added=added, read=len(read), notes=notes)
        except Exception as exc:  # noqa: BLE001 - reported, and tried again next run
            logger.warning("IPL news feed run failed: %s", exc)
            why = str(exc) if isinstance(exc, FeedUnavailable) else f"{type(exc).__name__}"
            status.update(state="failed", added=0, error=why)
        state["last_run"] = status
        _save_state(state)
        return status
    finally:
        _running.release()
