"""Synthetic subscription quota fetcher — plugin standalone copy.

GET https://api.synthetic.new/v2/quotas with ``Authorization: Bearer
<SYNTHETIC_API_KEY>``. Live shape (verified 2026-12-15):

    {
      "subscription": {"limit": 500, "requests": 0,
                       "renewsAt": "2026-12-15T19:25:42.069Z"},
      "search": {"hourly": {"limit": 250, "requests": 0,
                            "renewsAt": "2026-12-15T15:25:42.069Z"}},
      "planWeeklyLimit": {"nextRegenAt": "2026-12-15T15:20:03.000Z",
                          "percentRemaining": 92.43,
                          "nextRegenPercent": 2}
    }

Current Synthetic plans meter **weekly credits**: ``planWeeklyLimit`` carries
the share remaining (``percentRemaining``, percentage points). While that
block is present the legacy ``subscription`` request bucket is ignored — it
stayed at ``requests: 0`` across paid calls, so it no longer measures plan
usage (CodexBar documents the same rule). ``nextRegenAt`` / ``nextRegenPercent``
are the next partial regeneration tick, not a full reset, so the Weekly window
carries no ``reset_at``. ``search.hourly`` is the web-search allowance and
resets at ``renewsAt``.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Optional

from .api_keys import get_json, resolve_api_key
from .base import QuotaResult, QuotaWindow, build_unavailable
from .registry import register

_PROVIDER_ID = "synthetic"
_API_URL = "https://api.synthetic.new/v2/quotas"
_REQUEST_TIMEOUT_S = 15.0


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _percent(value: Any) -> Optional[float]:
    number = _number(value)
    if number is None:
        return None
    return max(0.0, min(100.0, number))


def _timestamp(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    except ValueError:
        return None
    return text


def _display_utc(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _window(label: str, source: dict, *, percent_key: Optional[str] = None) -> Optional[QuotaWindow]:
    """Build a used-percent window from a percent field or a requests/limit pair."""
    if percent_key is not None:
        remaining = _percent(source.get(percent_key))
        if remaining is not None:
            return QuotaWindow(label=label, used_percent=100.0 - remaining,
                               reset_at=_timestamp(source.get("renewsAt") or source.get("resetsAt")))
        return None
    limit = _number(source.get("limit"))
    requests = _number(source.get("requests"))
    if limit is None or requests is None or limit <= 0:
        return None
    used = max(0.0, min(100.0, requests / limit * 100.0))
    return QuotaWindow(label=label, used_percent=used,
                       reset_at=_timestamp(source.get("renewsAt") or source.get("resetsAt")))


@register(_PROVIDER_ID)
def fetch_synthetic_quota() -> QuotaResult:
    try:
        secret = resolve_api_key(_PROVIDER_ID)
    except (ImportError, RuntimeError):
        return build_unavailable(_PROVIDER_ID, "no-credentials")
    except Exception:  # noqa: BLE001 - unexpected resolver failure
        return build_unavailable(_PROVIDER_ID, "fetch-error")
    if not secret:
        return build_unavailable(_PROVIDER_ID, "no-credentials")

    try:
        payload, error = get_json(_API_URL, secret, timeout=_REQUEST_TIMEOUT_S)
        if error:
            return build_unavailable(_PROVIDER_ID, error)
        if not isinstance(payload, dict):
            return build_unavailable(_PROVIDER_ID, "parse-pending")
        root = payload.get("data") if isinstance(payload.get("data"), dict) else payload

        windows: list[QuotaWindow] = []
        details: list[str] = []

        weekly = root.get("planWeeklyLimit")
        if isinstance(weekly, dict):
            window = _window("Weekly credits", weekly, percent_key="percentRemaining")
            if window is not None:
                windows.append(window)
                regen_at = _display_utc(_timestamp(weekly.get("nextRegenAt")))
                regen_pct = _number(weekly.get("nextRegenPercent"))
                if regen_at and regen_pct is not None:
                    details.append(f"Next weekly credit regen: +{regen_pct:g}% at {regen_at}")

        search = root.get("search")
        hourly = search.get("hourly") if isinstance(search, dict) else None
        if isinstance(hourly, dict):
            window = _window("Search hourly", hourly)
            if window is not None:
                windows.append(window)

        rolling = root.get("rollingFiveHourLimit")
        if isinstance(rolling, dict) and not windows:
            window = _window("5-hour", rolling, percent_key="percentRemaining" if "percentRemaining" in rolling else None)
            if window is not None:
                windows.append(window)

        if not windows:
            # Legacy plans: the subscription counter is the only quota lane.
            subscription = root.get("subscription")
            if isinstance(subscription, dict):
                window = _window("Requests", subscription)
                if window is not None:
                    windows.append(window)

        if not windows:
            return build_unavailable(_PROVIDER_ID, "parse-pending")
        return QuotaResult(label=_PROVIDER_ID, windows=windows, details=details)
    except Exception:  # noqa: BLE001 - fail-open by contract
        return build_unavailable(_PROVIDER_ID, "fetch-error")
