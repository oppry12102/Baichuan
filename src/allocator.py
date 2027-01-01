#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stock-live 资金权重分配：连续 Fixed Share（无 20 日硬门、弱者火种不死、强者上浮）。

输入：上一期权重 w_prev、各信号前向逐日超额收益序列 ex_rets（真实子组合相对沪深300 已实现）、
     当期活跃信号集合 active_keys（非 leak、运行正常）。
规则（全部参数在 config.json fixed_share 公开可调）：
  1) 新信号初始权重 = 1/N_active 等权并入池（m = n_new / N_total 混合保持总和 1）；
  2) 对每个有 ≥1 个前向收益日的信号：s = 最近 smooth 日超额收益均值，
     r_z = s / max(sd(最近 z_window 个平滑值), ret_scale_floor)；
     前向不足 1 日的新信号取当前池 r_z 的均值（中性起步，不因第一天现金未建仓被罚）；
  3) 调 src/fixed_share.py 官方 step（指数倾斜 + α 火种等权回灌，α 默认 0.15）；
  4) cap_weights 单信号软顶 max_single（默认 0.15），leak_suspect 信号不进母组合资金权重
     （其前向账本照常独立运行，修好代码下一轮自动恢复参与，不删号、不审批）。
"""
import math
import os
import sys

import common as C

if os.path.join(C.BASE, "src") not in sys.path:
    sys.path.insert(0, os.path.join(C.BASE, "src"))
import fixed_share as fs  # noqa: E402


def scale_r(smooth_hist, cur, cfg, cold_floor=None):
    """r_z 尺度化。

    稳态（自历史平滑序列 >= 5 点）：cur / max(自序列 sd, floor*0.5)。
    冷启动（< 5 点）：cur / max(floor, cold_floor)。cold_floor 由调用方传
    「当期跨信号 ex_ret 截面 sd」——池子首日/新信号只有 1 天样本时，自 sd 不可得，
    旧实现固定除 ret_scale_floor=0.004（实测 1 日 ex_ret 截面 sd ≈ 0.0098，
    等于把 1 天噪声的 |r_z| 放大约 2.4 倍、权重马太效应被首日噪声主导）。
    810f mail#3487 2027-01-01 指出（12-31 实测：live max r_z 4.68 / Neff 13.0 /
    top5 0.553 → 改用截面 sd 后 max 1.92 / Neff 19.3 / top5 0.396）。
    """
    z_window = int(cfg.get("z_window", 20))
    floor = float(cfg.get("ret_scale_floor", 0.004))
    xs = list(smooth_hist[-z_window:])
    n = len(xs)
    if n >= 5:
        m = sum(xs) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in xs) / max(1, n - 1))
        return cur / max(sd, floor * 0.5, 1e-6)
    cf = max(floor, float(cold_floor or 0.0))
    return cur / cf


def compute_capital_weights(w_prev, ex_rets_by_key, active_keys, fs_cfg=None, leak_excluded=None):
    """返回 (w_active_normalized, detail_by_key)。

    ex_rets_by_key: {k: [日超额收益 ...（时间升序）]}
    active_keys: 有资格参与母组合资金分配的信号集合（非 leak）。
    w_prev: 上期完整权重 dict（可以包含非活跃键，内部自动归一）。
    """
    fs_cfg = fs_cfg or {}
    alpha = float(fs_cfg.get("alpha", 0.15))
    smooth = max(1, int(fs_cfg.get("smooth", 5)))
    max_single = float(fs_cfg.get("max_single", 0.15))
    keys = sorted(set(active_keys))
    n = len(keys)
    if n == 0:
        return {}, {}
    w_old = {k: max(0.0, float((w_prev or {}).get(k, 0.0) or 0.0)) for k in keys}
    # 新加入键给等权起步；老键按比例缩到 (1 - m_new)，m_new = 新键数 / 总键数
    old_present = [k for k in keys if k in (w_prev or {})]
    n_new = n - len(old_present)
    if n_new <= 0:
        tot = sum(w_old.values())
        w_cur = {k: (w_old[k] / tot if tot > 0 else 1.0 / n) for k in keys}
    else:
        m_new = min(1.0, n_new / float(n))
        if old_present:
            tot_old = sum(w_old[k] for k in old_present)
            if tot_old <= 0:
                w_cur = {k: 1.0 / n for k in keys}
            else:
                w_cur = {k: (w_old[k] / tot_old * (1.0 - m_new) if k in old_present else m_new / n_new)
                         for k in keys}
        else:
            w_cur = {k: 1.0 / n for k in keys}

    r_z = {}
    raw_r = {}
    s_list_for_mean = []
    computed = {}
    for k in keys:
        xs = [float(x) for x in (ex_rets_by_key.get(k) or []) if x is not None]
        if not xs:
            continue
        tail = xs[-smooth:]
        sm = sum(tail) / len(tail)
        raw_r[k] = sm
        computed[k] = xs
    # 冷启动分母（810f mail#3487）：自序列不足 5 点时旧实现固定除 ret_scale_floor=0.004，
    # 但 1 日均超额（=首日平滑值，未除 √k）的截面 sd 实测 ≈0.0098 → 首日 |r_z| 被放大约
    # 2.4 倍（理论 √5≈2.24：稳态分母是 5 日平滑的尺度 σ/√5≈0.0044，首日却是 σ）。
    # 修法：cold 分母 = 当期跨信号「日超额」截面 sd / √k，k=该信号平滑尾窗实际天数
    # （min(len(xs),smooth)）——k=1 时即 σ（首日），k=5 时 σ/√5 与稳态自 sd 同量级。
    # 仍以 max(ret_scale_floor, ·) 兜底；跨信号只有 1 个有效样本时 cs_sd=0 退回 floor。
    cold_mode = str(fs_cfg.get("cold_start_scale") or "cs_sd").lower()
    cs_sd = 0.0
    if cold_mode == "cs_sd":
        _day_last = [float(xs[-1]) for xs in computed.values() if xs]
        if len(_day_last) >= 2:
            _m = sum(_day_last) / len(_day_last)
            _v = sum((x - _m) ** 2 for x in _day_last) / (len(_day_last) - 1)
            cs_sd = math.sqrt(_v) if _v > 0 else 0.0
    cold_floor = cs_sd if cs_sd > 0 else None
    # 先算每个有收益信号相对自身历史的尺度，再做横截面尺度校准（zscore 不减均值）
    # 注：用固定波动率下限归一保证跨信号尺度可比、方向纯粹由收益水平决定
    tmp_rz = {}
    basis = {}
    for k, xs in computed.items():
        hist_s = []
        for i in range(1, len(xs) + 1):
            seg = xs[max(0, i - smooth):i]
            hist_s.append(sum(seg) / len(seg))
        sm = hist_s[-1]
        k_days = max(1, min(len(xs), smooth))
        denom_cold = (cold_floor / math.sqrt(k_days)) if cold_floor else None
        tmp_rz[k] = scale_r(hist_s[:-1], sm, fs_cfg, cold_floor=denom_cold)
        basis[k] = ("self_sd" if len(hist_s[:-1]) >= 5
                    else ("cs_sd_k%d" % k_days if denom_cold else "floor"))
    if tmp_rz:
        mean_rz = sum(tmp_rz.values()) / len(tmp_rz)
    else:
        mean_rz = 0.0
    for k in keys:
        r_z[k] = tmp_rz.get(k, mean_rz)

    w_next = fs.step(w_cur, r_z, {"alpha": alpha, "eta": float(fs_cfg.get("eta", 1.2))})
    # 先归一再软顶（cap_weights 返回总和保持 1 的权重）
    w_capped = fs.cap_weights(w_next, max_single=max_single)
    tot = sum(w_capped.values()) or 1.0
    w_final = {k: v / tot for k, v in w_capped.items()}
    detail = {k: {"w_before": round(w_next[k], 6), "w_after": round(w_final[k], 6),
                  "r_z": round(r_z[k], 4), "mean_ex_smooth": round(raw_r[k], 6) if k in raw_r else None,
                  "n_ret_days": len(ex_rets_by_key.get(k) or []),
                  "scale_basis": basis.get(k),
                  "cold_scale": (round(cold_floor / math.sqrt(max(1, min(len(computed[k]), smooth))), 6)
                                 if k in computed and basis.get(k, "").startswith("cs_sd") else None),
                  "cs_daily_sd": round(cs_sd, 6) if cs_sd else None}
                 for k in keys}
    return w_final, detail


def synthesize_mother_target(w_active, target_portfolios, exposure=None, max_single_target=None):
    """母组合目标 = 各信号目标组合的纯资金加权平均：W_target = sum_i (w_i / sum(w)) * tp_i。

    自主决策原则：不再强行把敞口放大到固定 target_exposure——各信号在自己 meta 里决定的
    target_exposure / 持仓数量 / 空仓选择都如实体现在合成敞口中（默认各信号满配 0.92 时，合成即 0.92）。
    单票上限削顶保护放在 core 提交前按引擎实际 max_single_weight 执行，避免引擎整单拒收。
    """
    agg = {}
    wsum = sum(max(0.0, float(v)) for v in (w_active or {}).values())
    if wsum <= 0:
        return {}
    for k, w in w_active.items():
        tp = target_portfolios.get(k) or {}
        wn = max(0.0, float(w)) / wsum
        for s, sw in tp.items():
            if sw and float(sw) > 0:
                agg[s] = agg.get(s, 0.0) + wn * float(sw)
    return {s: round(v, 8) for s, v in agg.items() if v > 1e-6}


def target_exposure_zero(x):
    return x is None or float(x) <= 0
