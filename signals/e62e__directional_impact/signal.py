"""方向性量价冲击效率（研究候选）：上涨日单位成交价格效率 / 下跌日。"""
import math
WINDOW=60
MIN_EACH=10

def factor(ctx):
    asof=(ctx.get('asof') or '')[:10]
    out={}
    for s in ctx.get('universe') or list((ctx.get('bars') or {}).keys()):
        pts=[]
        for b in (ctx.get('bars') or {}).get(s) or []:
            if asof and (b.get('ts') or '')[:10]>asof:continue
            try:c,pc,v=float(b['close']),float(b.get('prev_close') or 0),float(b.get('volume') or 0)
            except (KeyError,TypeError,ValueError):continue
            if c>0 and pc>0 and v>0 and all(math.isfinite(x) for x in (c,pc,v)):pts.append((c,pc,v))
        pts=pts[-WINDOW:]
        up=[(c/pc-1)/v for c,pc,v in pts if c>pc]
        dn=[(pc/c-1)/v for c,pc,v in pts if c<pc]
        if len(up)<MIN_EACH or len(dn)<MIN_EACH:continue
        ui=sum(up)/len(up);di=sum(dn)/len(dn)
        if ui>0 and di>0:out[s]=math.log(ui/di)
    return out
