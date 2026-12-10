"""Shared bits for the browser tests: serve the chart libraries locally (no internet needed once cached)."""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import os, subprocess, tarfile
from pathlib import Path
import plotly

HERE = Path(__file__).resolve().parent
CACHE = HERE / ".cache"
OUT = Path(os.environ.get("FAKE_SANDBOX", "/tmp/trading_fake_world")) / "screens"
OUT.mkdir(parents=True, exist_ok=True)
URL = "http://localhost:8765"


def _lwc():
    js = CACHE / "package" / "dist" / "lightweight-charts.standalone.production.js"
    if not js.exists():                     # same version the terminal loads
        CACHE.mkdir(exist_ok=True)
        subprocess.run(["npm", "pack", "lightweight-charts@4.2.3"], cwd=CACHE, check=True, capture_output=True)
        with tarfile.open(next(CACHE.glob("lightweight-charts-*.tgz"))) as t:
            t.extractall(CACHE)
    return js.read_text()


LW = _lwc()
PJ = (Path(plotly.__file__).parent / "package_data" / "plotly.min.js").read_text()


def routes(pg):
    pg.route('**/lightweight-charts*', lambda r: r.fulfill(body=LW, content_type='application/javascript'))
    pg.route('**/plotly.min.js', lambda r: r.fulfill(body=PJ, content_type='application/javascript'))
    pg.route('**/fonts.g*/**', lambda r: r.fulfill(body='', content_type='text/css'))
