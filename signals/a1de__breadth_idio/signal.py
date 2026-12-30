"""Market breadth x 60d idiosyncratic volatility, a1de research draft.
All bars explicitly ts<=asof. No labels, network, files or state.
When >50% of the PIT universe is above its own 60d MA, score toward high residual vol;
otherwise score toward low residual vol. Equal-weight top 20 (meta outside draft).
"""
import math,datetime

def _mean(x):return sum(x)/len(x) if x else 0.0

def _rank(x):
    order=sorted(x,key=lambda s:(x[s],s));n=len(order)
    return {s:2*i/max(1,n-1)-1 for i,s in enumerate(order)}

def factor(ctx):
    asof=(ctx.get('asof') or '')[:10]
    bars=ctx.get('bars') or {}; uni=ctx.get('universe') or []
    ib=sorted((b for b in bars.get('sh000300') or [] if (b.get('ts') or '')[:10]<=asof and b.get('close') and b['close']>0),key=lambda b:b['ts'][:10])
    if len(ib)<121:return {}
    idates=[b['ts'][:10] for b in ib]; ipos={d:i for i,d in enumerate(idates)}
    ic=[float(b['close']) for b in ib]
    window=set(idates[-61:])
    mkt={idates[i]:ic[i]/ic[i-1]-1 for i in range(1,len(ic)) if idates[i] in window}
    features={};above=[]
    try:cut=datetime.date.fromisoformat(asof)
    except Exception:return {}
    for s in uni:
        bl=sorted((b for b in bars.get(s) or [] if (b.get('ts') or '')[:10]<=asof and b.get('close') and b['close']>0),key=lambda b:b['ts'][:10])
        if len(bl)<121:continue
        ds=[b['ts'][:10] for b in bl];cl=[float(b['close']) for b in bl]
        try:
            if (cut-datetime.date.fromisoformat(ds[-1])).days>10:continue
        except Exception:continue
        if len(cl)>=60:above.append(float(cl[-1]>sum(cl[-60:])/60))
        pairs=[]
        # Strict alignment: stock must trade on both adjacent benchmark dates.
        for j in range(1,len(ds)):
            d=ds[j]
            if d not in mkt:continue
            k=ipos[d]
            if k>0 and ds[j-1]==idates[k-1]:pairs.append((cl[j]/cl[j-1]-1,mkt[d]))
        if len(pairs)<55:continue
        y=[p[0] for p in pairs];x=[p[1] for p in pairs]
        mx=_mean(x);my=_mean(y);vx=sum((v-mx)**2 for v in x)
        beta=sum((a-my)*(b-mx) for a,b in zip(y,x))/vx if vx>0 else 1.0
        residual=[a-beta*b for a,b in zip(y,x)];mu=_mean(residual)
        iv=(sum((v-mu)**2 for v in residual)/max(1,len(residual)-1))**.5
        if math.isfinite(iv):features[s]=iv
    if len(features)<20 or not above:return {}
    low_iv=_rank({s:-v for s,v in features.items()})
    risk_on=(_mean(above)>.50)
    return {s:(-v if risk_on else v) for s,v in low_iv.items()}
