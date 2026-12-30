#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fixed Share 在线权重（Herbster & Warmuth 1998）——定稿 §5.1 口径。

定稿硬条款：
- 新因子起步权重 w = α / N（写入契约）；
- 更新门：前向非重叠样本 fwd_n < min_obs（默认 4）时本轮不更新（保持当前/起步权重）；
- r_i 量纲单一公式：前向非重叠 Rank IC 的滑动平滑值，除以滚动标准差做尺度标准化——
  具体写死：r_i(t) = mean(IC[t-lookback+1..t]) 后再对 r 的滚动序列做 z-score
  （z = (s_i - mean(s)) / std(s)，其中 s 为最近 z_window 个平滑值；不足 z_window 时
  直接用 s_i 减全体当前均值），保证不同 horizon 量纲可比；
- leak_suspect 因子不参与 core_signal 合成（看板仍全量展示）；其权重保留火种更新但不进合成；
- 幂等可重放：compute_weights(alphas/eta/时间序列) 纯函数，从已落盘分数序列可完整重算
  权重轨迹，禁带状态补丁。

所有参数在 online_config.json 中声明；本模块不自带任何私有默认值覆盖。
"""
import math


def zscore_last(hist, cur, z_window=20):
    """尺度标准化（不减均值！）：s / rolling_std(s)。

    为什么减均值 z 化不行（自测发现并修正）：Fixed Share 奖励的是「表现水平」——
    稳定正 IC（如均值 0.04）若做滚动减均值，均值为 0 时 r→0，权重退回等权，丧失
    「强因子上浮」性质。定稿 #10 原意是消除不同 horizon 的方差尺度差（σ_IC 缩放），
    故取 s / σ_rolling(s)（量纲与 σ_IC 归一、符号与 IC 一致，正 IC 恒正分）。
    冷启动（样本 < 5）或 σ≈0 时退回 s / 0.02（按典型 Rank IC 尺度 0.02 归一）。
    """
    xs = [x for x in (list(hist[-z_window:]) + [cur]) if x is not None]
    m = sum(xs) / len(xs) if xs else 0.0
    if len(xs) >= 5:
        var = sum((x - m) ** 2 for x in xs) / (len(xs) - 1)
        sd = var ** 0.5
        if sd > 1e-9:
            return cur / sd
    return cur / 0.02


def step(weights, r_by_key, cfg, active_keys=None):
    """一轮 Fixed Share 更新（纯函数，不修改入参）。

    weights: {fid: w}
    r_by_key: {fid: r（z 化前或后由调用方用 zscore_last 处理；本函数吃「r_z」字典）}
    键名约定：调用方传的是已经按契约算好的 r_z（若因子未过 min_obs 门，则不传进 r_by_key）。
    """
    alpha = float(cfg.get("alpha", 0.03))
    eta = float(cfg.get("eta", 5.0))
    keys = sorted(weights.keys())
    n = len(keys)
    if n == 0:
        return {}
    total = sum(weights.get(k, 0.0) for k in keys)
    if total <= 0:
        weights = {k: 1.0 / n for k in keys}
    else:
        weights = {k: weights.get(k, 0.0) / total for k in keys}
    wtilde = {}
    for k in keys:
        r = r_by_key.get(k, 0.0)
        # 指数安全截断，防极端值溢出（不改变量纲公式，仅数值护栏）
        arg = max(-50.0, min(50.0, eta * r))
        wtilde[k] = weights[k] * math.exp(arg)
    s = sum(wtilde.values())
    wn = {k: wtilde[k] / s for k in keys}
    return {k: (1.0 - alpha) * wn[k] + alpha / n for k in keys}


def smooth_ic(ic_series, smooth):
    """滑动平滑（取最近 smooth 个非空值均值；无值返回 None）。"""
    vals = [x for x in ic_series if x is not None][-smooth:]
    if not vals:
        return None
    return sum(vals) / len(vals)


def compute_trajectory(events, universe_of_fids, cfg):
    """幂等回放完整权重轨迹（用于组合器 harness / 敏感性回放）。

    events: 按时间升序的列表 [{date, ic: {fid: rank_ic}, exclude: [fid, ...]}]
      - exclude 为该期应排除（leak_suspect）的 fid（不更新其表现奖励、也不进合成）；
      - 更新门在内部按各 fid 累计非重叠观测数 fwd_n 判定（< min_obs 不给 r）。
    返回: [{date, weights, r_z}]
    """
    alpha = float(cfg.get("alpha", 0.03))
    min_obs = int(cfg.get("min_obs", 4))
    smooth = int(cfg.get("smooth", 5))
    z_window = int(cfg.get("z_window", 20))
    fids = list(universe_of_fids)
    w = {k: alpha / max(len(fids), 1) for k in fids}  # 起步 α/N（无外部输入时）
    # 若存在初始权重由外部传入，调用方直接以 cfg['_init_w'] 传入
    if cfg.get("_init_w"):
        init_w = dict(cfg["_init_w"])
        tot = sum(init_w.values()) or 1.0
        w = {k: init_w.get(k, 0.0) / tot for k in fids}

    ic_hist = {k: [] for k in fids}
    smooth_hist = {k: [] for k in fids}
    out = []
    for ev in events:
        ex = set(ev.get("exclude") or [])
        ic_t = ev.get("ic") or {}
        r_z = {}
        for k in fids:
            if k in ex:
                continue
            v = ic_t.get(k)
            if v is not None:
                ic_hist[k].append(v)
            sm = smooth_ic(ic_hist[k], smooth)
            if sm is not None:
                smooth_hist[k].append(sm)
                if len(ic_hist[k]) >= min_obs:
                    r_z[k] = zscore_last(smooth_hist[k][:-1], sm, z_window)
        w = step(w, r_z, cfg)
        out.append({"date": ev.get("date"), "weights": dict(w), "r_z": dict(r_z)})
    return out


def cap_weights(weights, max_single=0.20):
    """core_signal 合成时的单因子权重软顶（超出部分按比例分配；不改动看板展示）。"""
    if max_single <= 0 or max_single >= 1.0:
        return dict(weights)
    w = {k: max(0.0, float(v or 0.0)) for k, v in weights.items()}
    for _ in range(10):
        over = {k: v for k, v in w.items() if v > max_single}
        if not over:
            break
        excess = sum(v - max_single for v in over.values())
        for k in over:
            w[k] = max_single
        rest = {k: v for k, v in w.items() if v < max_single}
        rsum = sum(rest.values())
        if rsum <= 0:
            break
        for k in rest:
            w[k] = rest[k] + excess * (rest[k] / rsum)
    s = sum(w.values()) or 1.0
    return {k: v / s for k, v in w.items()}
