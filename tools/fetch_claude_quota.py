#!/usr/bin/env python3
"""Capture Claude Code status-line limits and return a fresh quota snapshot."""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import urllib.error
import urllib.request


MAX_AGE_SECONDS = 24 * 60 * 60
WINDOWS = {"five_hour": "five_hour", "seven_day": "week"}
# OAuth usage is the primary source: a drained weekly limit stops the very
# Claude sessions whose status lines would refresh the capture, so a pure
# status-line cache freezes at the last pre-drain value (observed 2026-11-09:
# the card kept showing 2% left for hours while the official endpoint already
# reported 100% utilization). Status-line captures remain the 24h fallback for
# environments without stored Claude Code credentials.
OAUTH_MAX_AGE_SECONDS = 10 * 60
OAUTH_WINDOWS = {"five_hour": "five_hour", "seven_day": "week"}
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


class OAuthAuthenticationError(Exception):
    """An authentication failure with a fixed, safe status code."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward the Authorization header.
        return None


USAGE_OPENER = urllib.request.build_opener(NoRedirect())


def state_dir() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return base / "herdr-night-watch"


def state_path() -> Path:
    return state_dir() / "claude-quota.json"


def oauth_state_path() -> Path:
    return state_dir() / "claude-quota-oauth.json"


def valid_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def clean_rate_limits(
    rate_limits: Any, now: float
) -> dict[str, dict[str, int | float]]:
    if not isinstance(rate_limits, dict):
        return {}

    cleaned: dict[str, dict[str, int | float]] = {}
    for source, target in WINDOWS.items():
        window = rate_limits.get(source)
        if not isinstance(window, dict) and target != source:
            window = rate_limits.get(target)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percentage")
        if not valid_number(used) or not 0 <= used <= 100:
            continue

        result: dict[str, int | float] = {"used_percentage": used}
        reset = window.get("resets_at")
        if valid_number(reset):
            if reset <= now:
                continue
            result["resets_at"] = int(reset)
        cleaned[target] = result
    return cleaned


def _store_windows(
    destination: Path, windows: dict[str, dict[str, int | float]], observed_at: float
) -> None:
    """Persist one capture atomically with private permissions."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".claude-quota-", dir=destination.parent
    )
    record: dict[str, Any] = {"captured_at": observed_at, "rate_limits": windows}
    try:
        os.fchmod(file_descriptor, 0o600)
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, destination)
    except BaseException:
        try:
            os.close(file_descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def _read_cached_entry(
    path: Path, now: float
) -> tuple[float, dict[str, dict[str, int | float]]] | None:
    """Return windows valid at capture time, including historical observations."""
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(cached, dict):
        return None
    captured_at = cached.get("captured_at")
    if not valid_number(captured_at) or not 0 <= captured_at <= now:
        return None
    windows = clean_rate_limits(cached.get("rate_limits"), captured_at)
    if not windows:
        return None
    return captured_at, windows


def capture_statusline_payload(payload: Any, now: float | None = None) -> bool:
    if not isinstance(payload, dict) or "rate_limits" not in payload:
        return False
    observed_at = dt.datetime.now(dt.timezone.utc).timestamp() if now is None else now
    windows = clean_rate_limits(payload.get("rate_limits"), observed_at)
    if not windows:
        return False
    _store_windows(state_path(), windows, observed_at)
    return True


def oauth_credentials_path() -> Path:
    return Path.home() / ".claude" / ".credentials.json"


def oauth_access_token(now: float) -> str | None:
    """Return the locally stored Claude Code OAuth token while it is valid."""
    try:
        credentials = json.loads(oauth_credentials_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(credentials, dict):
        return None
    oauth = credentials.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return None
    expires_at = oauth.get("expiresAt")
    if valid_number(expires_at) and expires_at / 1000.0 <= now:
        # Claude Code and quota-axi already coordinate rotation of the shared
        # login. Only inspect presence here. A competing exchange could spend
        # the same rotating refresh token and invalidate the live session.
        refresh_present = any(
            isinstance(oauth.get(key), str) and oauth[key].strip()
            for key in ("refreshToken", "refresh_token")
        )
        raise OAuthAuthenticationError(
            "auth_refresh_required" if refresh_present else "auth_expired"
        )
    token = oauth.get("accessToken")
    return token if isinstance(token, str) and token.strip() else None


def fetch_oauth_windows(now: float) -> dict[str, dict[str, int | float]] | None:
    token = oauth_access_token(now)
    if token is None:
        return None
    request = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "herdr-night-watch/1.0",
        },
    )
    try:
        with USAGE_OPENER.open(request, timeout=4) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as error:
        with error:
            if error.code == 401:
                raise OAuthAuthenticationError("auth_rejected") from None
        return None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    if not isinstance(payload, dict):
        return None

    windows: dict[str, dict[str, int | float]] = {}
    for source, target in OAUTH_WINDOWS.items():
        window = payload.get(source)
        if not isinstance(window, dict):
            continue
        utilization = window.get("utilization")
        if not valid_number(utilization) or not 0.0 <= utilization <= 100.0:
            continue
        entry: dict[str, int | float] = {"used_percentage": utilization}
        resets_at = window.get("resets_at")
        if resets_at is not None:
            epoch: float | None = None
            if isinstance(resets_at, str):
                try:
                    epoch = dt.datetime.fromisoformat(
                        resets_at.replace("Z", "+00:00")
                    ).timestamp()
                except ValueError:
                    epoch = None
            elif valid_number(resets_at):
                epoch = resets_at
            # A reset timestamp in the past describes an already-closed
            # window; reporting its old consumption as current would lie.
            if not valid_number(epoch) or epoch <= now:
                continue
            entry["resets_at"] = int(epoch)
        windows[target] = entry
    return windows or None


def read_quota(now: float | None = None) -> dict[str, Any]:
    """Return current measurements or a status without spendable percentages."""
    current_time = dt.datetime.now(dt.timezone.utc).timestamp() if now is None else now
    cached_oauth = _read_cached_entry(oauth_state_path(), current_time)
    if cached_oauth and current_time - cached_oauth[0] <= OAUTH_MAX_AGE_SECONDS:
        windows = clean_rate_limits(cached_oauth[1], current_time)
        if windows:
            return windows

    auth_status = None
    try:
        windows = fetch_oauth_windows(current_time)
    except OAuthAuthenticationError as error:
        auth_status = str(error)
        windows = None

    if windows is not None:
        try:
            _store_windows(oauth_state_path(), windows, current_time)
        except OSError:
            pass
        return windows

    # Keep one authoritative observation. A newer OAuth capture can supersede
    # an older status line even after the OAuth capture's freshness TTL.
    cached_statusline = _read_cached_entry(state_path(), current_time)
    observations = []
    for cached, max_age in (
        (cached_oauth, OAUTH_MAX_AGE_SECONDS),
        (cached_statusline, MAX_AGE_SECONDS),
    ):
        if cached is not None:
            captured_at, historical_windows = cached
            open_windows = clean_rate_limits(historical_windows, current_time)
            observations.append((captured_at, open_windows, max_age))

    result: dict[str, Any] = {"status": auth_status or "unavailable"}
    if observations:
        captured_at, open_windows, max_age = max(
            observations, key=lambda entry: (bool(entry[1]), entry[0])
        )
        if (
            auth_status is None
            and open_windows
            and current_time - captured_at <= max_age
        ):
            return open_windows
        cache_status = "stale" if open_windows else "expired"
        result["cache_status" if auth_status else "status"] = cache_status
        result["last_observed_at"] = captured_at
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--capture", action="store_true")
    mode.add_argument("--read", action="store_true")
    args = parser.parse_args(argv)

    if args.capture:
        try:
            payload = json.load(sys.stdin)
            capture_statusline_payload(payload)
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            pass
        return 0

    json.dump(read_quota(), sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
