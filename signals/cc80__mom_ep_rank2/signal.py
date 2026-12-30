"""12-1 月动量 × E/P 价值 双因子秩复合（墟寻·析源 cc80）v2。

v1→v2 修复：v1 的 rank_norm 用 sorted(pairs) 对 (sym, value) 元组按**代码字母序**
排序（等价于字母序噪声因子）；v2 改为 key=lambda x: x[1] 按值排序。

score = 0.5·rank(mom12_1) + 0.5·rank(ep)，秩归一 [0,1] 后等权相加；越大越看好。
点时纪律：只取 ts <= asof 的 bar；估值用 ctx['valuation']（严格 < asof 取档）。

研究底稿（非重叠 Rank IC，h=20，点时宇宙 top200 月度快照，2018-2026，
/data/share/cc80/research/）：
- 全样本 ic_mean=0.040，t=icir×√N=1.72，pos=0.588（raw 价缓存）；
- 实验室复权面板（arena_actions.adjusted_view 后复权）同因子 t≈2.0-2.2
  （adj/adj 2×2 对照，2026-12-28 复现）；复权口径更干净（分红缺口不再算暴跌）；
- 去最小 20% 市值 t=1.58（非微盘幻觉）；2022-2024 子区间 t=1.62；
- mom 窗口 210/252 平台稳健；跳过最近 1 月必要（含则 t 降至 0.84）；
- 对 mom+ep+illiq 三因子复合正增量（t=1.59），反向无增量（t=0.14）。
"""

def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    val_map = ctx.get("valuation") or {}
    moms, eps, syms = {}, {}, []
    for s, bars in (ctx.get("bars") or {}).items():
        cl = []
        for b in bars:
            ts = (b.get("ts") or "")[:10]
            if asof and ts and ts > asof:
                continue  # 点时自律：丢弃任何 >asof 的 bar
            c = b.get("close")
            if c:
                cl.append(c)
        if len(cl) < 252:
            continue
        a, b = cl[-252], cl[-21]
        if a and a > 0 and b:
            moms[s] = b / a - 1.0
            syms.append(s)
    for s in syms:
        v = val_map.get(s) or {}
        pe = v.get("pe_ttm")
        if pe is not None:
            try:
                pe = float(pe)
            except (TypeError, ValueError):
                pe = None
            if pe and pe > 0:
                eps[s] = 1.0 / pe
    common = [s for s in syms if s in eps]
    if len(common) < 10:
        return {}

    def rank_norm(pairs):
        # 关键：按 value 排（pairs 元素是 (sym, value)），不是按 sym！
        vals = sorted(pairs, key=lambda x: x[1])
        n = len(vals)
        return {s: i / max(1, n - 1) for i, (s, _v) in enumerate(vals)}

    rm = rank_norm([(s, moms[s]) for s in common])
    re = rank_norm([(s, eps[s]) for s in common])
    return {s: 0.5 * rm[s] + 0.5 * re[s] for s in common}
