"""Backup section of the Data health panel: the automatic first backup lands in backups/ and the (fake) OneDrive
folder with no key file inside, the panel shows it, and "back up now" makes a new one.
Run against the fake world (python tests/ui/run_fake.py) - it points OneDrive at <sandbox>/fake_onedrive."""
import sys, os, time, zipfile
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
    z = SANDBOX / 'backups' / st['file']
    cz = SANDBOX / 'fake_onedrive' / 'Trading-Bot backups' / st['file']
    chk('zip saved in backups/', z.exists())
    chk('copy saved in the (fake) OneDrive folder', cz.exists() and cz.read_bytes() == z.read_bytes())
    names = zipfile.ZipFile(z).namelist()
    chk('zip holds candles and order books', any(n.endswith('.parquet') for n in names) and any('orderbook' in n for n in names), len(names))
    chk('no key file in the zip (the sandbox has a coinalyze_key.txt)', (SANDBOX / 'coinalyze_key.txt').exists()
        and not any('key' in n.lower() for n in names))
    pg.click('#status'); pg.wait_for_timeout(1500)
    box = pg.inner_text('#bkbox')
    chk('panel shows the backup and OneDrive copy', 'Backup' in box and 'copied to OneDrive' in box and 'MB' in box, box)
    pg.screenshot(path=str(OUT / 'backup_panel.png'))
    wait = max(0, 61 - (time.time() * 1000 - st['at']) / 1000)
    pg.wait_for_timeout(int(wait * 1000) + 3500)
    chk('"back up now" enabled after a minute', not pg.evaluate("document.getElementById('bkrun').disabled"))
    pg.click('#bkrun'); pg.wait_for_timeout(8000)
    st2 = health(pg)['status']
    chk('"back up now" makes a new backup', st2['at'] > st['at'] and st2['ok'], (st['at'], st2['at']))
    chk('panel stays open after clicking it', pg.evaluate("document.getElementById('healthdd').classList.contains('open')"))
    chk('no page errors', not errs, errs[:2])
    b.close()
print('ALL OK' if ok else 'FAILURES')
