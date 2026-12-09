"""Phone view: a VIEW-ONLY copy of the terminal for your phone.

The terminal starts a second little web server (port 8766, this PC only) that can only SHOW things:
  /           the phone page: prices, a chart, and every bot's open trades with live P&L
  /terminal   the full terminal page (its buttons do nothing here)
  /journal    the trade journal
It answers only the "read" addresses in READ_ONLY_PATHS. Every button action (pause/reset a bot, save a key,
run a data check or backup) is refused, and it collects or saves nothing new: it just shows what the terminal
already has in memory. To open it from your phone, see PHONE.md (Tailscale: private to your own devices).
"""

PORT = 8766

# what the phone server may answer (everything else = 404; any POST = 403)
READ_ONLY_PATHS = frozenset({
    "/api/candles", "/api/summary", "/api/coins", "/api/health", "/api/open", "/api/bots",
    "/journal", "/api/journal", "/api/trade", "/weekly",
    "/api/liq", "/api/funding", "/api/futvol", "/api/oi", "/api/levels", "/api/heatmap",
})

PHONE_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f1216">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>Terminal (phone)</title>
<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.2.3/dist/lightweight-charts.standalone.production.js"></script>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0f1216;color:#d8dde3;font:14px -apple-system,system-ui,Segoe UI,Roboto,sans-serif;
  padding:10px 10px calc(16px + env(safe-area-inset-bottom))}
a{color:#7fb2ff}
.top{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}
.top h1{font-size:16px;margin:0}
.ro{font-size:11px;color:#8b95a1;border:1px solid #2a313a;border-radius:10px;padding:1px 7px;margin-left:6px}
#upd{font-size:11px;color:#8b95a1;text-align:right}
#upd.bad{color:#ff9b70}
.coins{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin-bottom:8px}
.coin{background:#161b21;border:1px solid #232a32;border-radius:8px;padding:6px 4px;text-align:center;cursor:pointer}
.coin.on{border-color:#4d8dff;background:#18233a}
.coin b{display:block;font-size:13px}
.coin span{display:block;font-size:12px;font-variant-numeric:tabular-nums}
.coin i{display:block;font-style:normal;font-size:11px}
.up{color:#3ecf8e}.dn{color:#ff6b6b}.mut{color:#8b95a1}
.tfs{display:flex;gap:6px;margin-bottom:6px}
.tfs button{flex:1;background:#161b21;color:#c6ccd3;border:1px solid #232a32;border-radius:6px;padding:6px 0;font:inherit;font-size:13px}
.tfs button.on{border-color:#4d8dff;color:#fff}
#chart{height:300px;border:1px solid #232a32;border-radius:8px;overflow:hidden;position:relative}
#chartmsg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#8b95a1;pointer-events:none}
h2{font-size:14px;margin:14px 0 6px;display:flex;justify-content:space-between;align-items:baseline}
h2 small{font-weight:normal;font-size:12px}
.bot{background:#161b21;border:1px solid #232a32;border-radius:8px;margin-bottom:8px;padding:8px}
.bot .hd{display:flex;justify-content:space-between;align-items:baseline;gap:6px}
.bot .hd b{font-size:14px}
.bot .hd .st{font-size:11px;color:#8b95a1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:45%}
.kp{display:grid;grid-template-columns:repeat(3,1fr);gap:4px;margin:6px 0 2px;font-size:12px}
.kp div{background:#11161b;border-radius:5px;padding:3px 5px}
.kp i{display:block;font-style:normal;font-size:10px;color:#8b95a1;text-transform:uppercase}
.kp b{font-variant-numeric:tabular-nums}
.tr{border-top:1px solid #232a32;margin-top:6px;padding-top:6px;cursor:pointer}
.tr .l1{display:flex;justify-content:space-between;font-weight:600}
.tr .l2{display:flex;justify-content:space-between;font-size:12px;color:#aab3bd;margin-top:2px;font-variant-numeric:tabular-nums}
.side{font-size:11px;border-radius:4px;padding:0 5px;margin-left:4px}
.side.long{background:#123c2a;color:#3ecf8e}.side.short{background:#3c1717;color:#ff6b6b}
.none{font-size:12px;color:#8b95a1;margin-top:4px}
.off{opacity:.6}
.links{display:flex;gap:14px;justify-content:center;margin-top:14px;font-size:13px}
</style></head><body>
<div class="top"><h1>Terminal<span class="ro">view only</span></h1><div id="upd">loading…</div></div>
<div class="coins" id="coins"></div>
<div class="tfs" id="tfs"></div>
<div id="chart"><div id="chartmsg">loading chart…</div></div>
<h2>Open trades <small id="opensum" class="mut"></small></h2>
<div id="bots"></div>
<div class="links"><a href="/terminal">Full terminal</a><a href="/journal">Journal</a></div>
<script>
const TFS = ['5m', '15m', '1h', '4h'];
const TFMS = {'5m': 3e5, '15m': 9e5, '1h': 36e5, '4h': 144e5};
let coin = localStorage.getItem('ph_coin') || 'BTC', tf = localStorage.getItem('ph_tf') || '15m';
let coinsData = [], botsData = {}, lastOk = 0, candles = [], candleKey = '', lines = [];
const $ = id => document.getElementById(id);
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const dec = c => { const x = coinsData.find(o => o.coin === c); return x ? x.decimals : 2; };
const px = (v, c) => v == null ? '–' : Number(v).toLocaleString(undefined, {minimumFractionDigits: dec(c), maximumFractionDigits: dec(c)});
const usd = v => (v < 0 ? '-$' : '+$') + Math.abs(v).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
const cls = v => v > 0 ? 'up' : v < 0 ? 'dn' : 'mut';
function age(ms) { const m = Math.max(0, Math.round((Date.now() - ms) / 6e4)); return m < 60 ? m + 'm' : m < 1440 ? Math.floor(m / 60) + 'h ' + (m % 60) + 'm' : Math.floor(m / 1440) + 'd ' + Math.floor(m % 1440 / 60) + 'h'; }

const chart = LightweightCharts.createChart($('chart'), {
  layout: {background: {color: '#0f1216'}, textColor: '#aab3bd', fontSize: 11},
  grid: {vertLines: {color: '#1a2027'}, horzLines: {color: '#1a2027'}},
  timeScale: {timeVisible: true, secondsVisible: false, borderColor: '#232a32'},
  rightPriceScale: {borderColor: '#232a32'}, crosshair: {mode: 0},
  handleScroll: {vertTouchDrag: false}, localization: {timeFormatter: t => new Date(t * 1000).toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'})},
});
const series = chart.addCandlestickSeries({upColor: '#3ecf8e', downColor: '#ff6b6b', borderVisible: false, wickUpColor: '#3ecf8e', wickDownColor: '#ff6b6b'});
new ResizeObserver(() => chart.applyOptions({width: $('chart').clientWidth, height: $('chart').clientHeight})).observe($('chart'));

function renderTfs() {
  $('tfs').innerHTML = TFS.map(t => `<button data-tf="${t}" class="${t === tf ? 'on' : ''}">${t}</button>`).join('');
  $('tfs').querySelectorAll('button').forEach(b => b.onclick = () => { tf = b.dataset.tf; localStorage.setItem('ph_tf', tf); renderTfs(); loadCandles(true); });
}
function pickCoin(c) { if (c === coin) return; coin = c; localStorage.setItem('ph_coin', c); renderCoins(); loadCandles(true); drawLines(); }
function renderCoins() {
  $('coins').innerHTML = coinsData.map(c => `<div class="coin ${c.coin === coin ? 'on' : ''}" data-c="${c.coin}"><b>${c.coin}</b>
    <span>${c.price == null ? '–' : px(c.price, c.coin)}</span>
    <i class="${cls(c.change24h)}">${c.change24h == null ? '' : (c.change24h >= 0 ? '+' : '') + c.change24h.toFixed(2) + '%'}${c.open_trades ? ' · ' + c.open_trades + ' open' : ''}</i></div>`).join('');
  $('coins').querySelectorAll('.coin').forEach(d => d.onclick = () => pickCoin(d.dataset.c));
}

async function getJSON(u) { const r = await fetch(u, {cache: 'no-store'}); if (!r.ok) throw new Error(r.status); return r.json(); }

async function loadCandles(fresh) {
  const key = coin + '|' + tf;
  if (fresh || key !== candleKey) { candles = []; candleKey = key; series.setData([]); $('chartmsg').textContent = 'loading chart…'; $('chartmsg').style.display = 'flex'; }
  const since = candles.length ? candles[candles.length - 1].time * 1000 : null;
  try {
    const rows = await getJSON(`/api/candles?coin=${coin}&tf=${tf}&tail=${since ? 50 : 400}` + (since ? `&since=${since}` : ''));
    if (key !== candleKey) return;                       // switched while loading
    const add = rows.map(r => ({time: Math.floor(r[0] / 1000), open: r[1], high: r[2], low: r[3], close: r[4]}));
    if (!since) {
      candles = add; series.setData(candles);
      series.applyOptions({priceFormat: {type: 'price', precision: dec(coin), minMove: Math.pow(10, -dec(coin))}});
      chart.timeScale().fitContent();
    } else {
      for (const c of add) { if (candles.length && c.time === candles[candles.length - 1].time) candles[candles.length - 1] = c; else if (!candles.length || c.time > candles[candles.length - 1].time) candles.push(c); series.update(c); }
    }
    $('chartmsg').style.display = candles.length ? 'none' : 'flex';
    if (!candles.length) $('chartmsg').textContent = 'no candles yet for ' + coin;
  } catch (e) { if (!candles.length) $('chartmsg').textContent = "can't reach the terminal"; }
}

function drawLines() {
  lines.forEach(l => series.removePriceLine(l)); lines = [];
  for (const b of Object.values(botsData)) for (const p of b.open || []) {
    if (p.coin !== coin) continue;
    const nm = b.name.includes('+') ? b.name.split('+').pop().trim() : b.name;
    lines.push(series.createPriceLine({price: p.entry, color: '#8b95a1', lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: nm + ' entry'}));
    if (p.stop != null) lines.push(series.createPriceLine({price: p.stop, color: '#ff6b6b', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: nm + ' stop'}));
    if (p.target != null) lines.push(series.createPriceLine({price: p.target, color: '#3ecf8e', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: nm + ' target'}));
  }
}

function renderBots() {
  const bots = Object.values(botsData);
  let n = 0, u = 0, nb = 0;
  bots.forEach(b => { const o = b.open || []; n += o.length; if (o.length) nb++; o.forEach(p => u += p.unrealized || 0); });
  $('opensum').innerHTML = n ? `${n} open · ${nb} bot${nb === 1 ? '' : 's'} · <span class="${cls(u)}">${usd(u)}</span>` : 'none right now';
  // bots with open trades first, then the rest (each keeps the terminal's order)
  const order = bots.filter(b => (b.open || []).length).concat(bots.filter(b => !(b.open || []).length));
  $('bots').innerHTML = order.map(b => {
    const o = (b.open || []).slice().sort((a, c) => c.entry_time - a.entry_time);
    const op = o.reduce((s, p) => s + (p.unrealized || 0), 0);
    const ret = ((b.equity + op) / b.start - 1) * 100;
    const trades = o.map(p => {
      const r = p.unrealized_r || 0;
      return `<div class="tr" data-c="${esc(p.coin)}">
        <div class="l1"><span>${esc(p.coin)}<span class="side ${p.side}">${p.side === 'long' ? 'LONG' : 'SHORT'}</span> <span class="mut" style="font-weight:normal;font-size:12px">${esc(p.setup || '')}</span></span>
          <span class="${cls(p.unrealized)}">${usd(p.unrealized || 0)} <small>(${r >= 0 ? '+' : ''}${r.toFixed(2)}R)</small></span></div>
        <div class="l2"><span>in ${px(p.entry, p.coin)} → now ${px(p.price, p.coin)}</span><span>${age(p.entry_time)}</span></div>
        <div class="l2"><span class="dn">stop ${px(p.stop, p.coin)}</span><span class="up">target ${px(p.target, p.coin)}</span></div></div>`;
    }).join('');
    return `<div class="bot ${b.enabled ? '' : 'off'}" data-k="${esc(b.key)}">
      <div class="hd"><b>${esc(b.name)}</b><span class="st">${b.enabled ? esc(b.status || '') : 'paused'}</span></div>
      <div class="kp"><div><i>account</i><b>$${Math.round(b.equity + op).toLocaleString()}</b> <small class="${cls(ret)}">${ret >= 0 ? '+' : ''}${ret.toFixed(1)}%</small></div>
        <div><i>open P&amp;L</i><b class="${cls(op)}">${o.length ? usd(op) : '–'}</b></div>
        <div><i>today</i><b class="${cls(b.pnl_today)}">${usd(b.pnl_today || 0)}</b></div></div>
      ${trades || '<div class="none">No open trades</div>'}</div>`;
  }).join('');
  $('bots').querySelectorAll('.tr').forEach(d => d.onclick = () => { pickCoin(d.dataset.c); window.scrollTo({top: 0, behavior: 'smooth'}); });
}

let busy = false;
async function refresh() {
  if (busy) return; busy = true;
  try {
    const [cs, bs] = await Promise.all([getJSON('/api/coins'), getJSON(`/api/bots?coin=${coin}&bot=-`)]);
    coinsData = cs; botsData = bs; lastOk = Date.now();
    renderCoins(); renderBots(); drawLines();
    $('upd').className = ''; $('upd').textContent = 'updated ' + new Date().toLocaleTimeString([], {hour: 'numeric', minute: '2-digit', second: '2-digit'});
  } catch (e) {
    $('upd').className = 'bad';
    $('upd').textContent = lastOk ? "can't reach terminal · data from " + new Date(lastOk).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}) : "can't reach terminal";
  } finally { busy = false; }
}

renderTfs();
refresh().then(() => loadCandles(true));
setInterval(refresh, 5000);
setInterval(() => loadCandles(false), 10000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(); loadCandles(false); } });
</script></body></html>
"""
