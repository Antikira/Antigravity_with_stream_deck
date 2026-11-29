"""Quota and rate limit reader for Antigravity.

Calculates token usage and estimated rate limit consumption for:
- 5-hour limit
- Weekly limit (7 days)
preferring the running Antigravity Language Server HTTP API (zero subprocesses)
and falling back to Antigravity's agy CLI when no active hub is reachable.
"""

from __future__ import annotations

import ctypes
import functools
import http.client
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

_LS_QUOTA_PATH = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
_LS_REQUEST_TIMEOUT_SECONDS = 3.0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_LS_EXE_NAME_TOKENS = ("language_server", "antigravity", "agy")


def _format_tokens(num: int) -> str:
    """Format token count in human-readable format (e.g., 950K, 1.2M)."""
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M"
    if num >= 1_000:
        return f"{num / 1_000:.0f}K"
    return str(num)


def _format_duration(seconds: int) -> str:
    """Format seconds into human-readable duration (e.g. 2h15m, 45m)."""
    if seconds <= 0:
        return "即時"
    hrs = seconds // 3600
    mins = (seconds % 3600) // 60
    if hrs > 0:
        return f"{hrs}h{mins}m"
    return f"{mins}m"


def _parse_iso_datetime(dt_str: str) -> datetime | None:
    """Safely parse ISO timestamp with possible high-precision sub-seconds."""
    try:
        clean = dt_str.replace("Z", "+00:00")
        if "." in clean:
            parts = clean.split(".")
            sec = parts[0]
            after = parts[1]
            if "+" in after:
                sub, tz = after.split("+", 1)
                tz = "+" + tz
            elif "-" in after:
                sub, tz = after.split("-", 1)
                tz = "-" + tz
            else:
                sub = after
                tz = "+00:00"
            clean = f"{sec}.{sub[:6]}{tz}"
        return datetime.fromisoformat(clean)
    except Exception:
        return None


@dataclass
class QuotaInfo:
    """Represents quota consumption for a specific time window."""

    window_name: str  # "5H", "7D"
    label: str  # "5H", "週間"
    model_group: str  # "Gemini", "GPT/Claude", or "Argon"
    remaining_percent: float
    used_tokens: int | None = None
    limit_tokens: int | None = None
    remaining_tokens: int | None = None
    oldest_token_time: datetime | None = None
    reset_in_seconds: int = 0

    @property
    def used_percent(self) -> float:
        return 100.0 - self.remaining_percent

    @property
    def display_percent_str(self) -> str:
        """Formatted percentage string."""
        pct = min(100.0, max(0.0, self.remaining_percent))
        return f"残{pct:.0f}%"

    @property
    def key_title(self) -> str:
        """Formatted title for Stream Deck key."""
        if "Argon" in self.model_group:
            model_short = "Argon"
        elif "GPT" in self.model_group or "Claude" in self.model_group:
            model_short = "GPT"
        else:
            model_short = "Gemini"
        line1 = f"{model_short} {self.label}"
        line2 = self.display_percent_str

        if self.oldest_token_time:
            local_dt = self.oldest_token_time.astimezone()
            line3 = local_dt.strftime("%m/%d %H:%M")
        else:
            line3 = "N/A"

        return f"{line1}\n{line2}\n{line3}"

    @property
    def status_level(self) -> str:
        """Return warning level ('normal', 'warning', 'critical')."""
        if self.used_percent >= 90.0:
            return "critical"
        elif self.used_percent >= 75.0:
            return "warning"
        return "normal"


def _classify_quota_bucket(
    group_name: str,
    limit_name: str,
    bucket_id: str = "",
    window: str = "",
) -> tuple[str, str, str, str] | None:
    """Map model group and window metadata to (key, window_name, label, model_group)."""
    group_lower = group_name.lower()
    limit_lower = limit_name.lower()
    bucket_lower = bucket_id.lower()
    window_lower = window.strip().lower()

    is_argon = "argon" in group_lower or "argon" in limit_lower or "argon" in bucket_lower
    is_gemini = ("gemini" in group_lower or bucket_lower.startswith("gemini")) and not is_argon

    if is_argon:
        model_group = "Argon"
        prefix = "argon"
    elif is_gemini:
        model_group = "Gemini"
        prefix = "gemini"
    else:
        model_group = "GPT/Claude"
        prefix = "gpt"

    if window_lower == "5h" or "five hour" in limit_lower or bucket_lower.endswith("-5h"):
        return f"{prefix}_5h", "5H", "5H", model_group
    if window_lower == "weekly" or "weekly" in limit_lower or bucket_lower.endswith("-weekly"):
        return f"{prefix}_weekly", "7D", "週間", model_group
    return None


def _build_quota_info(
    window_name: str,
    label: str,
    model_group: str,
    remaining_percent: float,
    reset_time: datetime | None,
    now: datetime,
) -> QuotaInfo:
    """Construct a QuotaInfo with normalized reset countdown."""
    reset_in_seconds = max(0, int((reset_time - now).total_seconds())) if reset_time else 0
    return QuotaInfo(
        window_name=window_name,
        label=label,
        model_group=model_group,
        remaining_percent=remaining_percent,
        oldest_token_time=reset_time,
        reset_in_seconds=reset_in_seconds,
    )


@functools.lru_cache(maxsize=1)
def _get_win32_kernel32() -> Any | None:
    """Return a private kernel32 WinDLL instance with explicit 64-bit HANDLE signatures."""
    if sys.platform != "win32" or not hasattr(ctypes, "WinDLL"):
        return None

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _is_hub_process_alive(pid: int) -> bool:
    """Return True if pid refers to a live language server process."""
    if pid <= 0:
        return False

    if sys.platform == "win32":
        kernel32 = _get_win32_kernel32()
        if kernel32 is not None:
            from ctypes import wintypes

            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if (
                    not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                    or exit_code.value != _STILL_ACTIVE
                ):
                    return False

                # Reject recycled PIDs or unreadable image names (fail closed).
                buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(len(buf))
                if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    return False
                exe_name = Path(buf.value).name.lower()
                if not any(tok in exe_name for tok in _LS_EXE_NAME_TOKENS):
                    return False
                return True
            finally:
                kernel32.CloseHandle(handle)

    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


class QuotaReader:
    """Reads quota consumption via Language Server HTTP API with agy CLI fallback."""

    DEFAULT_TTL_SECONDS = 120.0

    def __init__(
        self,
        base_dir: Path | str | None = None,
        cache_ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ) -> None:
        if base_dir is None:
            user_profile = os.environ.get("USERPROFILE", os.path.expanduser("~"))
            self.base_dir = Path(user_profile) / ".gemini" / "antigravity"
        else:
            self.base_dir = Path(base_dir)

        self.brain_dir = self.base_dir / "brain"
        self.daemon_dir = self.base_dir / "daemon"
        self.cache_ttl_seconds = cache_ttl_seconds
        self._cached_stats: dict[str, QuotaInfo] = {}
        self._last_fetch_time: float = 0.0
        self._is_fetching = False
        self._lock = threading.Lock()

    @property
    def is_cache_valid(self) -> bool:
        """Check if cached quota stats are still valid within TTL."""
        if not self._cached_stats:
            return False
        return (time.time() - self._last_fetch_time) < self.cache_ttl_seconds

    def get_cached_stats(self) -> dict[str, QuotaInfo]:
        """Return cached quota stats immediately without running any subprocess."""
        with self._lock:
            return dict(self._cached_stats)

    def get_quota_stats(self, force: bool = False) -> dict[str, QuotaInfo]:
        """Calculate quota statistics using Language Server API or agy fallback."""
        if not force and self.is_cache_valid:
            return self.get_cached_stats()

        stats = self._fetch_usage_sync()
        if stats:
            with self._lock:
                self._cached_stats = stats
                self._last_fetch_time = time.time()
            return stats

        return self.get_cached_stats()

    def fetch_in_background(
        self,
        callback: Callable[[dict[str, QuotaInfo]], None] | None = None,
        force: bool = False,
    ) -> None:
        """Fetch quota stats in a background thread and invoke callback upon completion."""
        if not force and self.is_cache_valid:
            if callback:
                callback(self.get_cached_stats())
            return

        with self._lock:
            if self._is_fetching:
                return
            self._is_fetching = True

        def _worker() -> None:
            try:
                stats = self._fetch_usage_sync()
                if stats:
                    with self._lock:
                        self._cached_stats = stats
                        self._last_fetch_time = time.time()
                current = self.get_cached_stats()
                if callback:
                    try:
                        callback(current)
                    except Exception as cb_err:
                        logger.debug("Error in quota callback: %s", cb_err)
            finally:
                with self._lock:
                    self._is_fetching = False

        thread = threading.Thread(target=_worker, daemon=True, name="QuotaFetchThread")
        thread.start()

    def _iter_active_hub_endpoints(self) -> list[tuple[int, str]]:
        """Discover live Antigravity Language Server HTTP endpoints from daemon hub files."""
        if not self.daemon_dir.is_dir():
            return []

        candidates: list[tuple[float, Path]] = []
        for hub_file in self.daemon_dir.glob("hub_*.json"):
            try:
                candidates.append((hub_file.stat().st_mtime, hub_file))
            except OSError:
                continue

        candidates.sort(key=lambda item: item[0], reverse=True)
        endpoints: list[tuple[int, str]] = []
        for _, hub_file in candidates:
            try:
                data = json.loads(hub_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue

            pid = data.get("pid")
            if pid is not None and (
                not isinstance(pid, int) or isinstance(pid, bool) or not _is_hub_process_alive(pid)
            ):
                continue

            http_port = data.get("httpPort")
            csrf_token = data.get("csrfToken")
            if (
                not isinstance(http_port, int)
                or isinstance(http_port, bool)
                or not (1 <= http_port <= 65535)
                or not isinstance(csrf_token, str)
                or not csrf_token
            ):
                continue

            endpoints.append((http_port, csrf_token))
        return endpoints

    def _query_language_server_quota(
        self, http_port: int, csrf_token: str
    ) -> dict[str, Any] | None:
        """Query RetrieveUserQuotaSummary on a running Antigravity Language Server."""
        url = f"http://127.0.0.1:{http_port}{_LS_QUOTA_PATH}"
        req = urllib.request.Request(
            url,
            data=b'{"forceRefresh": true}',
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-codeium-csrf-token": csrf_token,
            },
            method="POST",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=_LS_REQUEST_TIMEOUT_SECONDS) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    return None
                payload = json.loads(resp.read().decode("utf-8"))
                return payload if isinstance(payload, dict) else None
        except (
            OSError,
            urllib.error.URLError,
            http.client.HTTPException,
            json.JSONDecodeError,
            ValueError,
        ) as e:
            logger.debug("Language server quota query failed on port %d: %s", http_port, e)
            return None

    def _parse_quota_summary_response(
        self, payload: dict[str, Any], now: datetime
    ) -> dict[str, QuotaInfo]:
        """Parse RetrieveUserQuotaSummary JSON response into QuotaInfo objects."""
        summary = payload.get("response") or payload.get("summary") or payload
        if not isinstance(summary, dict):
            return {}

        stats: dict[str, QuotaInfo] = {}
        groups = summary.get("groups")
        if isinstance(groups, list):
            for group in groups:
                if not isinstance(group, dict):
                    continue
                group_name = str(group.get("displayName") or "")
                buckets = group.get("buckets")
                if not isinstance(buckets, list):
                    continue
                self._collect_summary_buckets(stats, buckets, group_name, now)

        top_buckets = summary.get("buckets")
        if isinstance(top_buckets, list):
            self._collect_summary_buckets(stats, top_buckets, "", now, overwrite=False)

        return stats

    def _collect_summary_buckets(
        self,
        stats: dict[str, QuotaInfo],
        buckets: list[Any],
        group_name: str,
        now: datetime,
        overwrite: bool = True,
    ) -> None:
        """Parse a list of summary bucket dicts into stats."""
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bucket_id = str(bucket.get("bucketId") or "")
            bucket_name = str(bucket.get("displayName") or "")
            window = str(bucket.get("window") or "")
            classified = _classify_quota_bucket(
                group_name=group_name,
                limit_name=bucket_name,
                bucket_id=bucket_id,
                window=window,
            )
            if not classified:
                continue

            key, window_name, label, model_group = classified
            if not overwrite and key in stats:
                continue

            # Proto3 JSON omits remainingFraction when 0.0.
            raw_fraction = bucket.get("remainingFraction", 0.0)
            try:
                remaining_percent = min(100.0, max(0.0, float(raw_fraction) * 100.0))
            except (TypeError, ValueError):
                remaining_percent = 0.0

            reset_time_str = bucket.get("resetTime")
            reset_time = (
                _parse_iso_datetime(str(reset_time_str))
                if isinstance(reset_time_str, str) and reset_time_str.strip()
                else None
            )
            stats[key] = _build_quota_info(
                window_name=window_name,
                label=label,
                model_group=model_group,
                remaining_percent=remaining_percent,
                reset_time=reset_time,
                now=now,
            )

    def _fetch_usage_from_language_server(self) -> dict[str, QuotaInfo]:
        """Try fetching quota stats from a running Antigravity Language Server."""
        for http_port, csrf_token in self._iter_active_hub_endpoints():
            payload = self._query_language_server_quota(http_port, csrf_token)
            if not payload:
                continue
            stats = self._parse_quota_summary_response(payload, datetime.now(timezone.utc))
            if stats:
                return stats
        return {}

    def _run_agy_command(self) -> str | None:
        """Execute the agy command and return its stdout."""
        try:
            kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                if hasattr(subprocess, "STARTUPINFO"):
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
                    startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
                    kwargs["startupinfo"] = startupinfo

            agy_executable = shutil.which("agy") or "agy"
            # Suppress agy CLI's detached background auto-updater (--bg-updater);
            # agy.EXE strictly checks os.Getenv("AGY_CLI_DISABLE_AUTO_UPDATE") == "true".
            env = os.environ.copy()
            env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
            result = subprocess.run(
                [agy_executable, "-p", "/usage"],
                capture_output=True,
                text=True,
                check=True,
                timeout=15.0,
                stdin=subprocess.DEVNULL,
                env=env,
                **kwargs,
            )
            return result.stdout
        except Exception as e:
            logger.debug("Failed running agy -p /usage: %s", e)
            return None

    def _parse_usage_output(self, output: str, now: datetime) -> dict[str, QuotaInfo]:
        """Parse the output of the agy command into QuotaInfo objects."""
        stats: dict[str, QuotaInfo] = {}
        for line in output.strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 4:
                continue

            model_group_raw = parts[0].strip()
            limit_type = parts[1].strip()
            rem_pct_str = parts[2].strip().rstrip("%")
            reset_time_str = parts[3].strip()

            classified = _classify_quota_bucket(
                group_name=model_group_raw,
                limit_name=limit_type,
            )
            if not classified:
                continue

            try:
                remaining_percent = float(rem_pct_str)
            except ValueError:
                remaining_percent = 0.0

            key, window_name, label, model_group = classified
            reset_time = _parse_iso_datetime(reset_time_str)
            stats[key] = _build_quota_info(
                window_name=window_name,
                label=label,
                model_group=model_group,
                remaining_percent=remaining_percent,
                reset_time=reset_time,
                now=now,
            )
        return stats

    def _fetch_usage_sync(self) -> dict[str, QuotaInfo]:
        """Fetch quota stats via Language Server HTTP API, falling back to agy CLI."""
        stats = self._fetch_usage_from_language_server()
        if stats:
            return stats

        output = self._run_agy_command()
        if not output:
            return {}

        now = datetime.now(timezone.utc)
        return self._parse_usage_output(output, now)
