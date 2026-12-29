"""
test_static_files.py
What the console's files are served with (api/static_files.py), and the
signed-out session answer every page starts with.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.static_files import YEAR, AssetFiles, accepts_brotli, brotli_copy


@pytest.fixture
def assets(tmp_path):
    (tmp_path / "app-abc.js").write_text("plain script")
    (tmp_path / "app-abc.js.br").write_bytes(b"packed script")
    (tmp_path / "photo-abc.jpg").write_bytes(b"photo")
    (tmp_path / "face-abc.woff2").write_bytes(b"font")
    app = FastAPI()
    app.mount("/assets", AssetFiles(directory=tmp_path))
    return TestClient(app)


def raw(client, path, encoding):
    """The body as sent: the fixture's `.br` is a stand-in, not real Brotli."""
    with client.stream("GET", path, headers={"accept-encoding": encoding}) as r:
        return r, b"".join(r.iter_raw())


@pytest.mark.parametrize("header,expected", [
    ("gzip, deflate, br, zstd", True), ("br;q=0.5", True), ("BR", True),
    ("gzip", False), ("br;q=0", False), ("br;q=x", False), ("", False), (None, False),
])
def test_accepts_brotli(header, expected):
    assert accepts_brotli(header) is expected


def test_brotli_copy_is_sent_only_to_browsers_that_take_it(assets):
    r, body = raw(assets, "/assets/app-abc.js", "gzip, br")
    assert r.status_code == 200 and body == b"packed script"
    assert r.headers["content-encoding"] == "br"
    assert r.headers["content-type"].startswith("text/javascript")
    r, body = raw(assets, "/assets/app-abc.js", "gzip")
    assert body == b"plain script" and "content-encoding" not in r.headers
    assert r.headers["vary"] == "Accept-Encoding"


def test_assets_are_cached_for_a_year_and_missing_ones_are_not(assets):
    for path in ("/assets/app-abc.js", "/assets/photo-abc.jpg"):
        r, _ = raw(assets, path, "br")
        assert r.status_code == 200 and r.headers["cache-control"] == YEAR
    r, body = raw(assets, "/assets/photo-abc.jpg", "br")
    assert body == b"photo" and r.headers["content-type"] == "image/jpeg"
    assert raw(assets, "/assets/face-abc.woff2", "br")[0].headers["content-type"] == "font/woff2"
    missing = assets.get("/assets/gone-abc.js")
    assert missing.status_code == 404 and "cache-control" not in missing.headers


def test_revalidation_answers_304(assets):
    first, _ = raw(assets, "/assets/app-abc.js", "br")
    again = assets.get("/assets/app-abc.js", headers={"accept-encoding": "br", "if-none-match": first.headers["etag"]})
    assert again.status_code == 304


def test_brotli_copy_needs_the_file(tmp_path):
    page = tmp_path / "index.html"
    page.write_text("x")
    assert brotli_copy(page, "br") is None
