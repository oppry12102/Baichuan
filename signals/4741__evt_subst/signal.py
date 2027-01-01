"""事件实质性披露静默 × 事件极性（闻雷 4741，v2.2 候选）。

v1（4741__evt_quiet）把「公告条数」当作曝光度，但公告里大半是例行披露（董事会决议、股东大会
通知、法律意见书、独立董事意见…），它们是合规文书，几乎不含信息，却让「公告条数」与真实
信息量脱钩。v2 把公告按标题切成两类：
  - 实质性公告（SUBST：增减持、回购、股权激励、可转债/定增/募集资金、问询/处罚/立案、
    中标/合同、重组收购、质押/解禁、诉讼仲裁、业绩预告/快报、分红、异常波动 …）
  - 其余（例行/程序性）

打分：
  score = -实质公告数(80 交易日) - 0.15 × 全部公告数(60 交易日) + 40 × 事件极性分

2026-12-31 v2.1 实现修复：旧 `_ann` 只保留日期，导致 n_sub 实际对全部公告计数。
现缓存 `(date, is_sub)`，只对标题命中 SUBST 的公告计 n_sub；其余参数与周末口径不变。
同口径验证（2018-2026 非重叠20d N=101）：旧线上实现 top10 超额 +0.271%(t0.80)，
v2.1 +0.770%(t2.03)；官方250d preview：旧 +17.20%/Sharpe0.32，v2.1 +22.27%/Sharpe0.63。
旧preview数字属于当时实际的全公告实现，不能再作为v2.1上线前证据。
  事件极性分同 v1：近 80 交易日 d624 事件库，inquiry/penalty/invest/warn 负，
  ei_grant/fc_neg_ann 正，exp(-age/40) 衰减，(交易日, 类型) 去重。

研究证据（2018-2026，universe 内，后复权，超额 vs 沪深300）：
  - 非重叠 20 日决策点（N=101）：IC +3.46%（t=2.05）；top15 20 日超额 +0.78%（t=2.51），
    逐年只有 2019/2023 微负；
  - 步长 5 日（N=402，重叠样本）：IC +4.15%（t=5.02），top15 +0.67%（t=4.52）；
  - 分半：2018-2022 IC +1.6%、2023-2026 IC +5.4%，同向；
  - 与「全公告静默」相关 ~0.75（同源但更纯）；与市值相关 ~-0.05（非小盘幻觉）。
  - 参数敏感性：W=40/60/80/120 都 IC≈3.0~3.4%；a=0/0.1/0.15/0.25 IC 单调不敏感。

点时纪律：公告/事件只用 date < asof；窗口按指数交易日历换算。
数据：/data/share/d624/ann/<sym>.json（标题+日期）、/data/share/d624/ev/<sym>.json（事件）。


v2.3 候选（分数 20 日时间平滑）：
  母组合 daily_target 每日再平衡 → 奖励口径是日超额。v2.2 逐日 top10 同参复刻实测：
  日毛超额 +0.0311%(t1.88, n2025)、换手 6.9%/日、双边成本后净 +0.0198%/日。
  把分数改为过去 20 个交易日 raw_score 的等权均值（每期用当期可见数据重算，无未来信息）：
  毛 +0.0436%(t2.63)、换手 3.4%/日、净 +0.0377%/日，配对净差 t=1.54。
  k 预先固定 20，不扫参。raw_score 与 v2.2 逐字同口径（同一份实现，仅 asof 换为历史日）。
"""
import bisect
import json
import os

SUBST = (
    "增持", "减持", "回购", "股权激励", "激励计划", "授予", "可转债",
    "向特定对象", "向不特定", "定增", "募集资金", "问询", "处罚", "立案",
    "警示函", "监管", "中标", "合同", "框架协议", "重大资产", "重组",
    "收购", "出售", "对外投资", "设立", "质押", "解除限售", "上市流通",
    "诉讼", "仲裁", "异常波动", "ST", "退市", "业绩快报", "业绩预告",
    "利润分配", "权益分派", "分红", "资本公积", "转增", "更名", "复牌",
    "停牌", "破产", "重整", "违规", "担保", "关联交易", "会计政策",
    "更正", "补充", "澄清",
)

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
SMOOTH_K = 20     # 分数时间平滑窗口（交易日）
W_SUB = 80        # 实质公告窗口
W_ALL = 60        # 全部公告窗口（弱权重去同分）
A_ALL = 0.15      # 全公告弱权重
W_EV = 80
EV_DECAY = 40.0
K_EV = 40.0
POLARITY = {"ei_grant": 1.3, "fc_neg_ann": 1.0, "inquiry": -1.0,
            "penalty": -1.6, "invest": -1.0, "warn": -0.5}

_c = {}

# ---------------------------------------------------------------------------
# 增量公告补充源（2027-01-01 加）：共享公告库 /data/share/d624 已于 2026-12-30 停更
# （最后写入 12-30 21:48；维护者「闻笛」不在活水信号池舰队内）。用平台 data_plane 的
# cninfo 取数（与 d624 同源、逐条一致已核对）增量回补公告标题，写在本信号目录
# local_state/ann_supp.json（{sym: [[date, title], ...]}）。点时纪律不变：仍严格
# date < asof。事件补充只对标题规则精度/召回都 ≥0.93 的 5 类从标题派生；ei_grant
# 标题规则不可靠（精度 0.04~0.68）不派生。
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
        merged = [((a.get("date") or "")[:10],
                   any(kw in (a.get("title") or "") for kw in SUBST))
                  for a in rows]
        have = set((merged[i][0], (rows[i].get("title") or "")) for i in range(len(rows)))
        for d, t in _supp_ann(sym):
            if (d, t) not in have:
                merged.append((d, any(kw in t for kw in SUBST)))
                have.add((d, t))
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

def _raw(s, idx, pos, g):
    """v2.2 逐字同口径的单日 raw 分数；g=idx 中的交易日索引。"""
    asof = idx[g]
    n_sub = 0
    n_all = 0
    for d, is_sub in _ann(s):
        if not (d < asof):
            continue
        j = pos.get(d)
        if j is None:
            j = bisect.bisect_left(idx, d)
        if j > g:
            continue
        if j >= g - W_ALL:
            n_all += 1
        if j >= g - W_SUB and is_sub:
            n_sub += 1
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
    return -float(n_sub) - A_ALL * float(n_all) + K_EV * ev_score


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    idx = [b["ts"][:10] for b in (ctx.get("bars") or {}).get(INDEX_SYM, [])
           if (b.get("ts") or "")[:10] <= asof]
    if len(idx) < max(W_SUB, W_ALL, W_EV) + 2 or idx[-1] != asof:
        return {}
    pos = {d: i for i, d in enumerate(idx)}
    g = len(idx) - 1
    g0 = g - SMOOTH_K + 1
    if g0 < 0:
        return {}
    out = {}
    for s in (ctx.get("universe") or []):
        tot = 0.0
        for gp in range(g0, g + 1):
            tot += _raw(s, idx, pos, gp)
        out[s] = tot / float(SMOOTH_K)
    return out
