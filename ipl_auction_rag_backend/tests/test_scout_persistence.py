"""
test_scout_persistence.py
Stage 5: what SCOUT learns survives a deploy, and stays current.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import date

import pytest

from config.settings import Settings, get_settings
from scout import knowledge, news
from scout.tools import ipl_news_feed as feed
from scout.tools.ipl_news_feed import Article, extract_by_rule


def item(name="Asha Rao", **changes) -> news.NewsItem:
    return news.NewsItem(**{
        "player_name": name, "kind": "trade", "season": 2027, "to_team": "Delhi Capitals",
        "summary": f"{name} moves to Delhi Capitals.", "reported_on": date(2026, 11, 12),
        "source_url": "https://www.iplt20.com/news/article/a-trade", **changes})


@pytest.fixture
def state(monkeypatch, tmp_path):
    """A host: the repository's files in one place, the live ones in another."""
    settings = get_settings()
    (tmp_path / "repo" / "data").mkdir(parents=True)
    monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path / "repo")
    monkeypatch.setattr(settings, "SCOUT_STATE_DIR", str(tmp_path / "disk"))
    monkeypatch.setattr(settings, "SCOUT_NEWS_PATH", str(tmp_path / "disk" / "player_news.json"))
    monkeypatch.setattr(settings, "SCOUT_KNOWLEDGE_PATH", str(tmp_path / "disk" / "scout_knowledge.json"))
    monkeypatch.setattr(news, "_resolve_pool_id", lambda name: None)
    return tmp_path


def ship(state, *items):
    """What the next deploy brings."""
    with_ids = [i.model_copy(update={"id": i.id or news._item_id(i)}) for i in items]
    news.shipped_path().write_text(json.dumps(
        {"items": [i.model_dump(mode="json", exclude_none=True) for i in with_ids]}), encoding="utf-8")
    return with_ids


def held() -> dict[str, str]:
    return {i.player_name: i.summary for i in news.load_news()}


class TestWhereThingsLive:
    def test_one_folder_moves_everything(self, tmp_path):
        s = Settings(SCOUT_STATE_DIR=str(tmp_path), _env_file=None)
        for path in (s.SCOUT_KNOWLEDGE_PATH, s.SCOUT_NEWS_PATH, s.SCOUT_MEMORY_PATH):
            assert str(tmp_path) in path
        assert s.state_file("stats_status.json").parent == tmp_path

    def test_a_path_set_on_its_own_wins(self, tmp_path):
        s = Settings(SCOUT_STATE_DIR=str(tmp_path), SCOUT_MEMORY_PATH="/data/scout_memory.db", _env_file=None)
        assert s.SCOUT_MEMORY_PATH == "/data/scout_memory.db"

    def test_a_developers_machine_is_unchanged(self):
        s = Settings(_env_file=None)
        assert s.state_file("stats_status.json") == s.PROJECT_ROOT / "data" / "stats_status.json"


class TestNewsAcrossDeploys:
    def test_a_deploy_adds_its_news_and_keeps_what_was_added_here(self, state):
        ship(state, item("Shipped One"))
        assert news.merge_shipped()["added"] == 1
        news.upsert([item("Added Here")])
        ship(state, item("Shipped One"), item("Shipped Two"))
        assert news.merge_shipped() == {"added": 1, "updated": 0, "withdrawn": 0}
        assert set(held()) == {"Shipped One", "Shipped Two", "Added Here"}
        assert news.merge_shipped() == {"added": 0, "updated": 0, "withdrawn": 0}

    def test_a_deleted_record_stays_deleted(self, state):
        [shipped] = ship(state, item())
        news.merge_shipped()
        assert news.delete(shipped.id)
        news.merge_shipped()
        assert held() == {}
        assert news.add_collected([item()]) == 0, "nor may the feed bring it back"
        news.upsert([item()], restore=False)
        assert held() == {}, "nor a workbook that is read on every run"
        news.upsert([item()])
        assert set(held()) == {"Asha Rao"}, "someone adding it by hand may"
        news.merge_shipped()
        assert set(held()) == {"Asha Rao"}

    def test_a_correction_in_the_repository_arrives(self, state):
        [first] = ship(state, item())
        news.merge_shipped()
        ship(state, first.model_copy(update={"summary": "Corrected: the fee was 4 crore."}))
        assert news.merge_shipped()["updated"] == 1
        assert held()["Asha Rao"].startswith("Corrected")

    def test_an_edit_made_here_is_not_overwritten(self, state):
        [first] = ship(state, item())
        news.merge_shipped()
        news.upsert([first.model_copy(update={"summary": "Edited on the live site."})])
        news.merge_shipped()
        assert held()["Asha Rao"] == "Edited on the live site."
        ship(state)
        news.merge_shipped()
        assert held()["Asha Rao"] == "Edited on the live site."

    def test_a_withdrawn_record_goes(self, state):
        ship(state, item("Wrong Report"), item("Right Report"))
        news.merge_shipped()
        ship(state, item("Right Report"))
        assert news.merge_shipped()["withdrawn"] == 1
        assert set(held()) == {"Right Report"}

    def test_a_damaged_ledger_is_never_overwritten(self, state):
        ship(state, item())
        news.news_path().parent.mkdir(parents=True)
        news.news_path().write_text("{broken", encoding="utf-8")
        for change in (news.merge_shipped, lambda: news.upsert([item()]), lambda: news.add_collected([item()])):
            with pytest.raises(ValueError):
                change()
        assert news.news_path().read_text(encoding="utf-8") == "{broken"

    @pytest.mark.parametrize("url,credible", [
        ("https://www.espncricinfo.com/story/x", True), ("https://m.cricbuzz.com/x", True),
        ("https://www.iplt20.com/news", True), ("https://evil.example/?r=espncricinfo.com", False),
        ("https://espncricinfo.com.evil.example/x", False), ("https://notcricbuzz.com/x", False),
        ("https://espncricinfo.com@evil.example/x", False), ("http://[broken", False),
    ])
    def test_a_credible_source_is_the_site_itself(self, url, credible):
        assert item(source_url=url).credible is credible

    def test_the_same_event_is_not_recorded_twice(self, state):
        news.upsert([item(kind="ruled_out", source_url="https://www.iplt20.com/a")])
        again = item(kind="injury", source_url="https://www.iplt20.com/b", reported_on=date(2026, 11, 14))
        later = item(kind="injury", source_url="https://www.iplt20.com/c", reported_on=date(2027, 3, 1))
        assert news.add_collected([again]) == 0
        assert news.add_collected([later, later]) == 1


# ---------------------------------------------------------------------------
# The IPL news feed
# ---------------------------------------------------------------------------


def article(title, *body, published=date(2026, 11, 17)) -> Article:
    return Article(url="https://www.iplt20.com/news/article/x", title=title, published=published,
                   keywords="", body=list(body))


def events(a: Article) -> set[tuple]:
    return {(r["player_name"], r["kind"], r.get("from_team"), r.get("to_team"), r["season"]) for r in extract_by_rule(a)}


class TestFeedReading:
    def test_trades_go_the_right_way(self):
        a = article(
            "Asha Rao and M. Pillai traded to Rajasthan Royals, Bina Sen traded to Lucknow Super Giants",
            "Pacer Asha Rao will represent the Rajasthan Royals (RR) in IPL 2027 after being traded from Lucknow "
            "Super Giants (LSG). Rao had joined LSG at the IPL 2025 auction.",
            "Spinner M Pillai will also move to RR from LSG for INR 75 lakh.",
            "Meanwhile, Bina Sen has been traded to LSG from RR for INR 2.4 crore.")
        assert events(a) == {
            ("Asha Rao", "trade", "Lucknow Super Giants", "Rajasthan Royals", 2027),
            ("M Pillai", "trade", "Lucknow Super Giants", "Rajasthan Royals", 2027),
            ("Bina Sen", "trade", "Rajasthan Royals", "Lucknow Super Giants", 2027)}

    def test_history_is_not_a_trade(self):
        a = article("CSK and SRH complete trade for Asha Rao",
                    "Asha Rao moves to CSK. Rao moved to GT ahead of IPL 2022 and returned to MI in 2024.")
        assert events(a) == {("Asha Rao", "trade", "Sunrisers Hyderabad", "Chennai Super Kings", 2027)}

    def test_two_clubs_in_one_advisory_are_kept_apart(self):
        a = article("Asha Rao replaces Bina Sen in KKR, Chand Das joins GT in place of Dev Iyer",
                    "Kolkata Knight Riders (KKR) and Gujarat Titans (GT) have picked Asha Rao and Chand Das as replacements.",
                    "Rao will replace the injured Bina and join KKR.", "Das replaces the injured Dev Iyer in GT.",
                    published=date(2026, 3, 25))
        got = events(a)
        assert ("Bina Sen", "injury", "Kolkata Knight Riders", None, 2026) in got
        assert ("Dev Iyer", "injury", "Gujarat Titans", None, 2026) in got
        assert ("Chand Das", "replacement", None, "Gujarat Titans", 2026) in got

    def test_an_article_about_nobody_records_nothing(self):
        assert events(article("Player retentions announced", "The 10 franchises have finalised their lists.")) == set()


class TestFeedRuns:
    PAGE = ("<title>Asha Rao traded to Delhi Capitals from Mumbai Indians</title>"
            '<script>{"datePublished":"2026-11-17T10:00:00+05:30"}</script>'
            "<h1>Asha Rao traded to Delhi Capitals from Mumbai Indians</h1><p>Asha Rao will move to Delhi "
            "Capitals (DC) from Mumbai Indians (MI) for IPL 2027.</p>")

    @pytest.fixture
    def site(self, monkeypatch, state):
        pages = {}
        entries = "".join(
            f"<url><loc>{feed.BASE}/news/article/player-{n}-traded</loc><lastmod>{day}T00:00:00Z</lastmod></url>"
            for n, day in (("old", "2012-03-01"), ("first", "2026-11-01"), ("newest", "2026-12-09")))
        pages[f"{feed.BASE}/robots.txt"] = "User-agent: *\nAllow: /\nDisallow: /admin/"
        pages[feed.SITEMAP_INDEX] = (f"<loc>{feed.BASE}/sitemaps/articles-0.xml</loc>"
                                     "<loc>https://evil.example/sitemaps/articles-1.xml</loc>")
        pages[f"{feed.BASE}/sitemaps/articles-0.xml"] = (
            entries + "<url><loc>https://evil.example/news/article/x-traded</loc></url>")
        for n in ("old", "first", "newest"):
            pages[f"{feed.BASE}/news/article/player-{n}-traded"] = self.PAGE
        asked = []

        class Reply:
            def __init__(self, text):
                self.status_code, self.text = (200, text) if text is not None else (503, "")

        class Http:
            def __init__(self, **_): ...
            def get(self, url):
                asked.append(url)
                return Reply(pages.get(url))
            def close(self): ...

        import httpx

        monkeypatch.setattr(httpx, "Client", Http)
        monkeypatch.setattr(feed.time, "sleep", lambda s: None)
        return pages, asked

    def test_the_newest_is_read_first_and_only_once(self, site):
        pages, asked = site
        status = feed.collect(max_articles=1)
        assert status["state"] == "ok" and status["added"] == 1
        assert [u for u in asked if "/news/article/" in u] == [f"{feed.BASE}/news/article/player-newest-traded"]
        assert held() and not any("evil.example" in u for u in asked)

        feed.collect()
        feed.collect()
        read = [u for u in asked if "/news/article/" in u]
        assert len(read) == len(set(read)) == 2, "each page once, and none older than the cutoff"

    def test_a_page_that_fails_is_tried_again(self, site):
        pages, _ = site
        url = f"{feed.BASE}/news/article/player-newest-traded"
        page, pages[url] = pages[url], None
        feed.collect()
        assert url not in feed.load_state()["processed"]
        pages[url] = page
        feed.collect()
        assert url in feed.load_state()["processed"]

    @pytest.mark.parametrize("gone", ["robots.txt", "sitemap.xml"])
    def test_an_unreadable_site_is_a_reported_failure(self, site, gone):
        pages, asked = site
        pages[f"{feed.BASE}/{gone}"] = None
        status = feed.collect()
        assert status["state"] == "failed" and gone.split(".")[0] in status["error"].replace("list of articles", "sitemap")
        assert not any("/news/article/" in u for u in asked)

    def test_nothing_counts_as_read_when_saving_fails(self, site, monkeypatch):
        def broken(items):
            raise OSError("disk full")

        monkeypatch.setattr(news, "add_collected", broken)
        assert feed.collect()["state"] == "failed"
        assert not feed.load_state()["processed"]


def test_every_provider_knows_the_research_task():
    from rag import llm_provider

    for provider in ("groq", "gemini", "anthropic", "hermes"):
        assert llm_provider.model_for("research", provider)


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------


@pytest.fixture
def training(monkeypatch, state):
    """Training with the slow part replaced: each run takes until it is let go."""
    runs: list[str] = []
    gate = threading.Event()

    def run(*, reason, excel_path=None):
        runs.append(reason)
        assert gate.wait(10)
        if reason == "fails":
            raise RuntimeError("no memory")
        return {"reason": reason}

    monkeypatch.setattr(knowledge, "train_sync", run)
    monkeypatch.setattr(knowledge, "_task", None)
    monkeypatch.setattr(knowledge, "_queued", None)
    monkeypatch.setattr(knowledge, "_last_error", None)
    return runs, gate


def test_training_asked_for_during_a_run_happens_after_it(training):
    runs, gate = training

    async def go():
        assert knowledge.start_training("first") == "started"
        while not runs:
            await asyncio.sleep(0.01)
        assert knowledge.start_training("second") == "queued"
        assert knowledge.start_training("third") == "queued"
        assert knowledge.status()["running"] and knowledge.status()["queued"]
        gate.set()
        await knowledge._task

    asyncio.run(go())
    assert runs == ["first", "third"], "one more run covers everything asked for meanwhile"
    assert not knowledge.status()["running"]


def test_a_failed_run_is_reported_and_the_queued_one_still_happens(training):
    runs, gate = training

    async def go(*reasons):
        for reason in reasons:
            knowledge.start_training(reason)
            while not runs:
                await asyncio.sleep(0.01)
        gate.set()
        await knowledge._task

    asyncio.run(go("fails", "second"))
    assert runs == ["fails", "second"] and knowledge.status()["error"] is None
    asyncio.run(go("fails"))
    assert knowledge.status()["error"] == "RuntimeError"


def test_changed_news_makes_the_knowledge_out_of_date(state):
    assert knowledge.out_of_date() == "no trained knowledge yet"
    news.upsert([item()])
    knowledge.knowledge_path().write_text(json.dumps(
        {"brief": "x", "news_fingerprint": knowledge.news_fingerprint()}), encoding="utf-8")
    assert knowledge.out_of_date() is None
    news.upsert([item("Bina Sen")])
    time.sleep(0.01)
    assert "news" in knowledge.out_of_date()


def test_searches_during_a_retrain_use_the_last_one(state, monkeypatch, tmp_path):
    """The real collection swap, with a stand-in for the embedding model."""
    from db import chroma_manager

    class Model:
        def embed_documents(self, texts):
            return [[1.0, float(len(t) % 7), 0.5] for t in texts]

        def embed_query(self, text):
            return [1.0, 1.0, 0.5]

    settings = get_settings()
    monkeypatch.setattr(settings, "CHROMA_DB_PATH", str(tmp_path / "chroma"))
    monkeypatch.setattr(chroma_manager, "get_embedding_model", Model)
    monkeypatch.setattr(knowledge, "archive_path", lambda: tmp_path / "none.zip")
    monkeypatch.setattr(news, "load_workbook_sheet", lambda path=None: ([], []))
    news.upsert([item()])
    knowledge.train_sync(reason="one")
    assert knowledge.semantic("trades")
    first = knowledge._collection_name()

    during = []
    embed = knowledge._embed

    def slow(documents, name):
        count = embed(documents, name)
        during.append((len(knowledge.semantic("trades")), knowledge._collection_name()))
        return count

    monkeypatch.setattr(knowledge, "_embed", slow)
    time.sleep(0.02)
    knowledge.train_sync(reason="two")
    second = knowledge._collection_name()
    assert during[0][0] > 0 and during[0][1] == first != second

    def broken(documents, name):
        raise RuntimeError("out of memory")

    monkeypatch.setattr(knowledge, "_embed", broken)
    time.sleep(0.02)
    knowledge.train_sync(reason="three")
    assert knowledge._collection_name() == second and knowledge.semantic("trades"), "a failed run costs nothing"

    monkeypatch.setattr(knowledge, "_embed", embed)
    time.sleep(0.02)
    knowledge.train_sync(reason="four")
    names = {getattr(c, "name", c) for c in chroma_manager.ChromaManager()._client.list_collections()}
    assert first not in names and len(names) == 2, "old collections are cleared away"


def _tiny_archive(path):
    import zipfile

    match = {
        "info": {"dates": ["2026-04-01"], "teams": ["A", "B"], "players": {"A": ["V Kohli"], "B": ["JJ Bumrah"]},
                 "registry": {"people": {"V Kohli": "k1", "JJ Bumrah": "b1"}}},
        "innings": [{"team": "A", "overs": [{"over": 0, "deliveries": [
            {"batter": "V Kohli", "bowler": "JJ Bumrah", "runs": {"batter": 4, "total": 4}}]}]}]}
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("1.json", json.dumps(match))
    return path


POOL = [{"id": 1, "player_name": "Virat Kohli", "role": "Batter", "country": "India", "matches": 1},
        {"id": 2, "player_name": "Jasprit Bumrah", "role": "Bowler", "country": "India", "matches": 1}]


def test_the_archive_is_read_outside_the_web_server(tmp_path, monkeypatch):
    from scout import archive_worker

    monkeypatch.setattr(knowledge, "read_archive", lambda *a: pytest.fail("read in this process"))
    read, mapping = archive_worker.read_in_background(_tiny_archive(tmp_path / "a.zip"), POOL)
    assert read.matches == 1 and read.lines["k1"][2026].runs == 4 and isinstance(mapping, dict)


def test_a_worker_that_cannot_start_costs_speed_not_knowledge(tmp_path, monkeypatch):
    from scout import archive_worker

    monkeypatch.setattr(archive_worker.sys, "executable", str(tmp_path / "missing"))
    read, _ = archive_worker.read_in_background(_tiny_archive(tmp_path / "a.zip"), POOL)
    assert read.matches == 1


# ---------------------------------------------------------------------------
# The routes and the weekly job
# ---------------------------------------------------------------------------


def test_only_an_administrator_collects_news(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import routes_scout

    monkeypatch.setattr(get_settings(), "ADMIN_API_KEY", "key")
    collected = []
    monkeypatch.setattr(feed, "collect", lambda max_articles: collected.append(max_articles) or {"added": 2})
    trained = []
    monkeypatch.setattr(knowledge, "start_training", trained.append)
    app = FastAPI()
    app.include_router(routes_scout.router)
    with TestClient(app) as client:
        path = "/api/v1/scout/news/collect"
        assert client.post(path).status_code == 401 and client.get(path).status_code == 401
        admin = {"X-Admin-Key": "key"}
        assert client.post(path, headers=admin).status_code == 202
        until = time.monotonic() + 5
        while client.get(path, headers=admin).json()["running"] and time.monotonic() < until:
            time.sleep(0.02)
    assert collected == [40] and trained == ["news collected"]


@pytest.mark.parametrize("after,code", [
    ({"trained_at": "new", "running": False}, 0), ({"trained_at": "old", "running": False}, 1),
    ({"trained_at": "new", "running": False, "error": "RuntimeError"}, 1),
])
def test_the_weekly_job_fails_when_training_did_not_finish(monkeypatch, after, code):
    from scripts import refresh_knowledge as job

    calls = []

    def call(method, path, timeout=60):
        calls.append((method, path.split("?")[0]))
        if path.endswith("/knowledge"):
            return after if ("POST", "/api/v1/scout/train") in calls else {"trained_at": "old"}
        return {"running": False, "last_run": {"state": "failed", "error": "site down"}}

    monkeypatch.setattr(job, "_call", call)
    monkeypatch.setattr(job, "_post", lambda path, payload, timeout: calls.append(("POST", path)) or (200, "{}"))
    assert job.main() == code
    order = [p.rsplit("/", 1)[-1] for m, p in calls if m == "POST"]
    assert order == ["ingest", "research", "collect", "train"]
