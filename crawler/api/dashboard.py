"""Server-rendered web dashboards for the crawler.

``/`` serves the WebSpider app: a no-build ES-module bundle under ``static/cc``
whose home page is the Live Spider Explorer (a real browser streamed over
``/api/v1/explorer/sessions/{id}/ws``), plus crawl history and Chart.js
analytics (vendored under static/vendor) over the JSON control plane.
``/classic`` keeps the original single-page dashboard available.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from .. import __version__

_HERE = Path(__file__).parent
_STATIC = _HERE / "static"
templates = Jinja2Templates(directory=str(_HERE / "templates"))

router = APIRouter(tags=["dashboard"], include_in_schema=False)


def _asset_version() -> str:
    """Cache-busting token derived from app.js's mtime.

    Changes whenever the JS is edited, so browsers fetch the new bundle instead
    of a stale cached copy (a fixed version string would never invalidate).
    """
    try:
        return str(int((_STATIC / "app.js").stat().st_mtime))
    except OSError:
        return __version__


def _cc_asset_version() -> str:
    """Cache-busting token for the command-center bundle (newest file mtime)."""
    try:
        return str(int(max(p.stat().st_mtime for p in (_STATIC / "cc").rglob("*.*"))))
    except (OSError, ValueError):
        return __version__


def _cc_import_map(version: str) -> str:
    """Import map pinning every command-center module to a versioned URL.

    Modules import each other by relative path, so without this a browser could
    keep an outdated module after an upgrade even though the entry script's
    ``?v=`` token changed.
    """
    root = _STATIC / "cc"
    imports = {
        f"/static/cc/{p.relative_to(root).as_posix()}": (
            f"/static/cc/{p.relative_to(root).as_posix()}?v={version}"
        )
        for p in sorted(root.rglob("*.js"))
    }
    return json.dumps({"imports": imports})


@router.get("/", response_class=HTMLResponse)
@router.get("/dashboard", response_class=HTMLResponse)
async def command_center(request: Request) -> HTMLResponse:
    version = _cc_asset_version()
    response = templates.TemplateResponse(
        request,
        "command_center.html",
        {
            "version": __version__,
            "api_prefix": "/api/v1",
            "asset_version": version,
            "import_map": _cc_import_map(version),
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/classic", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    response = templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "version": __version__,
            "api_prefix": "/api/v1",
            "asset_version": _asset_version(),
        },
    )
    # The dashboard shell is tiny and must always reflect the latest asset token,
    # so never let a browser serve it from cache.
    response.headers["Cache-Control"] = "no-store"
    return response
