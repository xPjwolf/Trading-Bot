"""
Read-only, fail-open macro & protocol context helpers (DeFiLlama).
Isolated from terminal.py and live strategy loops; safe for offline journal
analysis and OpenIndex summaries.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, Any]] = {}
_COOLDOWN_UNTIL: dict[str, float] = {}

DEFAULT_TIMEOUT = 4.0
DEFAULT_TTL = 3600.0       # 1 hour cache for slow macro/TVL data
ERROR_COOLDOWN = 300.0     # 5 min backoff per host after any error
USER_AGENT = "TradingBot-MacroContext/1.0"

CHAIN_MAP = {
    "ETH": "Ethereum",
    "SOL": "Solana",
}

def _fetch_json(url: str, ttl: float = DEFAULT_TTL, timeout: float = DEFAULT_TIMEOUT) -> Any | None:
    now = time.monotonic()
    host = urllib.parse.urlsplit(url).netloc

    with _LOCK:
        cached = _CACHE.get(url)
        if cached and cached[0] > now:
            return cached[1]
        if _COOLDOWN_UNTIL.get(host, 0.0) > now:
            return cached[1] if cached else None

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise urllib.error.HTTPError(url, resp.status, "non-200", resp.headers, None)
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        with _LOCK:
            _COOLDOWN_UNTIL[host] = time.monotonic() + ERROR_COOLDOWN
            return _CACHE[url][1] if url in _CACHE else None

    with _LOCK:
        _CACHE[url] = (time.monotonic() + ttl, data)
    return data


def get_chain_tvl(coin: str) -> dict[str, Any] | None:
    """Return current DeFiLlama TVL snapshot for supported chains (ETH, SOL)."""
    chain_name = CHAIN_MAP.get(coin.upper())
    if not chain_name:
        return None
    chains = _fetch_json("https://api.llama.fi/v2/chains", ttl=3600.0)
    if not isinstance(chains, list):
        return None
    for entry in chains:
        if isinstance(entry, dict) and entry.get("name", "").lower() == chain_name.lower():
            return {
                "chain": entry.get("name"),
                "tvl_usd": entry.get("tvl"),
                "token_symbol": entry.get("tokenSymbol"),
            }
    return None


def get_macro_snapshot(coin: str) -> dict[str, Any]:
    """Return a combined fail-open context dict for a tracked coin."""
    sym = coin.upper().strip()
    return {
        "coin": sym,
        "chain_tvl": get_chain_tvl(sym),
    }
