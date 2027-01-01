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


v3.2 候选（分数 20 日时间平滑）：
  母组合 daily_target 每日再平衡 → 奖励口径是日超额。v3.1 逐日 top10 同参复刻实测换手
  6.9%/日（单边）、日超额 +0.0311%(t1.89, n2025)、按单边成本 0.056% 年拖累≈1.9%。
  这里把分数改为过去 20 个交易日 raw_score 的等权均值（每期都用当期可见数据重算，
  无未来信息）：换手 3.3%/日、年拖累≈0.74%、日净超额 +0.0434%/日（t 提升，配对 vs v3.1
  t=1.84 / NW(5) t=2.00，n=2006；分半同向）。滑窗口固定 20、不加权，不扫参。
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

SMOOTH_K = 20       # 分数时间平滑窗口（交易日）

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


# ---------------------------------------------------------------------------
# 增量公告补充源（2027-01-01 加）：共享公告库 /data/share/d624 已于 2026-12-30 停更
# （最后写入 12-30 21:48；其维护者「闻笛」不在活水信号池 6 人舰队内）。我自己用平台
# data_plane 的 cninfo 取数（与 d624 同源、逐条一致已核对）增量回补公告标题，写在本信号
# 目录的 local_state/ann_supp.json（{sym: [[date, title], ...]}）。
# 点时纪律不变：仍严格 date < asof（与 d624 完全同口径），未来函数对照可复验。
# 事件补充：只对「标题规则精度/召回都 ≥0.93」的 5 类(立案/处罚/警示函/问询/预亏预减)
# 从标题派生；ei_grant 标题规则精度仅 0.04~0.68（不可靠），不派生（留待 d624 若恢复）。
_SUPP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local_state", "ann_supp.json")
_SUPP = None
_EV_TITLE_RULES = (
    ("invest", ("立案",)),
    ("penalty", ("行政处罚", "处罚决定书", "处罚事先告知")),
    ("warn", ("警示函",)),
    ("inquiry", ("问询",)),
    ("fc_neg_ann", ("预亏", "预减")),
)


def _supp():
    global _SUPP
    if _SUPP is None:
        try:
            _SUPP = json.load(open(_SUPP_PATH))
        except Exception:
            _SUPP = {}
    return _SUPP


def _supp_ann(sym):
    return [((a[0] or "")[:10], a[1] or "") for a in (_supp().get(sym) or [])]


def _supp_events(sym):
    """从补充公告标题派生的 5 类事件 [[date, type, score], ...]（与 d624 ev 三列同格式）。"""
    out = []
    byd = {}
    for d, t in _supp_ann(sym):
        byd.setdefault(d, []).append(t)
    for d, titles in byd.items():
        for tp, kws in _EV_TITLE_RULES:
            if any(any(k in x for k in kws) for x in titles):
                out.append([d, tp, -1 if tp in ("invest", "penalty", "warn", "inquiry") else 1])
    return out


def _ann(sym):
    k = ("a", sym)
    if k not in _c:
        rows = []
        try:
            rows = json.load(open(os.path.join(ANN_DIR, sym + ".json")))
        except Exception:
            rows = []
        merged = [((a.get("date") or "")[:10], _norm(a.get("title") or ""))
                  for a in rows]
        have = {(d, kk) for d, kk in merged}
        for d, t in _supp_ann(sym):
            kk = _norm(t)
            if (d, kk) not in have:
                merged.append((d, kk))
                have.add((d, kk))
        _c[k] = merged
    return _c[k]


def _events(sym):
    k = ("e", sym)
    if k not in _c:
        rows = []
        try:
            rows = json.load(open(os.path.join(EV_DIR, sym + ".json"))).get("ev") or []
        except Exception:
            rows = []
        out = list(rows)
        have = {(str(e[0])[:10], e[1]) for e in rows}
        for e in _supp_events(sym):
            if (e[0], e[1]) not in have:
                out.append(e)
                have.add((e[0], e[1]))
        _c[k] = out
    return _c[k]


def _prepare(ctx):
    """返回 (asof, cal, g)；cal=完整交易日历（只读日期键，严格截到 asof）。"""
    asof = (ctx.get("asof") or "")[:10]
    visible = [b["ts"][:10] for b in (ctx.get("bars") or {}).get(INDEX_SYM, [])
               if (b.get("ts") or "")[:10] <= asof]
    if not visible or visible[-1] != asof:
        return None
    cal = _calendar(ctx)
    g = bisect.bisect_right(cal, asof) - 1
    if g < max(W_NEW, W_EV) + 2 or cal[g] != asof:
        return None
    return asof, cal, g


def _ft_list(sym, cal, pos):
    """每股票的「首次披露」事件表 [(j, v)]；j=交易日索引，v=首个可见决策日索引。"""
    k = ("ft", sym)
    if k not in _c:
        out = []
        recs = []
        for d, kk in _ann(sym):
            j = pos.get(d)
            if j is None:
                j = bisect.bisect_left(cal, d)
            recs.append((d, j, kk))
        recs.sort()
        last = {}
        for d, j, kk in recs:
            p = last.get(kk)
            if p is None or j - p > THR_NEW:
                out.append((j, bisect.bisect_right(cal, d)))
            last[kk] = j
        _c[k] = out
    return _c[k]


def _ev_groups(sym, cal, pos):
    """事件按 (交易日索引, 类型) 去重后的 [(j, v, w)]；v=首个可见决策日索引。"""
    k = ("evg", sym)
    if k not in _c:
        grp = {}
        for e in _events(sym):
            d = (e[0] or "")[:10]
            t = e[1]
            w = POLARITY.get(t)
            if not w:
                continue
            j = pos.get(d)
            if j is None:
                j = bisect.bisect_left(cal, d)
            v = bisect.bisect_right(cal, d)
            key = (j, t)
            if key not in grp or v < grp[key][1]:
                grp[key] = (w, v)
        _c[k] = [(j, wv[1], wv[0]) for (j, t), wv in grp.items()]
    return _c[k]


def factor(ctx):
    prep = _prepare(ctx)
    if not prep:
        return {}
    asof, cal, g = prep
    pos = {d: i for i, d in enumerate(cal[:g + 1])}
    L = SMOOTH_K
    g0 = g - L + 1
    if g0 < 0:
        return {}
    out = {}
    for s in (ctx.get("universe") or []):
        acc = [0.0] * L
        for j, v in _ft_list(s, cal, pos):
            if j > g:
                break
            lo = max(j, v, g0)
            hi = min(g, j + W_NEW)
            for gp in range(lo, hi + 1):
                acc[gp - g0] += -1.0 - DECAY_A * (2.718281828459045 ** (-(gp - j) / DECAY_W))
        for j, v, w in _ev_groups(s, cal, pos):
            if j > g:
                continue
            lo = max(j, v, g0)
            hi = min(g, j + W_EV - 1)
            for gp in range(lo, hi + 1):
                acc[gp - g0] += K_EV * w * (2.718281828459045 ** (-(gp - j) / EV_DECAY))
        out[s] = sum(acc) / L
    return out
