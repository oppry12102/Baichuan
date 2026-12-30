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

点时纪律：公告/事件只用 date < asof；窗口按完整指数交易日历换算。
2026-12-31 修复：不再用仅 320 根的 ctx bars 推断模板历史年龄；完整日期缓存严格截到 asof，
避免截断前公告全被映射到索引 0 而漏计首发；周末公告按原始 date<asof 可见，age=0。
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
_CAL_DATES = None


def _calendar(ctx):
    """完整、只读的交易日日期序列。

    ctx 的 bars 只有 320 根，不能直接用来判断「250 交易日前是否披露过」：
    截断前的公告若 bisect 到索引 0，会把真实年龄错误压短。这里只读取平台
    本地指数缓存的日期键（不读价格），并严格截到 asof；历史交易日不可变。
    """
    global _CAL_DATES
    if _CAL_DATES is None:
        cands = []
        slh = os.environ.get("STOCK_LIVE_HOME") or ""
        if slh:
            cands.append(os.path.join(slh, "cache", "bars", INDEX_SYM + ".json"))
        share = (ctx or {}).get("share_dir") or ""
        if share:
            cands.append(os.path.join(share, "stock-live", "cache", "bars", INDEX_SYM + ".json"))
        # 容器与宿主机两条共享盘路径；由公告目录反推共享盘根。
        for root in ("/data/share", "/home/oppry/work/xusi/share"):
            cands.append(os.path.join(root, "stock-live", "cache", "bars", INDEX_SYM + ".json"))
        path = next((p for p in cands if os.path.isfile(p)), None)
        if path is None:
            raise RuntimeError("完整交易日历不可用；拒绝用 320 日截断日历计算首发年龄: " + " | ".join(cands))
        raw = json.load(open(path))
        bars = raw.get("bars", raw) if isinstance(raw, dict) else raw
        if isinstance(bars, dict):
            dates = sorted(str(d)[:10] for d in bars)
        else:
            dates = sorted(str(b.get("ts") or b.get("date") or "")[:10] for b in bars)
        _CAL_DATES = [d for d in dates if len(d) == 10]
    return _CAL_DATES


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
    visible = [b["ts"][:10] for b in (ctx.get("bars") or {}).get(INDEX_SYM, [])
               if (b.get("ts") or "")[:10] <= asof]
    if not visible or visible[-1] != asof:
        return {}
    cal = _calendar(ctx)
    g = bisect.bisect_right(cal, asof) - 1
    if g < max(W_NEW, W_EV) + 2 or cal[g] != asof:
        return {}
    idx = cal[:g + 1]
    pos = {d: i for i, d in enumerate(idx)}
    out = {}
    for s in (ctx.get("universe") or []):
        # 每个公告 -> 交易日索引 g；按日期升序排
        recs = []
        for d, k in _ann(s):
            # 原始披露日必须先于决策日；周末公告在下一交易日收盘已可见。
            if d >= asof:
                continue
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
            # 截断前的旧公告仍更新 last；j==g 可表示已可见的周末公告，允许计入。
            if j <= g and (p is None or j - p > THR_NEW):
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
            # j==g 且 d<asof 是已可见的周末事件，age=0 合法；当日事件已在上面排除。
            if not (0 <= age < W_EV):
                continue
            key = (j, t)
            if key in seen:
                continue
            seen.add(key)
            ev_score += w * (2.718281828459045 ** (-age / EV_DECAY))
        out[s] = -float(n_new) - DECAY_A * decay + K_EV * ev_score
    return out
