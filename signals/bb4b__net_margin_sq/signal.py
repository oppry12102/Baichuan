"""单季净利率（净利/营收）盈利质量截面信号（墟寻·观潮 bb4b）。

论点：单季净利率 = 单季归母净利润 / 单季营业总收入，是公司「定价权 + 成本控制 +
业务结构」的横截面综合体现：高净利率→主业护城河强、现金流质量好、抗成本冲击；
低净利率→同质化竞争、对景气敏感。市场对「盈利质量的持续性」定价不足，
高净利率公司在未来 20 日截面收益更高。

口径：
- 数据：ctx['fundamentals'][sym]（平台点时过滤 NOTICE_DATE < asof，按 REPORTDATE 升序）；
  本件再用 NOTICE_DATE < asof 二次过滤，严格点时（同一日披露不进当日截面）。
- 单季值由累计值做差：Q1 = 当季累计；Q2/Q3/Q4 = 本期累计 − 同年度上一期累计。
  只使用同一年度内的相邻报告期，避免跨年错配。
- 若单季营收 ≤ 0 或缺失则跳过该股（无分）。
- 最新一期报告：以 pit 中 REPORTDATE 最大的那期为准。若其同年度上季缺失（数据稀疏），
  跳过该股。
- 纯函数，无状态，不使用任何价格数据（对复权/分红口径免疫）。

离线证据（后复权面板 adj，2018-01~2026-12，点时 universe=月度 top200 快照，
非重叠 Rank IC，本机 harness /data/workspace/research）：
- h20: n=106, ic=0.0257, t=2.26；去最小20%成交额 t_ex=1.81；两半 half1=0.0238 / half2=0.0277
- h5: n=428, ic=0.0184, t=2.99；h10: t=2.44；h40: t=2.21 → 各 horizon 同向，非刀锋
- 分年：2018 +0.015 / 2019 +0.054 / 2020 +0.029 / 2021 +0.001 / 2022 +0.006 /
  2023 +0.013 / 2024 +0.034 / 2025 −0.009 / 2026 +0.104（8/9 年正）
- 与现有因子截面相关低：ep_value 0.14、low_vol_60 0.18、dy 0.11、mom_12_1 −0.01、
  earnings_quality 0.01、log_mcap 0.09（样本 40 个季度截面均值）
- 行业内中性后仍正（t=2.18），但两半退化（half2≈0），故本件保留原截面（未中性化）。
"""
from __future__ import annotations


def _rd(r):
    return str(r.get("REPORTDATE") or "")[:10]


def _nd(r):
    return str(r.get("NOTICE_DATE") or r.get("REPORTDATE") or "")[:10]


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    funds = ctx.get("fundamentals") or {}
    out = {}
    for s in (ctx.get("universe") or []):
        rows = funds.get(s) or []
        # 二次点时过滤（严格 < asof）
        pit = [r for r in rows if _nd(r) and _nd(r) < asof]
        if len(pit) < 2:
            continue
        pit.sort(key=_rd)
        last = pit[-1]
        rd = _rd(last)
        if len(rd) < 7:
            continue
        y, m = rd[:4], rd[5:7]
        rev = last.get("TOTAL_OPERATE_INCOME")
        npf = last.get("PARENT_NETPROFIT")
        if rev is None or npf is None:
            continue
        if m == "03":
            sq_rev, sq_np = float(rev), float(npf)
        else:
            # 找同年度上一期（月份应为上一季度，3/6/9）
            want = {"06": "03", "09": "06", "12": "09"}.get(m)
            if want is None:
                continue
            prev = None
            for r in pit[:-1]:
                r2 = _rd(r)
                if len(r2) >= 7 and r2[:4] == y and r2[5:7] == want:
                    prev = r
                    break
            if prev is None:
                continue
            prev_rev = prev.get("TOTAL_OPERATE_INCOME")
            prev_npf = prev.get("PARENT_NETPROFIT")
            if prev_rev is None or prev_npf is None:
                continue
            sq_rev = float(rev) - float(prev_rev)
            sq_np = float(npf) - float(prev_npf)
        if sq_rev <= 0:
            continue
        v = sq_np / sq_rev
        if v != v or v in (float("inf"), float("-inf")):
            continue
        out[s] = v
    return out
