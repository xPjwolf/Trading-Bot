"""Backup section of the Data health panel: the automatic first backup mirrors data/ into the (fake) OneDrive folder
with no key file inside, the panel shows it, and "back up now" brings it up to date again (copying only what changed).
Run against the fake world (python tests/ui/run_fake.py) - it points OneDrive at <sandbox>/fake_onedrive."""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pathlib import Path
from ui_common import routes, OUT, URL
from playwright.sync_api import sync_playwright
SANDBOX = Path(os.environ.get("FAKE_SANDBOX", "/tmp/trading_fake_world"))
ok = True
def chk(n, c, i=''):
    global ok; ok &= bool(c); print(('PASS ' if c else 'FAIL ') + n, i)
def health(pg):
    return pg.evaluate("fetch('/api/health').then(r => r.json()).then(h => h.backup)")
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.goto(URL); pg.wait_for_timeout(3000)
    t0 = time.time()
    while time.time() - t0 < 120 and not ((health(pg) or {}).get('status') or {}).get('ok'):
        pg.wait_for_timeout(3000)                     # the first automatic backup runs 40s after start in the fake world
    st = health(pg)['status']
    chk('automatic first backup ran', st and st['ok'], st)
    mirror = SANDBOX / 'fake_onedrive' / 'Trading-Bot backups' / 'data'
    names = [str(p.relative_to(mirror)) for p in mirror.rglob('*') if p.is_file()]
    chk('mirror of data/ made in the (fake) OneDrive folder', st['where'] == 'OneDrive' and len(names) > 50, len(names))
    chk('mirror holds candles and order books', any(n.endswith('.parquet') for n in names) and any('orderbook' in n for n in names))
    # files that haven't changed since the backup must match exactly (the young fake world rewrites many files a minute)
    same = [n for n in names if (SANDBOX / 'data' / n).exists() and (SANDBOX / 'data' / n).stat().st_mtime < st['at'] / 1000 - 1]
    chk('copies match the originals', same and all((mirror / n).read_bytes() == (SANDBOX / 'data' / n).read_bytes() for n in same), len(same))
    chk('no key file in the backup (the sandbox has a coinalyze_key.txt)', (SANDBOX / 'coinalyze_key.txt').exists()
        and not any('key' in str(p).lower() for p in (SANDBOX / 'fake_onedrive').rglob('*')))
    pg.click('#status'); pg.wait_for_timeout(1500)
    box = pg.inner_text('#bkbox')
    chk('panel shows the backup and OneDrive copy', 'Backup' in box and 'up to date in OneDrive' in box and 'MB in total' in box, box)
    pg.screenshot(path=str(OUT / 'backup_panel.png'))
    wait = max(0, 61 - (time.time() * 1000 - st['at']) / 1000)
    pg.wait_for_timeout(int(wait * 1000) + 3500)
    chk('"back up now" enabled after a minute', not pg.evaluate("document.getElementById('bkrun').disabled"))
    pg.click('#bkrun'); pg.wait_for_timeout(8000)
    st2 = health(pg)['status']
    chk('"back up now" runs again', st2['at'] > st['at'] and st2['ok'], (st['at'], st2['at']))
    # (in the young fake world almost every file changes within a minute: random candles, the hour being recorded)
    changed = sum(1 for f in (SANDBOX / 'data').rglob('*') if f.is_file() and f.stat().st_mtime >= st['at'] / 1000 - 2
                  and f.name != 'backup_status.json' and not f.name.endswith('.tmp'))
    chk('...copying only files that changed since the last backup', 0 < st2['copied'] <= changed, (st2['copied'], changed))
    hist = SANDBOX / 'fake_onedrive' / 'Trading-Bot backups' / 'history'
    chk('...keeping the previous versions in history/', hist.exists() and any(hist.rglob('*.parquet')))
    chk('panel stays open after clicking it', pg.evaluate("document.getElementById('healthdd').classList.contains('open')"))
    chk('no page errors', not errs, errs[:2])
    b.close()
print('ALL OK' if ok else 'FAILURES')
