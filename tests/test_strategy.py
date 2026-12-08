import sys; import _setup
import numpy as np, pandas as pd, strategy as S
M5=300_000; H=3_600_000
def resample(df, ms):
    g=df.groupby(df.timestamp//ms*ms)
    return pd.DataFrame({'timestamp':g.timestamp.first()//ms*ms,'open':g.open.first(),'high':g.high.max(),'low':g.low.min(),'close':g.close.last(),'volume':g.volume.sum()}).reset_index(drop=True)
def frame(rows):
    return pd.DataFrame(rows, columns=['timestamp','open','high','low','close','volume'])
results=[]
def check(name, cond, info=''):
    results.append(cond); print(('PASS ' if cond else 'FAIL ')+name, info)

# ---------------- Setup B: sweep of the Asia high, short ----------------
day=1_796_515_200_000 - (1_796_515_200_000 % 86_400_000)   # a UTC midnight
def sweep_case(rsi_hot=True, delta=-50.0, wall=True, thin_above=True, wick_through=False):
    rows=[]; t=day; p=90000.0
    # Asia (00:00-08:00): drift, top at 90,400 around 05:00
    for k in range(96):
        o=p; p = 90000+400*np.sin(k/96*np.pi); rows.append([t,o,max(o,p)+5,min(o,p)-5,p,10]); t+=M5
    # 08:00-08:55: rally toward the Asia high (makes RSI hot) or chop (keeps RSI neutral)
    for k in range(12):
        o=p; p = (p+22 if rsi_hot else (90340 if k%2==0 else 90300)); p=min(p,90390); rows.append([t,o,max(o,p)+3,min(o,p)-3,p,10]); t+=M5
    asia_high=max(r[2] for r in rows[:96])
    # sweep candle at 09:00: wick above Asia high, close back below
    wick = asia_high+ (60 if wick_through else 30)
    rows.append([t,p,wick,p-20,asia_high-40,15]); sweep_t=t; t+=M5
    for k in range(3): rows.append([t,asia_high-40,asia_high-30,asia_high-60,asia_high-50,10]); t+=M5
    c5=frame(rows); close=asia_high-40
    B=25.0
    def book_at(tt, price):
        if tt!=sweep_t: return []
        bk=[]
        wb = (asia_high//B)*B + B        # ask wall bucket just above the sweep high (covers the wick)
        for q in np.arange(close-1500, close+1500, B):
            q=float(q//B*B)
            side='bid' if q+B<=close else 'ask'
            size=4.0
            if side=='ask' and q> wb and q < wb+500: size = 1.0 if thin_above else 9.0
            if side=='bid' and close-500<q<close: size=6.0
            bk.append((side,q,size))
        if wall: bk.append(('ask', wb if not wick_through else wb-B, 30.0))
        bk.append(('bid', float((close-700)//B*B), 22.0))     # big bid cluster below = target
        return bk
    ctx=S.Context(c5, resample(c5,15*60_000), resample(c5,H), resample(c5,4*H),
                  delta={sweep_t: delta}, funding=[(day, 0.01)], book_at=book_at)
    i=int(np.where(c5.timestamp==sweep_t)[0][0])
    return [s for s in ctx.evaluate(i) if s.setup=='SWEEP'], asia_high, close
sig, ah, close = sweep_case()
check('B: textbook sweep -> short signal', len(sig)==1 and sig[0].side=='short', [(s.side, round(s.entry), round(s.stop), round(s.target), round(s.rr,2), s.reasons) for s in sig])
if sig:
    s=sig[0]; check('B: stop above wall/wick, target near big bid cluster', s.stop > ah and abs(s.target-((close-700)//25*25+25+10))<1, (round(s.stop), round(s.target)))
check('B: RSI not overbought -> no trade (required)', len(sweep_case(rsi_hot=False)[0])==0)
check('B: delta positive -> no trade (required)', len(sweep_case(delta=+40)[0])==0)
check('B: no wall -> no trade', len(sweep_case(wall=False)[0])==0)
check('B: wick traded through the wall -> no trade', len(sweep_case(wick_through=True)[0])==0)
check('B: plenty of orders above (not exhausted) -> no trade', len(sweep_case(thin_above=False)[0])==0)

# ---------------- Setup A: bullish 15m FVG + bid wall, uptrend ----------------
def fvg_case(delta=30.0, wall=True, funding=0.01, trend_up=True):
    rows=[]; t=day-3*86_400_000; p=88000.0
    # 3 days of uptrend with pullbacks -> rising 1h swing lows, 4h close above 24h mid
    for k in range(864):
        o=p; p += (6 if trend_up else -6) + 60*np.sin(k/18)*(0.2); rows.append([t,o,max(o,p)+8,min(o,p)-8,p,10]); t+=M5
    # move t to 10:00 UTC on the last day
    while (t//H)%24 != 10: o=p; p+=4 if trend_up else -4; rows.append([t,o,max(o,p)+8,min(o,p)-8,p,10]); t+=M5
    # three 15m candles forming a bullish gap: c1 high=A, c3 low=A+80
    t-= t%(15*60_000)
    base=p; A=base+20
    for (o,h,l,c) in [(base,A,base-10,A-5),(A-5,A+100,A-5,A+95),(A+95,A+140,A+80,A+130)]:
        for k in range(3):   # 3 x 5m per 15m candle
            rows.append([t,o if k==0 else c,h,l,c,10]); t+=M5
    gap_bot, gap_top = A, A+80
    # a few candles drifting up, then the retest candle: dips into gap, closes above top
    for k in range(3): rows.append([t,A+130,A+150,A+120,A+140,10]); t+=M5
    trig_t=t; rows.append([t,A+120,A+125,gap_top-30,gap_top+15,12]); t+=M5
    rows.append([t,gap_top+15,gap_top+30,gap_top+5,gap_top+20,10]); t+=M5
    c5=frame(rows)
    B=25.0; wallb=float((gap_bot-10)//B*B)
    def book_at(tt, price):
        bk=[('bid',wallb,35.0)] if wall else []
        return bk+[('bid',float(q),3.0) for q in np.arange(wallb-500,wallb,B)]
    ctx=S.Context(c5, resample(c5,15*60_000), resample(c5,H), resample(c5,4*H),
                  delta={trig_t: delta}, funding=[(day-4*86_400_000, funding)], book_at=book_at)
    i=int(np.where(c5.timestamp==trig_t)[0][0])
    return [s for s in ctx.evaluate(i) if s.setup=='FVG'], ctx, i, (gap_bot, gap_top, wallb)
sig, ctx, i, (gb, gt, wb) = fvg_case()
check('A: trend detected as up', ctx.trend(int(ctx.t5[i]))==1)
check('A: textbook FVG retest -> long signal', len(sig)==1 and sig[0].side=='long', [(s.side, round(s.entry), round(s.stop), round(s.target), round(s.rr,2), s.reasons) for s in sig])
if sig: check('A: stop below wall and gap', sig[0].stop < min(gb, wb), (round(sig[0].stop), gb, wb))
check('A: negative delta -> no trade', len(fvg_case(delta=-20)[0])==0)
check('A: no wall near the gap -> no trade', len(fvg_case(wall=False)[0])==0)
check('A: funding too high for longs -> no trade', len(fvg_case(funding=0.08)[0])==0)

# ---------------- account maths ----------------
bk=S.Book(10_000)
sg=S.Signal('SWEEP','short',0,90000,90300,89000)
pos=bk.enter(sg, 90000, 0)
check('sizing: stop hit loses ~1% (+fees/slippage)', pos is not None)
bk.on_candle(M5, 90310, 89990, 90200)
tr=bk.closed[-1]; check('stop exit loses ~1% of the account INCLUDING fees+slippage', -1.06 < tr['pnl']/100 < -0.94, round(tr['pnl'],2))
check('stop exit = about -1R', -1.06 < tr['r'] < -0.94, round(tr['r'],2))
bk2=S.Book(10_000); bk2.enter(sg, 90000, 0); bk2.on_candle(M5, 90100, 88950, 89100)
check('target exit lands at the planned after-cost R:R', abs(bk2.closed[-1]['r'] - bk2.closed[-1]['planned_rr']) < 0.06, (round(bk2.closed[-1]['r'],2), round(bk2.closed[-1]['planned_rr'],2)))
bk3=S.Book(10_000); bk3.enter(sg, 90000, 0); bk3.on_candle(M5, 90400, 88900, 89500)
check('both touched in one candle -> counted as a stop (conservative)', bk3.closed[-1]['why']=='stop')
bk4=S.Book(10_000); p4=bk4.enter(S.Signal('FVG','long',0,90000,89880,90240), 90000, 0)
check('trade whose profit would mostly go to fees is refused', p4 is None, round(S.net_rr(90000,89880,90240),2))
print('\n%d/%d passed' % (sum(results), len(results)))
