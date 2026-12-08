"""
Read-only, fail-open macro & protocol context helpers (DeFiLlama + Polymarket).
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

COIN_QUERY_MAP = {
    "BTC": "Bitcoin",
    "ETH": "Ethereum",
    "SOL": "Solana",
    "ZEC": "Zcash",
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


def get_polymarket_odds(keyword: str, limit: int = 5) -> list[dict[str, Any]] | None:
    """Return active Polymarket event odds matching a macro/crypto keyword."""
    q = urllib.parse.quote(keyword.strip())
    if not q:
        return None
    url = f"https://gamma-api.polymarket.com/markets?closed=false&limit={int(limit)}&_q={q}"
    markets = _fetch_json(url, ttl=1800.0)
    if not isinstance(markets, list):
        return None

    out: list[dict[str, Any]] = []
    for m in markets[:limit]:
        if not isinstance(m, dict):
            continue
        out.append({
            "question": m.get("question"),
            "outcome_prices": m.get("outcomePrices"),
            "volume_usd": m.get("volume"),
            "end_date": m.get("endDate"),
        })
    return out


def get_macro_snapshot(coin: str) -> dict[str, Any]:
    """Return a combined fail-open context dict for a tracked coin."""
    sym = coin.upper().strip()
    query = COIN_QUERY_MAP.get(sym, sym)
    return {
        "coin": sym,
        "chain_tvl": get_chain_tvl(sym),
        "polymarket": get_polymarket_odds(query, limit=3),
    }
