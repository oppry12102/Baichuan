import sys, tempfile, sqlite3, json, os
from pathlib import Path
BASE=Path(__file__).resolve().parents[1];sys.path.insert(0,str(BASE/'src'))
import common as C, core as K, minute as MIN
Engine=C.get_engine_cls()
D='2099-01-05'; S='sh600002'

def bar(ts, close, vol=1000000):
 return {'symbol':S,'ts':D+'T'+ts,'open':close,'high':close,'low':close,'close':close,'volume':vol}

def run(official=20.0):
 old=(K.STATE_DIR,K.LEDGERS_DIR,K.REGISTRY_P,K.INTRADAY_STATUS_P,dict(K._ENG_CACHE),C.BASE)
 with tempfile.TemporaryDirectory() as td:
  try:
   C.BASE=td;K.STATE_DIR=td+'/state';K.LEDGERS_DIR=K.STATE_DIR+'/ledgers';K.REGISTRY_P=K.STATE_DIR+'/registry.json';K.INTRADAY_STATUS_P=K.STATE_DIR+'/intraday_status.json'
   os.makedirs(K.LEDGERS_DIR);K._ENG_CACHE.clear();C.atomic_write_json(K.REGISTRY_P,{})
   cfg=C.load_config();cfg['execution']['mode']='intraday';cfg['execution']['close_confirm_hms']='15:05:00'
   cfg['mother']['cash_initial']=1000000
   e=K.get_engine('mother','mother',cfg)
   prev='2099-01-02'
   e.bars[S]={'symbol':S,'ts':prev,'open':20,'high':20,'low':20,'close':20,'volume':1e6};e.prev_close[S]=20;e.trading_day=prev
   r=e.submit_target({'strategy_version':'a22','reason':'A22收盘确认测试','targets':[{'symbol':S,'weight':.1,'declare':True}]});assert r['ok'],r
   p=K.get_prog(e);p.update(last_decided_asof=prev,last_bar_date=prev,intraday_fills=0);K.set_prog(e,p)
   early={'ts':D+'T15:00:00','open':20.2,'high':20.2,'low':20.2,'close':20.2,'volume':1000000}
   mm={S:[early]}
   r0=K.intraday_run_once(date=D,now=C.get_parse_cn_ts()(D+'T15:00:05'),cfg=cfg,minutes_override=mm,engines_filter=['mother'],write_status=False)
   snaps=e.db.execute("select count(*) from events where type='DAY_SNAPSHOT' and json_extract(payload,'$.ts') like ?",(D+'%',)).fetchone()[0]
   assert snaps==0 and K.get_prog(e).get('intraday_done_date') is None,(r0,snaps,K.get_prog(e))
   # no close bar fed before confirmation
   assert r0['engines']['mother']['fed_ts']==0,r0
   # 15:05 fetch returns uncorrected same early close; official mkt close=20
   old_fetch=MIN.fetch_minutes;old_ensure=K.M.ensure_bars
   MIN.fetch_minutes=lambda *a,**kw: ([early], 'sina', None)
   K.M.ensure_bars=lambda *a,**kw: {S:{D:{'ts':D,'close':official,'open':official,'high':official,'low':official,'volume':1e6,'src':'mkt'}}}
   r1=K.intraday_run_once(date=D,now=C.get_parse_cn_ts()(D+'T15:05:01'),cfg=cfg,minutes_override=None,engines_filter=['mother'],write_status=False)
   MIN.fetch_minutes=old_fetch;K.M.ensure_bars=old_ensure
   snaps=e.db.execute("select count(*) from events where type='DAY_SNAPSHOT' and json_extract(payload,'$.ts') like ?",(D+'%',)).fetchone()[0]
   p=K.get_prog(e)
   assert snaps==1 and p.get('intraday_done_date')==D,(r1,snaps,p)
   payload=e.db.execute("select payload from events where type='DAY_SNAPSHOT' and json_extract(payload,'$.ts') like ?",(D+'%',)).fetchone()[0]
   last=json.loads(payload)['positions'][0]['last'];assert abs(last-official)<1e-9,(last,official,payload)
   ev=e.db.execute('select count(*) from events').fetchone()[0];eq=e.equity()
   # closed day immutable even if a later correction arrives
   e.feed_bars([bar('15:00:00',999)])
   assert e.db.execute('select count(*) from events').fetchone()[0]==ev and e.equity()==eq
   return {'early_snapshots':0,'confirmed_snapshots':snaps,'official_close':official,'snapshot_last':last,'correction':json.loads(Path(td+f'/cache/minute/{D}/{S}.json').read_text())['close_correction'],'fills':r1['fills']}
  finally:
   K.STATE_DIR,K.LEDGERS_DIR,K.REGISTRY_P,K.INTRADAY_STATUS_P,cache,C.BASE=old
   K._ENG_CACHE.clear();K._ENG_CACHE.update(cache)
   try:e.db.close()
   except:pass

if __name__=='__main__':print(json.dumps({'ok':True,'case':run()},ensure_ascii=False,indent=2))
