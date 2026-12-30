"""低频指数状态轮动：防御期为120日低波，趋势确认为252-21动量；周频纯函数。"""
import math,datetime

def _rz(raw):
 n=len(raw)
 if n<3:return {s:0.0 for s in raw}
 order=sorted(raw,key=lambda s:raw[s]);return {s:4*(i/(n-1)-.5) for i,s in enumerate(order)}
def factor(ctx):
 asof=(ctx.get('asof') or '')[:10];bars=ctx.get('bars') or {};uni=ctx.get('universe') or []
 # 周一/周末休市都只用最近一个已经过去的周界，不查未来。
 try:
  dt=datetime.date.fromisoformat(asof);asof=(dt-datetime.timedelta(days=dt.weekday())).isoformat()
 except Exception:pass
 ib=[b for b in bars.get('sh000300') or [] if (b.get('ts') or '')[:10]<=asof and b.get('close')]
 if len(ib)<125:return {}
 ic=[float(b['close']) for b in ib];ma60=sum(ic[-60:])/60;ma120=sum(ic[-120:])/120
 mom={};lowvol={};above={}
 for s in uni:
  b=[x for x in bars.get(s) or [] if (x.get('ts') or '')[:10]<=asof and x.get('close')]
  if len(b)<253:continue
  c=[float(x['close']) for x in b]
  if c[-252]>0 and c[-21]>0:mom[s]=c[-21]/c[-252]-1
  rr=[c[i]/c[i-1]-1 for i in range(len(c)-120,len(c)) if c[i-1]>0]
  if len(rr)>=80:
   mu=sum(rr)/len(rr);lowvol[s]=-(sum((x-mu)**2 for x in rr)/max(1,len(rr)-1))**.5
  above[s]=float(c[-1]>sum(c[-20:])/20)
 breadth=sum(above.values())/len(above) if above else .5
 risk_on=(ic[-1]>ma60 and ma60>ma120 and breadth>.50)
 zm,zv=_rz(mom),_rz(lowvol)
 out={}
 for s in set(zm)&set(zv):
  out[s]=(.85*zm[s]+.15*zv[s]) if risk_on else (.10*zm[s]+.90*zv[s])
 return out
