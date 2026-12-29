"""Pytest configuration: put the package root on sys.path, and keep the suite off
the production database."""
import sys
from pathlib import Path

import pytest

package_root = str(Path(__file__).resolve().parent.parent)
if package_root not in sys.path:
    sys.path.insert(0, package_root)


@pytest.fixture(autouse=True, scope="session")
def _never_touch_production_postgres():
    """
    Force every test in this suite onto local SQLite, whatever .env says.

    THE PROBLEM THIS EXISTS FOR. Call sites ask db.get_player_db() for a manager,
    and that factory returns PostgresManager whenever DATABASE_URL is set. A
    developer with a working Supabase connection in .env -- which is now the
    normal state, not an exotic one -- would therefore have the whole suite
    silently pointed at the production database.

    Nothing here writes to the players table (the security harness constructs
    SQLiteManager directly, and the DAST spider explicitly skips
    /api/v1/ingest), so the damage would be wrong answers rather than lost data:
    tests asserting against five seeded players would be served the real 284.
    But "wrong answers" includes a suite that passes when it should fail, and a
    test run should never depend on a network service being reachable anyway.

    autouse and session-scoped so it cannot be forgotten by a new test file.
    The original value is restored afterwards, so running the app in the same
    process later still sees the real configuration.
    """
    from config.settings import get_settings

    settings = get_settings()
    original = settings.DATABASE_URL
    settings.DATABASE_URL = ""
    try:
        yield
    finally:
        settings.DATABASE_URL = original


@pytest.fixture(autouse=True, scope="session")
def _ecosystem_off_by_default():
    """
    Rooms free, SCOUT unlimited and AUCTEAM open for the suite, as before the
    ecosystem existed, so tests about bidding are not tests about passes.
    tests/test_ecosystem.py switches them back on for itself.
    """
    from config.settings import get_settings

    settings = get_settings()
    original = settings.PASSES_ENFORCED, settings.SCOUT_FREE_LIMIT, settings.TIER_GATES, settings.AUTO_DRAW
    limits = settings.RATE_LIMIT_PER_MINUTE, settings.RATE_LIMIT_COSTLY_PER_MINUTE
    # The whole suite is one address making thousands of requests; and whether a
    # developer's .env asks for admin or demo accounts must not change what is counted.
    settings.RATE_LIMIT_PER_MINUTE = settings.RATE_LIMIT_COSTLY_PER_MINUTE = 0
    passwords = settings.ADMIN_PASSWORD, settings.ADMIN_INITIAL_PASSWORD, settings.DEMO_ACCOUNTS_PASSWORD
    settings.ADMIN_PASSWORD = settings.ADMIN_INITIAL_PASSWORD = settings.DEMO_ACCOUNTS_PASSWORD = ""
    settings.PASSES_ENFORCED, settings.SCOUT_FREE_LIMIT, settings.TIER_GATES = False, 0, False
    # Players put up by hand, as every room did before the random draw, so
    # tests about a lot are not racing the draw. test_hybrid_mode.py turns it on.
    settings.AUTO_DRAW = False
    try:
        yield
    finally:
        (settings.PASSES_ENFORCED, settings.SCOUT_FREE_LIMIT, settings.TIER_GATES,
         settings.AUTO_DRAW) = original
        settings.RATE_LIMIT_PER_MINUTE, settings.RATE_LIMIT_COSTLY_PER_MINUTE = limits
        (settings.ADMIN_PASSWORD, settings.ADMIN_INITIAL_PASSWORD,
         settings.DEMO_ACCOUNTS_PASSWORD) = passwords


@pytest.fixture(autouse=True, scope="session")
def _no_training_at_startup():
    """
    Opening the app in a test must not train SCOUT: that embeds a thousand
    documents on the CPU and writes over the developer's own knowledge file.
    """
    from config.settings import get_settings

    settings = get_settings()
    original, settings.SCOUT_TRAIN_AT_STARTUP = settings.SCOUT_TRAIN_AT_STARTUP, False
    try:
        yield
    finally:
        settings.SCOUT_TRAIN_AT_STARTUP = original


@pytest.fixture(autouse=True)
def _real_model_call_restored(monkeypatch):
    """
    Several tests assign a fake straight onto llm_provider.complete or the
    advisor's retrieve_for. Put the real ones back after each test, so a fake
    never answers for the next file. The same
    for the breakers: failures staged in one test must not rest a provider in another.
    """
    from config import circuit
    from rag import llm_provider
    from scout.agents import cricket_advisor

    monkeypatch.setattr(llm_provider, "complete", llm_provider.complete)
    monkeypatch.setattr(cricket_advisor, "retrieve_for", cricket_advisor.retrieve_for)
    circuit.reset()
