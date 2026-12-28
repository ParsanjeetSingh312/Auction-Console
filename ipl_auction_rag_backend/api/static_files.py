"""
static_files.py
The built console's files, compressed and cached properly.

`npm run build` writes a Brotli copy (`name.js.br`) beside every script, style
sheet and page it emits (vite.config.ts), at the highest setting, once. This
sends that copy to a browser that accepts Brotli and the plain file to one that
does not, so nothing is compressed while a request -- or a live auction -- waits.

Everything under /assets has a content hash in its name: a changed file is a new
URL, so a browser may keep each one for a year without ever being stale.
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException

# Python's slim images do not know this one and would call fonts plain bytes.
mimetypes.add_type("font/woff2", ".woff2")

YEAR = "public, max-age=31536000, immutable"


def accepts_brotli(accept_encoding: str | None) -> bool:
    """Whether an Accept-Encoding header allows `br` (`br;q=0` refuses it)."""
    for part in (accept_encoding or "").lower().split(","):
        name, _, params = part.partition(";")
        if name.strip() != "br":
            continue
        weight = params.replace(" ", "")
        try:
            return not weight.startswith("q=") or float(weight[2:]) > 0
        except ValueError:
            return False
    return False


def brotli_copy(path: Path, accept_encoding: str | None) -> Path | None:
    """The Brotli copy of `path`, if there is one and the browser takes it."""
    copy = path.with_name(path.name + ".br")
    return copy if accepts_brotli(accept_encoding) and copy.is_file() else None


class AssetFiles(StaticFiles):
    """/assets: a year's cache, and the Brotli copy when it can be used."""

    async def get_response(self, path: str, scope):
        response = None
        if accepts_brotli(Headers(scope=scope).get("accept-encoding")):
            try:
                response = await super().get_response(path + ".br", scope)
            except HTTPException as exc:
                if exc.status_code != 404:  # no copy: images, fonts, small files
                    raise
        if response is not None:
            response.headers["Content-Encoding"] = "br"
            kind = mimetypes.guess_type(path)[0] or "application/octet-stream"
            # Windows can map .js to text/plain, which a module script refuses.
            if path.endswith(".js"):
                kind = "text/javascript"
            response.headers["Content-Type"] = f"{kind}; charset=utf-8" if kind.startswith("text/") else kind
        else:
            response = await super().get_response(path, scope)
        if response.status_code in (200, 206, 304):
            response.headers["Cache-Control"] = YEAR
            response.headers["Vary"] = "Accept-Encoding"
        return response
