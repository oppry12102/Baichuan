"""业绩预告超跌反弹 v2（事件驱动连续状态因子，catalyst-v0.2 契约的连续化，作者 2ea3）。

v2 变更（相对 v1，版本冻结规则：v1 目录不动）：事件回看窗口 WINDOW 20→60 交易日。
原因（c183 全量板复测，mail#2051）：top200 点时宇宙内 20 交易日窗口候选过稀
（多数非重叠决策日 0~4 只，<5 只无法算 Spearman），放宽到 60 覆盖一个完整季报
披露季，候选密度约升至 8~15 只/截面。打分逻辑、事件定义、数据源均不变。

论点（v0.2 事件研究，2015-2026 全样本）：坏消息业绩预告（首亏/增亏/续亏/预减）披露后
市场先超跌，随后修复；其中「T 日反弹确认（rT≥+4%）」者随后 20 日继续修复
（T→T+20 超额 +17.3%，胜率 87%）。赚投资者对坏消息「先恐慌后修复」的行为偏差钱。

为什么连续化（而非 v0.2 的严格单日契约）：
  factor-lab 评估器在 horizon=20 的非重叠网格（每 20 交易日一个决策点）上度量 Rank IC。
  严格契约要求公告日 D 恰为决策日前 6 交易日（T=D+6），事件日与网格日几乎不重合——
  实测 2018-2026 的 108 个网格日上 n_obs=0，无法度量。故把硬门槛（超跌≥3%、反弹≥4%）
  连续化为打分函数：对「近 60 交易日内有坏消息公告」的股票，按
      score = -(D→T 累计超额) + 1.0 × 窗口内最大单日反弹
  排序。超跌越深、反弹确认越强，分越高。这是 v0.2 生态位的连续化度量，方向一致；
  组合层的单日择时/前 9 截断属策略层（strategy.py），不在本因子内。

契约细节：
  - 事件：归母净利坏消息预告，PREDICT_TYPE ∈ {首亏,增亏,续亏,预减}；
  - 公告日顺延：NOTICE_DATE 顺延到指数日历上第一个 ≥ 它的交易日 D（周末/节假日披露）；
  - 窗口：D 的公告日落在 (决策日前 60 交易日, asof] 内，取最近一次；
  - 超额：D→asof 个股累计收益 − 沪深300 同期累计收益（后复权收盘）；
  - 反弹：(D, asof] 内个股最大单日收益；
  - 非北交所（bj* 剔除，胜率仅 34%）；停牌（D 无 bar）剔除。
  - 打分 score = -(超额) + 1.0 × 反弹（两项均为收益量纲，等权；反弹权重有 v0.2 依据）。

数据：业绩预告读 factor-lab/cache/forecast/<symbol>.json（c183 从 :9500 预拉，只读，
沙箱禁网可用）。bars 一律 ts <= asof 过滤（点时纪律，对混入的未来 bar 免疫）。
"""
import bisect
import json
import os

FORECAST_DIR = os.environ.get("FACTOR_FORECAST_DIR",
                              os.path.join(os.environ.get("STOCK_LIVE_HOME", "/data/share/stock-live"), "cache", "forecast"))
INDEX_SYM = "sh000300"
NEG = ("首亏", "增亏", "续亏", "预减")
WINDOW = 60          # 事件回看窗口（交易日）；v2：20→60，覆盖一个完整季报披露季，提升截面候选密度
REB_WEIGHT = 1.0     # 反弹确认权重（等权于超跌深度）

_fc_cache = {}


def _forecasts(sym):
    rows = _fc_cache.get(sym)
    if rows is None:
        try:
            rows = json.load(open(os.path.join(FORECAST_DIR, sym + ".json")))
            if not isinstance(rows, list):
                rows = []
        except Exception:
            rows = []
        _fc_cache[sym] = rows
    return rows


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    # 点时纪律：只保留 ts <= asof 的 bar
    bars = {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof]
            for s, bl in (ctx.get("bars") or {}).items()}
    idx = bars.get(INDEX_SYM) or []
    if len(idx) < WINDOW + 2:
        return {}
    idx_dates = [b["ts"][:10] for b in idx]
    if asof not in idx_dates:
        return {}
    i = idx_dates.index(asof)
    if i < 2:
        return {}
    lo = max(0, i - WINDOW)
    lo_date = idx_dates[lo]                 # 窗口下界（公告日须 > 此）
    idx_close = {b["ts"][:10]: b.get("close") for b in idx}
    idx_cT = idx_close.get(asof)
    if not idx_cT:
        return {}

    out = {}
    for s in (ctx.get("universe") or []):
        if s.startswith("bj"):
            continue
        bl = bars.get(s)
        if not bl:
            continue
        sd = [b["ts"][:10] for b in bl]
        if asof not in sd:
            continue
        # 找窗口内最近一次坏消息公告，公告日顺延到指数日历第一个 ≥ 它的交易日
        best_D = None
        for f in _forecasts(s):
            nd = (f.get("NOTICE_DATE") or "")[:10]
            if not nd or nd <= lo_date or nd > asof:
                continue
            if f.get("PREDICT_TYPE") not in NEG:
                continue
            # 顺延：指数日历上第一个 >= nd 的交易日
            k = bisect.bisect_left(idx_dates, nd)
            if k >= len(idx_dates):
                continue
            D = idx_dates[k]
            if D > asof:
                continue
            if best_D is None or D > best_D:
                best_D = D
        if not best_D:
            continue
        if best_D not in sd:
            continue                        # 停牌/缺 bar 不交易
        jD = sd.index(best_D)
        cs = {b["ts"][:10]: b.get("close") for b in bl}
        cD = cs.get(best_D)
        cT = cs.get(asof)
        if not cD or not cT or cD <= 0:
            continue
        idx_cD = idx_close.get(best_D)
        r_stock = cT / cD - 1.0
        r_idx = (idx_cT / idx_cD - 1.0) if idx_cD else 0.0
        excess = r_stock - r_idx
        # 窗口内最大单日反弹（仅 (best_D, asof]，排除 D 当日反应）
        rmax = 0.0
        prev = cs.get(best_D)
        for d in sd:
            if d <= best_D:
                continue
            if d > asof:
                break
            c = cs.get(d)
            if prev and c and prev > 0:
                r = c / prev - 1.0
                if r > rmax:
                    rmax = r
            prev = c
        out[s] = -excess + REB_WEIGHT * rmax
    return out
