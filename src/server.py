#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stock-live 守护服务（宿主机 systemd --user 托管，与任何 LLM 容器无关）。

包含：
1) 主调度线程：每 poll_seconds 秒检查一次（config.json 热读）：
   - 新完整交易日 asof 就绪 → 自动结算并 peer 投递归因简报给研究员；
   - 同日信号文件/meta/config 变更（指纹变化）→ 冷却期后自动重决策（先撤挂单，不重复买）；
2) 回环控制 API（默认 127.0.0.1:9535，容器同为 host 网络可直接访问）：
   - GET  /status
   - POST /run_now?wait=1   立即评估/重决策（默认 force + allow_redecide，研究员改完信号一键生效）
   - POST /restart          优雅退出进程由 systemd 自动拉起加载最新代码
3) 只读网页看板（默认 0.0.0.0:8625，token 见 web_token.txt）：
   - GET /?token=...        HTML 实时看板（内嵌 JS，零外部依赖，30s 自动刷新）
   - GET /api/board?token=...   JSON 数据
   - GET /reports/latest.md?token=...
"""
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import common as C
import core as K
import market as M

RUN_LOCK = threading.Lock()
RUN_STATE = {"busy": False, "last_result": None, "started_at": None}
SOURCE_AUDIT_STATE = {"running": False, "asof": None}
SOURCE_AUDIT_LOCK = threading.Lock()


def ensure_web_token():
    p = os.path.join(C.BASE, "web_token.txt")
    if os.path.exists(p):
        t = open(p, encoding="utf-8").read().strip()
        if t:
            return t
    t = secrets.token_urlsafe(24)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(t + "\n")
    return t


def do_settle_async(asof=None, force=True, allow_redecide=True, notify=False, reason="manual", wait=False):
    with RUN_LOCK:
        if RUN_STATE["busy"]:
            if wait:
                pass
            else:
                return {"ok": False, "busy": True, "error": "已有结算线程在跑，请稍后查询 /status"}
        else:
            RUN_STATE["busy"] = True
            RUN_STATE["started_at"] = time.time()
            RUN_STATE["last_result"] = None

            def _run():
                try:
                    r = K.settle(asof=asof, force=force, allow_redecide=allow_redecide,
                                 notify=notify, reason=reason)
                    RUN_STATE["last_result"] = r
                except Exception as e:
                    RUN_STATE["last_result"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                finally:
                    RUN_STATE["busy"] = False

            th = threading.Thread(target=_run, daemon=True)
            th.start()
    if wait:
        t0 = time.time()
        while time.time() - t0 < 600:
            with RUN_LOCK:
                if not RUN_STATE["busy"]:
                    return RUN_STATE["last_result"] or {"ok": False, "error": "no result"}
            time.sleep(0.5)
        return {"ok": False, "busy": True, "error": "wait 超时（任务仍在后台运行，查 /status）"}
    return {"ok": True, "started": True, "hint": "加 ?wait=1 可同步等待结果"}


def start_source_audit_if_needed(asof, cfg):
    """仅在结算完成后单飞启动完整三源审计；不阻塞 scheduler/settle。"""
    health = C.read_json(os.path.join(K.STATE_DIR, "sources_health.json"), {}) or {}
    if health.get("ready_asof") != asof or not health.get("audit_pending"):
        return False
    with SOURCE_AUDIT_LOCK:
        if SOURCE_AUDIT_STATE["running"]:
            return False
        SOURCE_AUDIT_STATE.update(running=True, asof=asof)
    def _audit():
        try:
            M.refresh_source_audit(asof, cfg)
            K.write_status(sources_audit_error=None)
        except Exception as exc:
            K.write_status(sources_audit_error=f"{type(exc).__name__}: {exc}"[:200])
        finally:
            with SOURCE_AUDIT_LOCK:
                SOURCE_AUDIT_STATE.update(running=False, asof=None)
    threading.Thread(target=_audit, daemon=True, name=f"sources-audit-{asof}").start()
    return True


def scheduler_loop():
    while True:
        try:
            cfg = C.load_config()
            poll = max(10, int(cfg["schedule"].get("poll_seconds", 45)))
            if not RUN_STATE["busy"]:
                asof, _ = M.complete_asof(cfg)
                st = C.read_json(os.path.join(K.STATE_DIR, "status.json"), {}) or {}
                if asof:
                    if st.get("last_settled_asof") != asof:
                        do_settle_async(asof=asof, force=False, allow_redecide=False,
                                        notify=True, reason="eod_auto", wait=False)
                    elif K.in_trading_window():
                        # 交易日 09:00-15:30 盘中执行窗口：不做指纹重决策、不做挂单自愈，
                        # 由 intraday_loop 逐分钟喂 bar 撮合；15:30 后 settle 自动吸收当天信号变更。
                        pass
                    else:
                        try:
                            healed = K.heal_missing_open_orders(cfg)
                            K.write_status(last_heal_at=C.now_bj().strftime("%Y-%m-%d %H:%M:%S"),
                                           last_heal_result=healed)
                        except Exception as exc:
                            K.write_status(last_heal_error=f"{type(exc).__name__}: {exc}"[:200])
                        sig_map = K.discover_signals()
                        fp = K.compute_signals_fingerprint(sig_map, cfg)
                        last_ts = float(st.get("last_settle_ts") or 0)
                        cooldown = 180
                        if fp != st.get("last_fingerprint") and (time.time() - last_ts) >= cooldown:
                            do_settle_async(asof=asof, force=True, allow_redecide=True,
                                            notify=True, reason="signal_or_cfg_change", wait=False)
                    # 此刻若 RUN_STATE 不忙，说明新日结算已完成（或无需结算），
                    # 才允许慢速 d093 审计；忙时等下一轮，绝不在结算刚启动时抢跑。
                    if not RUN_STATE["busy"]:
                        start_source_audit_if_needed(asof, cfg)
        except Exception as e:
            K.write_status(scheduler_error=f"{type(e).__name__}: {e}")
        time.sleep(poll)


def _bar_slot(now, minutes):
    """当前已完成的最新分钟 bar 槽位 ts（YYYY-MM-DDTHH:MM:00）；09:35 前为 None。"""
    hms = K._bar_slot_hms(now.strftime("%H:%M:%S"), minutes)
    return f"{now.strftime('%Y-%m-%d')}T{hms}" if hms else None


def intraday_loop():
    """盘中实时执行循环：交易日 09:30-15:30 每个新分钟 bar 槽位拉一次分钟行情喂各账本 Engine。

    mode != intraday 时空转（一键回滚到 daily_replay）。与 settle 用 K.EXEC_LOCK 互斥。
    同一槽位只拉网一次（槽位内用 poll_seconds 轮询等待，失败则下个 tick 重试直到成功）。
    15:00 分钟 bar 喂入后 Engine 自动 _on_day_close 写 DAY_SNAPSHOT；15:30 settle 只补 perf。
    """
    done_slot = {"date": None, "ts": None}
    close_retry = {"date": None, "at": 0.0}   # 残留B：未确认 15:00 末根的重抓节流（≥60s 一次）
    while True:
        sleep_s = 20
        try:
            cfg = C.load_config()
            ex = K._intraday_cfg(cfg)
            sleep_s = max(5, ex["poll_seconds"])
            now = C.now_bj()
            slot = _bar_slot(now, ex["bar_minutes"])
            if (ex["mode"] == "intraday" and K.intraday_now() and slot
                    and not RUN_STATE["busy"]):
                # 15:05 后因 15:00 未确认而留在重试点上时，最多每 60s 重抓一次
                # （refresh_close_minutes 会并发重抓全部标的，不能 20s 一哄而上）
                retry_wait = (slot[11:19] >= "15:00:00"
                              and now.strftime("%H:%M:%S") >= "15:05:00"
                              and close_retry["date"] == slot[:10]
                              and (time.time() - close_retry["at"]) < 60.0)
                if done_slot["ts"] == slot or retry_wait:
                    pass  # 本槽位已处理（分钟 bar 每 5 分钟才新增一根）
                else:
                    r = K.intraday_run_once(cfg=cfg, allow_net=True, now=now)
                    errs = r.get("errors") or []
                    if errs:
                        K.write_status(intraday_error=str(errs[0])[:200])
                    else:
                        K.write_status(intraday_error=None)
                    n_eng = len(r.get("engines") or {})
                    all_done = (not r.get("skipped") and n_eng > 0
                                and len(r.get("skipped_done") or []) >= n_eng and not errs)
                    # a1de mail#2718 F：core.intraday_run_once 的 res["close_unconfirmed"] 是
                    # 标的清单 list（sorted），不是计数；int(list) 会 TypeError 被外层 except 吞 →
                    # phase 停 error 过夜 / close_retry 节流设不上（每 20s 全量重抓）/ done_slot 设不上。
                    cu_val = r.get("close_unconfirmed") or []
                    cu = len(cu_val) if isinstance(cu_val, (list, tuple, set)) else int(cu_val)
                    late = (slot[11:19] >= "15:00:00"
                            and now.strftime("%H:%M:%S") >= "15:05:00")
                    if late:
                        # a1de mail#2546 残留B：仍有未确认 15:00 末根（r.close_unconfirmed>0）时不标
                        # done，节流重抓 15:05 新浪末根；若整天没确认成，settle 的
                        # advance_engine_bars 走 intraday_partial_close 用官方日线补喂 15:00
                        # （宁可晚、不可错）。确认全了才收 15:00 槽位。
                        if cu:
                            close_retry = {"date": slot[:10], "at": time.time()}
                        else:
                            done_slot = {"date": slot[:10], "ts": slot}
                            close_retry = {"date": None, "at": 0.0}
                    elif (r.get("bars_fed", 0) > 0 or all_done
                            or r.get("skipped") == "no_index_minutes"):
                        # 只有「确实喂入了 bar」「全部账本已在 15:00 完成」「节假日无指数分钟」
                        # 才记槽位；供应端还没吐出某根分钟 bar 时 bars_fed=0，下一 tick 重试
                        done_slot = {"date": slot[:10], "ts": slot}
        except Exception as e:
            try:
                K.write_intraday_status(phase="error", error=f"{type(e).__name__}: {e}"[:200])
            except Exception:
                pass
        time.sleep(sleep_s)


WEB_PATHS = ("/", "/index.html", "/api/board", "/api/weights", "/api/perf", "/api/registry",
             "/api/config", "/api/report", "/api/signal", "/api/ledger", "/api/overlap",
             "/api/health", "/reports/latest.md")

TOOL_CACHE = {}


def _tool_json(script, args, ttl=300):
    """只读巡检工具包装：子进程运行 + 5 分钟缓存。"""
    import subprocess
    key = script + "|" + "|".join(args)
    now = time.time()
    ent = TOOL_CACHE.get(key)
    if ent and now - ent[0] < ttl:
        return ent[1]
    try:
        r = subprocess.run(["python3", os.path.join(C.BASE, "tools", script)] + args,
                           capture_output=True, text=True, timeout=90)
        if r.returncode == 0:
            data = json.loads(r.stdout)
            TOOL_CACHE[key] = (now, data)
            return data
        return {"error": (r.stderr or "tool failed")[-300:]}
    except Exception as e:
        return {"error": str(e)[:300]}

WEB_INDEX_PATH = os.path.join(C.BASE, "web", "index.html")


def serve_web_index():
    """每次请求读盘，改 web/index.html 即时生效，无需重启。"""
    try:
        with open(WEB_INDEX_PATH, encoding="utf-8") as f:
            return f.read().encode("utf-8")
    except Exception:
        return HTML_PAGE.encode("utf-8")


def _ledger_brief(sid, limit=50):
    """只读 SQLite（mode=ro）取账本摘要：现金/持仓/挂单/最近成交/日终快照。"""
    import sqlite3
    d = os.path.join(K.STATE_DIR, "ledgers", "mother" if sid == "mother" else "sig_" + sid)
    db_path = os.path.join(d, "ledger.db")
    if not os.path.exists(db_path):
        return {"error": "ledger not found: " + sid}
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    cur = con.cursor()
    out = {"sid": sid}
    try:
        row = cur.execute("SELECT v FROM state WHERE k='projection'").fetchone()
        if row:
            proj = json.loads(row[0])
            pos = proj.get("positions") or {}
            items = []
            for sym, p in pos.items():
                qty = p.get("qty") or 0
                price = p.get("last_price") or 0
                items.append({"symbol": sym, "qty": qty, "price": price, "value": round(qty * price, 2)})
            items.sort(key=lambda x: -x["value"])
            out["cash"] = proj.get("cash")
            out["n_positions"] = len(items)
            out["positions"] = items[:40]
            orders = proj.get("orders") or []
            if isinstance(orders, dict):
                orders = list(orders.values())
            out["orders"] = orders[:20]
    except Exception as e:
        out["projection_error"] = str(e)[:200]
    try:
        rows = cur.execute("SELECT ts, ref, payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        fills = []
        for ts, ref, payload in rows:
            try:
                p = json.loads(payload)
            except Exception:
                p = {}
            fills.append({"ts": ts, "ref": ref, "symbol": p.get("symbol"), "side": p.get("side"),
                          "price": p.get("price"), "qty": p.get("qty"), "fee": p.get("fee"),
                          "slippage_vs_bar_close": p.get("slippage_vs_bar_close")})
        out["fills"] = fills
    except Exception as e:
        out["fills_error"] = str(e)[:200]
    try:
        rows = cur.execute("SELECT ts, payload FROM events WHERE type='DAY_SNAPSHOT' ORDER BY id DESC LIMIT 10").fetchall()
        snaps = []
        for ts, payload in rows:
            try:
                p = json.loads(payload)
            except Exception:
                p = {}
            snaps.append({"ts": ts, "equity": p.get("equity"), "cash": p.get("cash"),
                          "cash_weight": p.get("cash_weight")})
        out["snapshots"] = snaps
    except Exception as e:
        out["snapshots_error"] = str(e)[:200]
    con.close()
    return out


def _signal_detail(sid):
    d = os.path.join(C.BASE, "signals", sid)
    if not os.path.isdir(d):
        return {"error": "signal not found: " + sid}
    meta = C.read_json(os.path.join(d, "meta.json"), {})
    src = ""
    p = os.path.join(d, "signal.py")
    if os.path.exists(p):
        try:
            src = open(p, encoding="utf-8").read()[:20000]
        except Exception:
            src = ""
    return {"sid": sid, "meta": meta, "source": src}


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>百川信号池 · 实时看板</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--bd:#30363d;--fg:#e6edf3;--mut:#8b949e;--up:#f85149;--dn:#3fb950;--bl:#58a6ff;--gold:#d29922}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;padding:18px}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:0 0 10px;color:var(--mut);font-weight:600}
.sub{color:var(--mut);font-size:12px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:14px}
.k{font-size:12px;color:var(--mut)}.v{font-size:24px;font-weight:700;margin-top:6px;font-variant-numeric:tabular-nums}
.up{color:var(--up)}.dn{color:var(--dn)}.bl{color:var(--bl)}.gold{color:var(--gold)}
.two{display:grid;grid-template-columns:2fr 1fr;gap:12px;margin-bottom:16px}
@media(max-width:900px){.two{grid-template-columns:1fr}}
canvas{width:100%;height:260px;display:block}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{padding:7px 8px;border-bottom:1px solid var(--bd);text-align:right;white-space:nowrap}
th{color:var(--mut);font-weight:600;position:sticky;top:0;background:var(--card)}
td.l,th.l{text-align:left}
.badge{display:inline-block;padding:1px 6px;border-radius:4px;font-size:11px}
.b-ok{background:#1f3b2d;color:#56d364}.b-err{background:#4a1f1f;color:#ff7b72}.b-leak{background:#4a3416;color:#e3b341}
.bar-bg{background:#21262d;height:6px;border-radius:3px;overflow:hidden;min-width:60px}
.bar-fg{background:var(--bl);height:100%}
.scroll{overflow:auto;max-height:560px}
pre{white-space:pre-wrap;font-size:11px;color:var(--mut);max-height:260px;overflow:auto}
</style>
</head>
<body>
<h1>百川信号池 <span style="font-size:13px;color:var(--mut);font-weight:400">真撮合 · Fixed Share 连续资金分配 · 无审批信号生态</span></h1>
<div class="sub" id="meta">加载中…</div>
<div class="grid" id="kpis"></div>
<div class="two">
  <div class="card"><h2>母组合净值 vs 沪深300（累计净值曲线）</h2><canvas id="cv" width="900" height="260"></canvas></div>
  <div class="card"><h2>母组合前十大目标持仓</h2><div id="holds"></div></div>
</div>
<div class="card" style="margin-bottom:16px"><h2>信号池资金分配与前向实盘表现（红涨绿跌；leak 信号自动移出资金分配，修复后自动回归）</h2>
<div class="scroll"><table id="sigtbl"><thead><tr>
<th class="l">信号</th><th class="l">逻辑</th><th>资金权重</th><th class="l">权重条</th><th>前向日超额(bp)</th><th>前向天数</th><th>累计收益</th><th>r_z</th><th>权益敞口</th><th>目标数</th><th>状态</th><th class="l">前5持仓</th>
</tr></thead><tbody></tbody></table></div></div>
<div class="card"><h2>结算状态 / 平台自助说明</h2><pre id="sttxt"></pre></div>
<script>
const tok = new URLSearchParams(location.search).get('token') || '';
function cls(x){return x>=0?'up':'dn'}
function fmtPct(x,d=2){return (x>=0?'+':'')+(x*100).toFixed(d)+'%'}
async function load(){
  try{
    const r = await fetch('/api/board?token='+encodeURIComponent(tok));
    const d = await r.json();
    if(d.error){document.getElementById('meta').textContent=d.error;return;}
    const m = d.mother;
    document.getElementById('meta').textContent = `asof ${d.asof} · 更新于 ${d.generated_at} · 信号 ${d.n_signals} 个（获资金分配 ${d.n_active_capital} 个）· 30秒自动刷新`;
    const kpis = [
      ['母组合净值', m.nav.toFixed(4), ''],
      ['母组合累计收益', fmtPct(m.ret_pct/100), cls(m.ret_pct)],
      ['沪深300累计', fmtPct(m.bench_ret_pct/100), cls(m.bench_ret_pct)],
      ['超额收益(几何)', fmtPct(m.excess_ret_pct/100), cls(m.excess_ret_pct)],
      ['实际股票仓位', ((m.pos_w||0)*100).toFixed(1)+'%', 'bl'],
      ['持仓只数', m.n_positions, ''],
      ['最大回撤', fmtPct(m.dd), m.dd<0?'dn':'up'],
      ['目标标的数', m.target_n, 'gold'],
    ];
    document.getElementById('kpis').innerHTML = kpis.map(k=>`<div class="card"><div class="k">${k[0]}</div><div class="v ${k[2]}">${k[1]}</div></div>`).join('');
    document.getElementById('holds').innerHTML = (m.top_targets||[]).slice(0,10).map(t=>`<div style="display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid #21262d;font-size:13px"><span>${t.symbol}</span><span>${(t.w*100).toFixed(2)}%</span></div>`).join('') || '<span style="color:var(--mut)">尚未建仓</span>';
    const maxw = Math.max(...d.signals.map(s=>s.w_capital), 0.05);
    const tb = document.querySelector('#sigtbl tbody');
    tb.innerHTML = d.signals.map(s=>{
      let badge = `<span class="badge b-ok">正常</span>`;
      if(s.leak_suspect) badge = `<span class="badge b-leak" title="${(s.leak_detail||'').replace(/"/g,'')}">未来函数剔除</span>`;
      else if(s.status!=='ok') badge = `<span class="badge b-err" title="${(s.error||'').replace(/"/g,'')}">${s.status}</span>`;
      const th = s.thesis ? s.thesis.slice(0,28) : '';
      return `<tr>
        <td class="l"><b>${s.sid}</b></td><td class="l" style="color:var(--mut)">${th}</td>
        <td><b>${(s.w_capital*100).toFixed(2)}%</b></td>
        <td class="l"><div class="bar-bg"><div class="bar-fg" style="width:${Math.min(100, s.w_capital/maxw*100)}%"></div></div></td>
        <td class="${s.mean_ex_bps===null?'':(s.mean_ex_bps>=0?'up':'dn')}">${s.mean_ex_bps===null?'-':s.mean_ex_bps.toFixed(1)}</td>
        <td>${s.n_fwd_days}</td>
        <td class="${s.cum_ret_pct>=0?'up':'dn'}">${(s.cum_ret_pct>=0?'+':'')+s.cum_ret_pct.toFixed(2)}%</td>
        <td>${s.r_z===null?'-':s.r_z.toFixed(2)}</td>
        <td>${s.pos_w_latest===null?'-':(s.pos_w_latest*100).toFixed(0)+'%'}</td>
        <td>${s.n_targets}</td><td>${badge}</td>
        <td class="l" style="font-size:11px;color:var(--mut)">${s.top_holdings.slice(0,5).map(h=>h.symbol).join(' ')}</td></tr>`;
    }).join('');
    draw(d.mother_curve||[]);
    const st = await (await fetch('/status?token='+encodeURIComponent(tok))).json();
    document.getElementById('sttxt').textContent = JSON.stringify(st, null, 1) +
      "\n\n自助入口：信号目录 /data/share/stock-live/signals/<sid>/signal.py\n立即重算：curl -X POST http://127.0.0.1:9535/run_now\n说明文档：/data/share/stock-live/README.md";
  }catch(e){document.getElementById('meta').textContent='刷新失败：'+e;}
}
function draw(rows){
  const cv = document.getElementById('cv'), ctx = cv.getContext('2d');
  ctx.clearRect(0,0,cv.width,cv.height);
  if(rows.length<1){ctx.fillStyle='#8b949e';ctx.font='14px sans-serif';ctx.fillText('首个结算日后生成曲线',20,40);return;}
  const pts = [];
  if(rows.length===1){
    const r = rows[0];
    pts.push({date:'起点', nav:1, bench_nav:1, excess_nav:1}, r);
  } else pts.push(...rows);
  const all = []; pts.forEach(p=>{all.push(p.nav, p.bench_nav, p.excess_nav)});
  let lo = Math.min(...all), hi = Math.max(...all);
  const pad = (hi-lo)*0.12 || 0.005; lo -= pad; hi += pad;
  const X = i => 46 + i*(cv.width-76)/Math.max(1,pts.length-1);
  const Y = v => 12 + (hi-v)*(cv.height-38)/(hi-lo);
  ctx.strokeStyle='#30363d';ctx.fillStyle='#8b949e';ctx.font='11px sans-serif';
  for(let g=0;g<=4;g++){const v=lo+(hi-lo)*g/4, y=Y(v);ctx.beginPath();ctx.moveTo(46,y);ctx.lineTo(cv.width-24,y);ctx.stroke();ctx.fillText(v.toFixed(3),2,y+3);}
  function line(key,color){ctx.strokeStyle=color;ctx.lineWidth=2;ctx.beginPath();pts.forEach((p,i)=>{const x=X(i),y=Y(p[key]);i?ctx.lineTo(x,y):ctx.moveTo(x,y);});ctx.stroke();}
  line('nav','#58a6ff'); line('bench_nav','#8b949e'); line('excess_nav','#d29922');
  ctx.fillStyle='#58a6ff';ctx.fillText('母组合(蓝)', 56, cv.height-6);
  ctx.fillStyle='#8b949e';ctx.fillText('沪深300(灰)', 136, cv.height-6);
  ctx.fillStyle='#d29922';ctx.fillText('相对净值(金)', 220, cv.height-6);
}
load(); setInterval(load, 30000);
</script>
</body>
</html>
"""


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """客户端中途断开（ConnectionReset/BrokenPipe）不算服务端错误：静默，不刷 traceback。

    2027-01-01：16:27/16:30/16:47 多次 /status 客户端（研究容器短超时）先断开，
    socketserver 的默认 handle_error 每次都打一整段 traceback，污染 journal 且遮蔽真错误。
    其它异常仍按默认方式打印，不吞真问题。
    """
    _CLIENT_GONE = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)

    def handle_error(self, request, client_address):
        import sys as _sys
        et = _sys.exc_info()[0]
        if et is not None and issubclass(et, self._CLIENT_GONE):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _write_bytes(self, b):
        try:
            self.wfile.write(b)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError):
            pass  # 客户端已断开；响应丢弃即可，不影响控制/网页线程

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError):
            return
        self._write_bytes(b)

    def _is_web(self, u):
        q = urllib.parse.parse_qs(u.query)
        tok = (q.get("token") or [""])[0]
        return tok == ensure_web_token()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        # 回环控制 API
        if u.path == "/status" and self._is_loopback_control():
            st = C.read_json(os.path.join(K.STATE_DIR, "status.json"), {}) or {}
            st["run_async_busy"] = RUN_STATE["busy"]
            st["last_async_result"] = RUN_STATE["last_result"]
            st["intraday"] = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
            st["execution_mode"] = K._intraday_cfg(C.load_config())["mode"]
            st["sources_health"] = C.read_json(os.path.join(K.STATE_DIR, "sources_health.json"), {}) or {}
            self._json({"ok": True, "status": st, "asof": st.get("last_settled_asof")})
            return
        if u.path in WEB_PATHS or u.path == "/status":
            if not self._is_web(u):
                self._json({"error": "token required"}, 403)
                return
            if u.path in ("/", "/index.html"):
                b = serve_web_index()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self._write_bytes(b)
                return
            if u.path == "/api/board":
                self._json(C.read_json(os.path.join(C.BASE, "web", "board.json"), {"error": "尚未产生看板数据"}))
                return
            if u.path == "/api/weights":
                self._json(C.read_json(os.path.join(K.STATE_DIR, "weights.json"), {"error": "尚无数据"}))
                return
            if u.path == "/api/perf":
                self._json(C.read_json(os.path.join(K.STATE_DIR, "perf.json"), {"error": "尚无数据"}))
                return
            if u.path == "/api/registry":
                self._json(C.read_json(os.path.join(K.STATE_DIR, "registry.json"), {"error": "尚无数据"}))
                return
            if u.path == "/api/config":
                self._json(C.load_config())
                return
            if u.path == "/api/signal":
                sid = (urllib.parse.parse_qs(u.query).get("sid") or [""])[0]
                self._json(_signal_detail(sid))
                return
            if u.path == "/api/ledger":
                q2 = urllib.parse.parse_qs(u.query)
                sid = (q2.get("sid") or ["mother"])[0]
                try:
                    limit = max(1, min(200, int((q2.get("limit") or ["50"])[0])))
                except Exception:
                    limit = 50
                self._json(_ledger_brief(sid, limit))
                return
            if u.path == "/api/overlap":
                self._json(_tool_json("signal_overlap.py", ["--json", "--corr"]))
                return
            if u.path == "/api/health":
                self._json(_tool_json("health_check.py", ["--json"]))
                return
            if u.path == "/api/report":
                asof = (urllib.parse.parse_qs(u.query).get("asof") or [""])[0]
                if asof and re.match(r"^\d{4}-\d{2}-\d{2}$", asof):
                    p = os.path.join(C.BASE, "reports", asof + ".md")
                else:
                    p = os.path.join(C.BASE, "reports", "latest.md")
                txt = open(p, encoding="utf-8").read() if os.path.exists(p) else "暂无简报"
                self._json({"asof": asof or "latest", "markdown": txt})
                return
            if u.path == "/reports/latest.md":
                p = os.path.join(C.BASE, "reports", "latest.md")
                txt = open(p, encoding="utf-8").read() if os.path.exists(p) else "暂无简报"
                b = txt.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self._write_bytes(b)
                return
            st = C.read_json(os.path.join(K.STATE_DIR, "status.json"), {}) or {}
            self._json({"ok": True, "status": st, "run_async_busy": RUN_STATE["busy"]})
            return
        self._json({"error": "not_found"}, 404)

    def _is_loopback_control(self):
        ip = self.client_address[0]
        return ip in ("127.0.0.1", "::1")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self._is_loopback_control():
            self._json({"error": "control API 仅限回环访问"}, 403)
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = {}
        if length > 0:
            try:
                body = json.loads(self.rfile.read(min(length, 1024 * 1024)).decode("utf-8"))
            except Exception:
                body = {}
        q = urllib.parse.parse_qs(u.query)
        wait = (q.get("wait") or [""])[0] in ("1", "true", "yes") or bool(body.get("wait"))
        if u.path == "/run_now":
            cfg_now = C.load_config()
            if (K._intraday_cfg(cfg_now)["mode"] == "intraday" and K.in_trading_window()
                    and not body.get("force_intraday_override")):
                self._json({"ok": False, "busy": True,
                            "error": "盘中实时执行中（09:00-15:30），收盘 15:30 后自动结算吸收信号变化"}, 409)
                return
            r = do_settle_async(asof=body.get("asof"),
                                force=body.get("force", True),
                                allow_redecide=body.get("allow_redecide", True),
                                notify=body.get("notify", True),
                                reason=body.get("reason") or "manual_api",
                                wait=wait)
            self._json(r, 200 if r.get("ok") else 409)
            return
        if u.path == "/restart":
            self._json({"ok": True, "restarting": True, "note": "systemd Restart=always 将在约 2 秒内拉起新代码"})
            def _exit():
                time.sleep(0.6)
                os._exit(0)
            threading.Thread(target=_exit, daemon=True).start()
            return
        if u.path == "/restart_data":
            import subprocess
            r = subprocess.run(["systemctl", "--user", "restart", "stock-live-data.service"],
                               capture_output=True, text=True, timeout=20)
            self._json({"ok": r.returncode == 0, "rc": r.returncode, "stderr": r.stderr[-300:]})
            return
        if u.path == "/reload_config":
            self._json({"ok": True, "config": C.load_config()})
            return
        self._json({"error": "not_found"}, 404)


def fund_refresh_loop():
    import fund_refresh as FR
    while True:
        try:
            now = C.now_bj()
            cfg = C.load_config()
            # 每个交易日北京时间 16:05 后刷新一次估值/预告/季度财报自有缓存
            if now.strftime("%H:%M") >= "16:05" and now.weekday() < 5:
                st = C.read_json(FR.REFRESH_STATE, {}) or {}
                if st.get("last_date") != C.today_bj():
                    FR.refresh_all(force=True)
                else:
                    engine_st = C.read_json(os.path.join(K.STATE_DIR, "status.json"), {}) or {}
                    settled = engine_st.get("last_settled_asof")
                    # 日结后 universe 口径可能前进；同日再跑一次，refresh_one 原子幂等。
                    if (settled == C.today_bj() and st.get("last_asof") != settled
                            and not engine_st.get("running") and not RUN_STATE["busy"]):
                        FR.refresh_all(force=True, asof=settled)
        except Exception as e:
            K.write_status(fund_refresh_error=str(e)[:120])
        time.sleep(300)


def main():
    ensure_web_token()
    cfg = C.load_config()
    ctrl_addr = (cfg["control"]["bind"], int(cfg["control"]["port"]))
    web_addr = (cfg["web"]["bind"], int(cfg["web"]["port"]))
    ctrl_srv = QuietThreadingHTTPServer(ctrl_addr, Handler)
    web_srv = QuietThreadingHTTPServer(web_addr, Handler)
    threading.Thread(target=ctrl_srv.serve_forever, daemon=True).start()
    threading.Thread(target=web_srv.serve_forever, daemon=True).start()
    K.write_status(service_started_at=C.now_bj().strftime("%Y-%m-%d %H:%M:%S"), pid=os.getpid(),
                   control=f"http://{ctrl_addr[0]}:{ctrl_addr[1]}",
                   web=f"http://{web_addr[0]}:{web_addr[1]}", running=False, phase="idle")
    print(f"[stock-live] control http://{ctrl_addr[0]}:{ctrl_addr[1]}  web http://{web_addr[0]}:{web_addr[1]}",
          flush=True)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=fund_refresh_loop, daemon=True).start()
    def _boot_heal():
        time.sleep(3)
        try:
            if not K.in_trading_window():
                K.heal_missing_open_orders(C.load_config())
        except Exception:
            pass
    threading.Thread(target=_boot_heal, daemon=True).start()
    threading.Thread(target=intraday_loop, daemon=True).start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
