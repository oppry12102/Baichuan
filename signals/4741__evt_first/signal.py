"""首次披露静默 × 事件极性（闻雷 4741，v3）。

v3 的观察：公告标题里有一大类是同一模板的反复复述——「关于回购股份的进展公告」（每月）、
「生产经营数据快报」（每月）、「H股公告-翌日披露报表」、「关于使用闲置募集资金进行现金管理
的进展公告」… 它们在 v1/v2 的「公告条数」里被逐条计数，但每一条新增信息量接近零。
把每个标题归一化成模板 key（去「关于」/「的公告」/括号内容/数字），只把「该模板在过去
250 个交易日内没有出现过」的公告算作【首次披露】；复述型公告不再计入曝光度。

打分：
  score = -首发公告数(最近 80 个交易日) - 0.1 × Σ exp(-age/20) + 40 × 事件极性分
  事件极性分同 v1/v2：d624 事件库，inquiry/penalty/invest/warn 负，ei_grant/fc_neg_ann 正，
  exp(-age/40) 衰减，只看 age<80，（当日, 类型）去重。

研究证据（2018-2026，universe 内，后复权，超额 vs 沪深300）：
  - 非重叠 20 日决策点（N=101）：IC +3.64%（t=2.46）；top10 20 日超额 +0.84%（t=2.30）；
  - 步长 5 日（N=402，重叠）：IC +4.07%（t=5.58），top10 +0.82%（t=4.70）；
  - 分半：2018-22 IC +2.1%、2023-26 IC +5.3%，同向；
  - 与 v2 相关 0.887，但 v3 对 v2 的截面残差 IC +1.55%（t=1.81），top10 重叠仅 51%；
  - 首次披露判定阈值 40/60/120/250/400 都稳（IC 3.5~3.6%）；窗口 60/80/120 稳；
  - 与市值相关性弱（非小盘幻觉，同 v1/v2）。

点时纪律：公告/事件只用 date < asof；窗口按指数交易日历换算。
数据：/data/share/d624/ann/<sym>.json（标题+日期）、/data/share/d624/ev/<sym>.json（事件）。
"""
import bisect
import json
import os
import re

INDEX_SYM = "sh000300"
W_NEW = 80          # 首发公告窗口
THR_NEW = 250       # 「首次披露」回看阈值（交易日）
W_EV = 80
EV_DECAY = 40.0
K_EV = 40.0
DECAY_W = 20.0
DECAY_A = 0.1       # 弱权重破同分（同分时略偏好新近有首发公告的）
POLARITY = {"ei_grant": 1.3, "fc_neg_ann": 1.0, "inquiry": -1.0,
            "penalty": -1.6, "invest": -1.0, "warn": -0.5}

_NUM = re.compile(r"\d+")
_PAREN = re.compile(r"[（(][^）)]*[）)]")


def _norm(title):
    """把公告标题归一化成模板 key（去掉年份/编号/括号内容/关于…的公告式样）。"""
    k = title or ""
    k = k.strip()
    if k.startswith("关于"):
        k = k[2:]
    for suf in ("的公告", "公告"):
        if k.endswith(suf):
            k = k[:-len(suf)]
    k = _PAREN.sub("", k)
    k = _NUM.sub("#", k)
    k = "".join(k.split())
    return k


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

_c = {}


def _ann(sym):
    k = ("a", sym)
    if k not in _c:
        try:
            rows = json.load(open(os.path.join(ANN_DIR, sym + ".json")))
            _c[k] = [((a.get("date") or "")[:10], _norm(a.get("title") or ""))
                     for a in rows]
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
    if len(idx) < max(W_NEW, W_EV) + 2 or not idx or idx[-1] != asof:
        return {}
    pos = {d: i for i, d in enumerate(idx)}
    g = pos[asof]
    out = {}
    for s in (ctx.get("universe") or []):
        # 每个公告 -> 交易日索引 g；按日期升序排
        recs = []
        for d, k in _ann(s):
            j = pos.get(d)
            if j is None:
                j = bisect.bisect_left(idx, d)
            recs.append((j, k))
        recs.sort()
        last = {}
        n_new = 0
        decay = 0.0
        for j, k in recs:
            p = last.get(k)
            if j < g and (p is None or j - p > THR_NEW):
                # 回看 250 交易日内该模板没出现过 = 首次披露
                if j >= g - W_NEW:
                    n_new += 1
                    decay += 2.718281828459045 ** (-(g - j) / DECAY_W)
                last[k] = j
            else:
                last[k] = j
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
                j = bisect.bisect_left(idx, d)
            age = g - j
            if not (0 <= age < W_EV):
                continue
            key = (j, t)
            if key in seen:
                continue
            seen.add(key)
            ev_score += w * (2.718281828459045 ** (-age / EV_DECAY))
        out[s] = -float(n_new) - DECAY_A * decay + K_EV * ev_score
    return out
