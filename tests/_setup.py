"""Shared test setup: import the terminal's modules from the repo root, and give the tests their own
practice candles (generated, seeded - the same every run), so tests never depend on your saved data
and run the same on GitHub as on your computer.

First statement: the test guard (tests/_isolation.py). A test file run directly, or started any other way than
through tests/run_all.py in GitHub Actions, stops here (exit 2) before any project code is imported."""
import _isolation; _isolation.ensure_active()  # noqa: E702,I001  (must stay the first statement)
import sys, tempfile
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import backtest as B          # noqa: E402
import fetch_candles as fc    # noqa: E402

M5 = 300_000
TF_MS = {"5m": M5, "15m": 3 * M5, "30m": 6 * M5, "1h": 12 * M5, "4h": 48 * M5, "1d": 288 * M5}


def practice_candles(days=150, start_price=60_000.0, seed=7):
    """BTC-like 5-minute candles: trends, ranges and sharp reversals at random, plus a daily volume cycle."""
    rng = np.random.default_rng(seed)
    n = days * 288
    t0 = 1_700_000_000_000 // (288 * M5) * (288 * M5)
    drift = np.zeros(n); vol = np.zeros(n)
    i = 0
    while i < n:                                   # regimes of 1-6 days
        L = int(rng.integers(288, 288 * 6))
        drift[i:i + L] = rng.choice([-1, 0, 0, 1]) * rng.uniform(0.00002, 0.00012)
        vol[i:i + L] = rng.uniform(0.0008, 0.0022)
        i += L
    hour = (np.arange(n) % 288) / 12
    vol *= 1 + 0.5 * np.exp(-((hour - 14.5) ** 2) / 8)           # busier around the US open
    ret = drift + vol * rng.standard_t(4, n) / np.sqrt(2)
    close = start_price * np.exp(np.cumsum(ret))
    open_ = np.r_[start_price, close[:-1]]
    wick = np.abs(rng.normal(0, 1, n)) * vol * close * 0.6
    high = np.maximum(open_, close) + wick * rng.uniform(0.2, 1, n)
    low = np.minimum(open_, close) - wick * rng.uniform(0.2, 1, n)
    volume = rng.gamma(2.0, 40, n) * (1 + 0.6 * np.exp(-((hour - 14.5) ** 2) / 8))
    return pd.DataFrame({"timestamp": t0 + np.arange(n) * M5, "open": open_, "high": high, "low": low,
                         "close": close, "volume": volume})


def _install():
    tmp = Path(tempfile.mkdtemp(prefix="practice_candles_"))
    base = practice_candles()
    for tf, ms in TF_MS.items():
        df = base if tf == "5m" else fc.resample(base, ms)
        df.to_parquet(tmp / f"coinbase_BTC-USD_{tf}.parquet", index=False)
    B.DATA = tmp


# ---------------------------------------------------------------- synthetic live folder (for live_guard-gated code)
class FakeProbe:
    """Builds live_guard probes that make a throwaway folder count as LIVE: a fake Windows machine identifier, a
    fake fixed NTFS drive, no OneDrive folders and no invoked-path checks. Never reads the real machine identifier,
    registry, OneDrive or any real marker. env: the probe's own environment (the real one is never consulted)."""

    MACHINE = "00000000-1111-2222-3333-synthetic000"

    @staticmethod
    def make(env=None):
        import live_guard as lg

        class Probe(lg.SystemProbe):
            def __init__(self):
                super().__init__()
                self.platform, self.env = "win32", dict(env or {})
            def machine_id(self): return FakeProbe.MACHINE
            def drive_info(self, p): return {"type": "fixed", "subst": False, "known": True, "fs": "NTFS"}
            def onedrive_dirs(self): return []
            def registry_onedrive_folders(self): return []
            def invoked_paths(self): return []
            def longpath(self, p): return str(p)
        return Probe()


def synthetic_live_folder(prefix="synthetic_live_"):
    """A new temp folder holding a LIVE_INSTANCE marker made for it with the fake probe, so
    live_guard.identity(folder, FakeProbe.make()) is LIVE. Raises if the marker can't be made."""
    import os
    import live_guard as lg
    d = Path(os.path.realpath(tempfile.mkdtemp(prefix=prefix)))
    rc = lg.create_marker(d, probe=FakeProbe.make(), confirm=lambda: True, say=lambda *a: None,
                          now_utc="2026-12-10T00:00:00Z")
    if rc != 0 or not lg.identity(d, FakeProbe.make()).live:
        raise RuntimeError("test setup: could not make a synthetic live folder")
    return d


_install()
