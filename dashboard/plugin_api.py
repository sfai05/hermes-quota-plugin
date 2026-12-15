"""Quota plugin dashboard API — in-process backend for the desktop widget.

Mounted at ``/api/plugins/quota/`` by the dashboard/gateway server (or the
per-profile plugin host). The desktop widget calls these routes through
``ctx.rest`` instead of spawning ``hermes quota ...`` via ``cli.exec``:

* Every CLI spawn paid the full Hermes CLI startup (``load_hermes_dotenv`` →
  one ``op read`` per mapped 1Password secret, sequentially) before the quota
  command even ran. With 20+ mappings that took longer than the widget's 15 s
  client deadline and burned a 1Password read per secret on every poll.
* ``/snapshot`` reads ``quota_cache.json`` in the gateway process (milliseconds,
  no network, no CLI spawn).
* ``/refresh`` runs the plugin's own ``refresh_quota_cache()`` inside the
  gateway process, inside the request's profile secret scope, so provider
  fetchers reuse already-hydrated credentials. Single-flight: concurrent
  callers join the running sweep instead of starting a second one.

The plugin package is loaded by path under its own module name because the
dashboard loader imports this file standalone (not as a package submodule);
relative imports inside the package resolve against the synthetic package.
"""

from __future__ import annotations

import contextvars
import importlib.util
import json
import logging
import sys
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

log = logging.getLogger(__name__)

router = APIRouter()

_PKG_NAME = "hermes_quota_plugin_widget_backend"
_SNAPSHOT_SEEN = False
_PKG = None
_PKG_LOCK = threading.Lock()

_REFRESH_LOCK = threading.Lock()
_REFRESH_THREAD = None
_REFRESH_STATE: dict = {
    "running": False,
    "ok": None,
    "error": None,
    "started_at": None,
    "finished_at": None,
}

# A sweep is bounded by the plugin's REFRESH_BUDGET_S (20 s). Join a little
# past that so the HTTP caller gets the finished state instead of a timeout.
_REFRESH_WAIT_S = 24.0


def _plugin_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _load_pkg():
    """Import the quota plugin package (parent of this dashboard/ dir)."""
    global _PKG
    if _PKG is not None:
        return _PKG
    with _PKG_LOCK:
        if _PKG is not None:
            return _PKG
        existing = sys.modules.get(_PKG_NAME)
        if existing is not None:
            _PKG = existing
            return _PKG
        init = _plugin_dir() / "__init__.py"
        spec = importlib.util.spec_from_file_location(
            _PKG_NAME, init, submodule_search_locations=[str(_plugin_dir())]
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("quota plugin package is not importable")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_PKG_NAME] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(_PKG_NAME, None)
            raise
        _PKG = mod
        return _PKG


def _snapshot_json() -> str:
    pkg = _load_pkg()
    return pkg.commands._render_quota_json()


@router.get("/snapshot")
def quota_snapshot() -> Response:
    """The exact JSON payload ``hermes quota status --json --cached`` prints."""
    global _SNAPSHOT_SEEN
    if not _SNAPSHOT_SEEN:
        _SNAPSHOT_SEEN = True
        log.info("quota dashboard API: first /snapshot request served in-process")
    try:
        text = _snapshot_json()
    except Exception as exc:  # surfaced to the widget as a 500
        log.warning("quota snapshot failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"quota snapshot failed: {type(exc).__name__}") from exc
    return Response(content=text, media_type="application/json")


def _run_refresh() -> None:
    ok = True
    error = None
    try:
        _load_pkg().quota_cache.refresh_quota_cache()
    except Exception as exc:  # fail loudly in the state, never crash the server
        ok = False
        error = f"{type(exc).__name__}: {exc}"
        log.warning("quota refresh failed: %s", error)
    with _REFRESH_LOCK:
        _REFRESH_STATE.update(
            running=False, ok=ok, error=error, finished_at=time.time()
        )


@router.post("/refresh")
def quota_refresh() -> dict:
    """Run (or join) one refresh sweep in-process and wait for its outcome.

    The sweep is started on a thread with a *copy* of this request's context
    so the profile secret scope stays bound inside it (the plugin's provider
    fetchers resolve API keys through ``get_secret``). The fork's
    ``refresh_quota_cache`` copies context again for its own fetch workers.
    """
    global _REFRESH_THREAD

    with _REFRESH_LOCK:
        running = _REFRESH_THREAD is not None and _REFRESH_THREAD.is_alive()
        if not running:
            ctx = contextvars.copy_context()
            _REFRESH_STATE.update(
                running=True, ok=None, error=None, started_at=time.time(), finished_at=None
            )
            thread = threading.Thread(
                target=ctx.run, args=(_run_refresh,), name="quota-refresh", daemon=True
            )
            _REFRESH_THREAD = thread
            thread.start()
        else:
            thread = _REFRESH_THREAD

    thread.join(_REFRESH_WAIT_S)

    with _REFRESH_LOCK:
        state = dict(_REFRESH_STATE)
    state["joined"] = not thread.is_alive()
    return state
