import sys; import _setup
import numpy as np, pandas as pd, strategy as S, strategy_vwap as V
M5=300_000; day=1_796_515_200_000 - (1_796_515_200_000 % 86_400_000)
R=[]
def check(n,c,i=''): R.append(c); print(('PASS ' if c else 'FAIL ')+n, i)
def case(rsi_hot=True, close_inside=True, knife=False, start_hour=10):
    rng=np.random.default_rng(1); rows=[]; t=day; p=90000.0
    for k in range(start_hour*12):                     # chop around 90,000 (gives VWAP a meaningful spread)
        o=p; p=p+rng.normal(0,75); rows.append([t,o,max(o,p)+15,min(o,p)-15,p,50]); t+=M5
    frame=lambda: pd.DataFrame(rows,columns=['timestamp','open','high','low','close','volume'])
    for k in range(40):                                # grind up until the candle tags the +2 sigma band
        o=p; p+= (80 if rsi_hot else (100 if k%2==0 else -85)); rows.append([t,o,p+5,o-5,p,40]); t+=M5
        ctx=V.Context(frame()); v,s,up2,_,up3,_=ctx.bands(len(rows)-1)
        if rows[-1][2] >= up2 - 5: break
    top = up3+30 if knife else up2+10
    close = up2-12 if close_inside else up2+20
    rows.append([t,p,top,close-8,close,45]); t+=M5     # rejection candle
    c5=frame(); ctx=V.Context(c5); i=len(c5)-1
    return ctx.evaluate(i), ctx, i
sig,ctx,i=case()
v=ctx.vwap[i]
check('stretch to +2σ then close back inside -> short', len(sig)==1 and sig[0].side=='short', [(x.side, round(x.entry), round(x.stop), round(x.target), round(S.net_rr(x.entry,x.stop,x.target,V.CONFIG),2), x.reasons) for x in sig])
if sig: check('target is 1:1 after costs (toward VWAP), stop above recent highs and ≥1 ATR', abs(S.net_rr(sig[0].entry,sig[0].stop,sig[0].target,V.CONFIG)-1)<1e-9 and sig[0].target<sig[0].entry and sig[0].stop>=ctx.h[i-2:i+1].max() and sig[0].stop-sig[0].entry>=ctx.atr[i]-1e-6)
check('RSI not overbought -> no trade', len(case(rsi_hot=False)[0])==0, round(float(np.nanmax(case(rsi_hot=False)[1].rsi[-2:])),1))
check('still closing above the band -> no trade yet', len(case(close_inside=False)[0])==0)
check('touched +3σ (trend day) -> no trade', len(case(knife=True)[0])==0)
check('first hour after the daily reset -> no trade', len(case(start_hour=0)[0])==0)
# mirror: flip prices around 90k for the long side
sig2,ctx2,i2=case(); c5=ctx2.c5.copy()
for col in ['open','close']: c5[col]=180000-c5[col]
c5['high'],c5['low']=180000-ctx2.c5['low'],180000-ctx2.c5['high']
ctx3=V.Context(c5); s3=ctx3.evaluate(len(c5)-1)
check('mirror image -> long with a 1:1 target', len(s3)==1 and s3[0].side=='long' and abs(S.net_rr(s3[0].entry,s3[0].stop,s3[0].target,V.CONFIG)-1)<1e-9, [(x.side,round(x.entry),round(x.stop),round(x.target)) for x in s3])
bk=S.Book(10_000, V.CONFIG, V.SETUPS); 
if sig:
    p=bk.enter(sig[0], sig[0].entry, 0); bk.on_candle(2*3600_000+1, sig[0].entry+5, sig[0].entry-5, sig[0].entry)
    check('VWAP bot: out after 2 hours if nothing hit', bk.closed and bk.closed[-1]['why']=='time')
    check('stats grouped under VWAP', 'VWAP' in bk.stats() and bk.stats()['VWAP']['trades']==1)
print('\n%d/%d passed'%(sum(R),len(R)))
