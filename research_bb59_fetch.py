# 临时预取脚本：属于 bb59 研究，不改平台在役代码。
import os,sys,json,time
sys.path.insert(0,'/data/share/stock-live/src')
import market as M, common as C
cfg=C.load_config();mem=C.read_json('/data/share/stock-live/cache/membership.json',{})
syms=sorted(set(sum(mem.values(),[]))|{'sh000300'})
print('prefetch',len(syms),flush=True)
t=time.time();res=M.ensure_bars(syms,cfg['data']['history_start'],'2026-12-30',cfg=cfg,allow_net=True)
print(json.dumps({'requested':len(syms),'received':len(res),'nonempty':sum(bool(x) for x in res.values()),'missing':[s for s,x in res.items() if not x],'elapsed_s':round(time.time()-t,1)},ensure_ascii=False),flush=True)
