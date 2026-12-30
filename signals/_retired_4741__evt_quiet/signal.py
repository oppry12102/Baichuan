"""事件静默 + 事件极性复合（闻雷 4741）：公告信息密度 × 事件尾部风险。

论点（两类事件语义溢价叠加，全截面覆盖）：
1) 公告静默溢价：近 60 交易日公告越少（曝光度低、散户关注少）的股票，未来 20 日
   截面超额越强。全样本（2018-2026，108 个非重叠决策点）IC 约 +2.4%（t≈1.9）。
2) 事件极性分（d624 事件库）：近 80 交易日内
   - 负向：问询/处罚/警示/立案(inquiry, penalty, invest, warn) → 见顶回落；
   - 正向：股权激励授予(ei_grant)、业绩预告坏消息冲击后修复(fc_neg_ann)。
   事件按 exp(-age/40) 衰减加权；全样本 IC≈+1.4%~1.8%。

两者合成分数 = -公告数(60日) + 40 × 事件极性分。非重叠（每 20 交易日一个决策点）
2018-2026 N=101 检验：IC +2.77% (t=2.08)，top10 相对沪深300 20日超额 +0.60% (t=1.61)，
9 年逐年 8 正 1 微负（2019 -0.5）。

点时纪律：所有事件/公告只用 date < asof（当日披露不进当日截面）；窗口按指数交易日历换算。
数据：/data/share/d624/ann/<sym>.json（公告日期）、/data/share/d624/ev/<sym>.json（事件类型）。
"""
import bisect
import json
import os

def _resolve(kind):
    """共享盘在容器内挂 /data/share、在宿主机为 <share>；两处都试（引擎跑在宿主机）。"""
    cands = []
    e = os.environ.get("D624_%s_DIR" % kind.upper())
    if e:
        cands.append(e)
    slh = os.environ.get("STOCK_LIVE_HOME") or ""
    if slh:
        cands.append(os.path.join(os.path.dirname(slh.rstrip("/")), "d624", kind))
    cands += ["/data/share/d624/" + kind, "/home/oppry/work/xusi/share/d624/" + kind]
    for c in cands:
        if os.path.isdir(c):
            return c
    return cands[0]


ANN_DIR = _resolve("ann")
EV_DIR = _resolve("ev")
INDEX_SYM = "sh000300"
W_ANN = 60        # 公告密度窗口
W_EV = 80         # 事件窗口
EV_DECAY = 40.0   # 事件衰减
K_EV = 40.0       # 事件分权重（公告数 1 条 ≈ 报价 40 × 事件分 1 单位）
POLARITY = {
    "ei_grant": 1.3,
    "fc_neg_ann": 1.0,
    "inquiry": -1.0,
    "penalty": -1.6,
    "invest": -1.0,
    "warn": -0.5,
}

_c = {}


def _ann_dates(sym):
    k = ("a", sym)
    if k not in _c:
        try:
            rows = json.load(open(os.path.join(ANN_DIR, sym + ".json")))
            _c[k] = [a.get("date") or "" for a in rows]
        except Exception:
            _c[k] = []
    return _c[k]


def _events(sym):
    k = ("e", sym)
    if k not in _c:
        try:
            rows = json.load(open(os.path.join(EV_DIR, sym + ".json")))
            _c[k] = rows.get("ev") or []
        except Exception:
            _c[k] = []
    return _c[k]


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    idx = [b["ts"][:10] for b in (ctx.get("bars") or {}).get(INDEX_SYM, [])
           if (b.get("ts") or "")[:10] <= asof]
    if len(idx) < max(W_ANN, W_EV) + 2 or idx[-1] != asof:
        return {}
    pos = {d: i for i, d in enumerate(idx)}
    g = pos[asof]
    lo_ann = idx[g - W_ANN] if g >= W_ANN else idx[0]
    lo_ev = idx[g - W_EV] if g >= W_EV else idx[0]
    out = {}
    for s in (ctx.get("universe") or []):
        ds = _ann_dates(s)
        n_ann = 0
        if ds:
            n_ann = bisect.bisect_left(ds, asof) - bisect.bisect_right(ds, lo_ann)
        # 同一公告日同一类型可能被多条公告重复计数：按 (date, type) 去重，一日一次
        seen = set()
        ev_score = 0.0
        for e in _events(s):
            d = e[0]
            t = e[1]
            if d >= asof:
                continue
            w = POLARITY.get(t)
            if not w:
                continue
            j = pos.get(d)
            if j is None:
                j = bisect.bisect_left(idx, d)   # 非交易日公告顺延到下一交易日起算
            age = g - j
            if not (0 <= age < W_EV):
                continue
            key = (j, t)                          # 同一交易日同一类型只计一次（多公告重复面）
            if key in seen:
                continue
            seen.add(key)
            ev_score += w * (2.718281828459045 ** (-age / EV_DECAY))
        out[s] = -float(n_ann) + K_EV * ev_score
    return out
