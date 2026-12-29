"""
test_operations.py
Running the service (api/operations.py, db/backups.py, config/circuit.py): the
rate limit, request timing, JSON logs, daily copies, the breaker, the admin gate
on a deployment, and a send that counts once however often it arrives.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sqlite3
import sys
from datetime import date, timedelta

import pytest
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient

from accounts import store
from api import operations
from config import circuit
from config.settings import get_settings
from db import backups


@pytest.fixture
def app():
    app = FastAPI()
    app.add_middleware(operations.RateLimit)
    app.add_middleware(operations.RequestMonitor)

    @app.get("/api/v1/thing/{token}")
    async def thing(token: str):
        if token == "missing":
            raise HTTPException(status_code=404)
        if token == "broken":
            raise RuntimeError("broken")
        return {"ok": True}

    @app.post("/api/v1/chat")
    async def chat():
        return {"ok": True}

    @app.get("/api/v1/ping")
    async def ping():
        return {"ok": True}

    @app.get("/{path:path}")
    async def page(path: str):
        return {"page": path}

    @app.websocket("/api/v1/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        await socket.send_text("hello")
        await socket.close()

    return app


class TestRateLimit:
    def test_refuses_past_the_limit_and_says_when(self, app, monkeypatch):
        monkeypatch.setattr(get_settings(), "RATE_LIMIT_PER_MINUTE", 3)
        client = TestClient(app)
        assert [client.get("/api/v1/thing/a").status_code for _ in range(4)] == [200, 200, 200, 429]
        refused = client.get("/api/v1/thing/a")
        assert int(refused.headers["retry-after"]) >= 1 and "Too many requests" in refused.json()["detail"]

    def test_pages_pings_and_sockets_are_never_counted(self, app, monkeypatch):
        monkeypatch.setattr(get_settings(), "RATE_LIMIT_PER_MINUTE", 1)
        client = TestClient(app)
        client.get("/api/v1/thing/a")
        assert client.get("/api/v1/thing/a").status_code == 429
        assert client.get("/api/v1/ping").status_code == 200
        assert client.get("/about").status_code == 200
        with client.websocket_connect("/api/v1/ws") as socket:
            assert socket.receive_text() == "hello"

    def test_costly_routes_have_their_own_lower_limit(self, app, monkeypatch):
        monkeypatch.setattr(get_settings(), "RATE_LIMIT_COSTLY_PER_MINUTE", 1)
        client = TestClient(app)
        assert [client.post("/api/v1/chat").status_code for _ in range(2)] == [200, 429]
        assert client.get("/api/v1/thing/a").status_code == 200

    def test_refills_with_time_and_keeps_visitors_apart(self):
        buckets = operations.Buckets()
        assert buckets.take("a", 60, 0.0) == 0
        for _ in range(59):
            buckets.take("a", 60, 0.0)
        assert buckets.take("a", 60, 0.0) == pytest.approx(1.0)
        assert buckets.take("b", 60, 0.0) == 0
        assert buckets.take("a", 60, 1.01) == 0

    def test_forgets_idle_visitors(self):
        buckets = operations.Buckets()
        buckets.MOST = 3
        for name in "abc":
            buckets.take(name, 60, 0.0)
        buckets.take("d", 60, 100.0)
        assert set(buckets._level) == {"d"}

    def test_the_address_comes_from_the_edge_and_only_there(self, monkeypatch):
        scope = {"client": ("10.0.0.1", 1), "headers": [(b"x-real-ip", b"203.0.113.9")]}
        for name in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME"):
            monkeypatch.delenv(name, raising=False)
        assert operations.client_ip(scope) == "10.0.0.1"
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
        assert operations.client_ip(scope) == "203.0.113.9"


class TestTiming:
    @pytest.fixture(autouse=True)
    def _fresh(self, monkeypatch):
        monkeypatch.setattr(operations, "LATENCY", operations.Latency())

    def test_counts_by_pattern_and_never_names_the_address(self, app, caplog):
        client = TestClient(app, raise_server_exceptions=False)
        with caplog.at_level(logging.INFO, logger="api.access"):
            ok = client.get("/api/v1/thing/secret-token?q=private")
            client.get("/api/v1/thing/missing")
            client.get("/api/v1/thing/broken")
            client.get("/api/v1/nowhere")
        assert ok.headers["x-request-id"]
        assert "secret" not in caplog.text and "private" not in caplog.text
        rows = {row["route"]: row for row in operations.LATENCY.report()["routes"]}
        assert rows["GET /api/v1/thing/{token}"]["requests"] == 3
        assert rows["GET /api/v1/thing/{token}"]["errors"] == 1
        assert rows["GET (no such route)"]["requests"] == 1

    def test_percentiles(self):
        latency = operations.Latency()
        for ms in range(1, 101):
            latency.add("GET /x", ms, 200)
        row = latency.report()["routes"][0]
        assert (row["p50_ms"], row["p95_ms"], row["p99_ms"]) == (50, 95, 99)
        assert operations.Latency().report()["p95_ms"] is None

    def test_json_lines(self):
        try:
            raise ValueError("no")
        except ValueError:
            record = logging.LogRecord("x", logging.ERROR, "f", 1, "it %s", ("broke",), sys.exc_info())
        record.fields = {"status": 500}
        line = operations.JsonFormatter().format(record)
        entry = json.loads(line)
        assert "\n" not in line
        assert (entry["level"], entry["message"], entry["status"]) == ("error", "it broke", 500)
        assert "ValueError" in entry["exception"]


class TestBackups:
    @pytest.fixture
    def data(self, monkeypatch, tmp_path):
        settings = get_settings()
        for name, field in (("ipl.db", "SQLITE_DB_PATH"), ("memory.db", "SCOUT_MEMORY_PATH")):
            monkeypatch.setattr(settings, field, str(tmp_path / name))
        monkeypatch.setenv("ACCOUNTS_DB_PATH", str(tmp_path / "accounts.db"))
        for name in ("ipl.db", "accounts.db"):
            with sqlite3.connect(tmp_path / name) as conn:
                conn.execute("CREATE TABLE t (x)")
                conn.execute("INSERT INTO t VALUES (7)")
            conn.close()
        return tmp_path

    def test_a_copy_can_be_read_back_and_is_made_once_a_day(self, data):
        made = backups.back_up(date(2026, 12, 29))
        assert sorted(p.name for p in made.iterdir()) == ["accounts.db", "ipl.db"]
        conn = sqlite3.connect(made / "accounts.db")
        assert conn.execute("SELECT x FROM t").fetchone() == (7,)
        conn.close()
        assert backups.back_up(date(2026, 12, 29)) is None

    def test_keeps_the_newest_and_touches_nothing_else(self, data, monkeypatch):
        monkeypatch.setattr(get_settings(), "BACKUP_KEEP", 3)
        (data / "backups" / "mine").mkdir(parents=True)
        for n in range(5):
            backups.back_up(date(2026, 1, 1) + timedelta(days=n))
        assert sorted(p.name for p in (data / "backups").iterdir()) == [
            "2026-01-03", "2026-01-04", "2026-01-05", "mine"]

    def test_a_damaged_database_leaves_no_copy_and_loses_no_old_one(self, data):
        backups.back_up(date(2026, 1, 1))
        (data / "ipl.db").write_bytes(b"not a database at all" * 100)
        with pytest.raises(sqlite3.DatabaseError):
            backups.back_up(date(2026, 1, 2))
        assert (data / "backups" / "2026-01-01" / "ipl.db").is_file()
        assert not (data / "backups" / "2026-01-02").exists()


class TestBreaker:
    @pytest.fixture(autouse=True)
    def _fresh(self):
        circuit.reset()
        yield
        circuit.reset()

    def test_opens_rests_and_lets_one_through(self, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(circuit.time, "monotonic", lambda: now[0])
        guard = circuit.breaker("x")
        for _ in range(circuit.FAILURES):
            assert guard.allow()
            guard.failed()
        assert not guard.allow()
        now[0] += circuit.COOL_SECONDS + 1
        assert guard.allow() and not guard.allow()
        guard.succeeded()
        assert guard.allow() and guard.allow()

    def test_a_failing_model_is_skipped_for_the_next(self, monkeypatch):
        # A copy of its own: other test files put a stand-in over the shared
        # module's `complete` and leave it there.
        spec = importlib.util.find_spec("rag.llm_provider")
        llm_provider = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "llm_provider_copy", llm_provider)
        spec.loader.exec_module(llm_provider)

        asked = []

        def dispatch(provider, *args, **kwargs):
            asked.append(provider)
            if provider == "gemini":
                raise llm_provider.LLMError("503")
            return "answer"

        monkeypatch.setattr(llm_provider, "provider_chain", lambda: ["gemini", "groq"])
        monkeypatch.setattr(llm_provider, "_dispatch", dispatch)
        for _ in range(circuit.FAILURES + 2):
            assert llm_provider.complete("", [{"role": "user", "content": "hi"}]) == "answer"
        assert asked.count("gemini") == circuit.FAILURES
        assert asked.count("groq") == circuit.FAILURES + 2


class TestAdminGate:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        from fastapi import Depends

        from api.auth import require_admin

        monkeypatch.setenv("ACCOUNTS_DB_PATH", str(tmp_path / "accounts.db"))
        monkeypatch.setattr(store, "_ready_for", None)
        for name in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "RENDER"):
            monkeypatch.delenv(name, raising=False)
        app = FastAPI()
        app.post("/x", dependencies=[Depends(require_admin)])(lambda: {"ok": True})
        return TestClient(app)

    def test_no_key_is_open_locally_and_shut_on_a_deployment(self, client, monkeypatch):
        monkeypatch.setattr(get_settings(), "ADMIN_API_KEY", "")
        assert client.post("/x").status_code == 200
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
        assert client.post("/x").status_code == 401

    def test_the_key_still_opens_it_there(self, client, monkeypatch):
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
        monkeypatch.setattr(get_settings(), "ADMIN_API_KEY", "right")
        assert client.post("/x", headers={"X-Admin-Key": "right"}).status_code == 200
        assert client.post("/x", headers={"X-Admin-Key": "wrong"}).status_code == 401


class TestSendOnce:
    @pytest.fixture
    def people(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ACCOUNTS_DB_PATH", str(tmp_path / "accounts.db"))
        monkeypatch.setattr(store, "_ready_for", None)
        monkeypatch.setattr(get_settings(), "ADMIN_EMAILS", "root@example.test")
        make = lambda name, role: store.create_account(f"{name}@example.test", name, role, "x")  # noqa: E731
        return make("root", "auctioneer"), make("ann", "delegate"), make("bob", "delegate")

    @staticmethod
    def _gifts():
        with store._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM pass_gifts").fetchone()[0]

    def test_the_same_key_moves_the_passes_once(self, people):
        from accounts import passes

        root, ann, bob = people
        first = passes.send(root, [ann.id, bob.id], "D", 2, request_key="key-number-1")
        again = passes.send(root, [bob.id, ann.id], "D", 2, request_key="key-number-1")
        assert again["gifts"] == first["gifts"][::-1] and again["balances"] == first["balances"]
        assert self._gifts() == 2
        passes.send(root, [ann.id, bob.id], "D", 2, request_key="key-number-2")
        passes.send(root, [ann.id, bob.id], "D", 2)
        assert self._gifts() == 6

    def test_a_key_is_for_one_send_and_a_refused_send_does_not_use_it(self, people):
        from accounts import passes

        root, ann, bob = people
        with pytest.raises(passes.PassError):
            passes.send(root, [ann.id, 999], "D", 1, request_key="key-number-1")
        passes.send(root, [ann.id], "D", 1, request_key="key-number-1")
        with pytest.raises(passes.PassError):
            passes.send(root, [bob.id], "D", 1, request_key="key-number-1")
        assert self._gifts() == 1
