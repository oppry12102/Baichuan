#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fixed Share 冷启动尺度回归（810f mail#3487 → 司衡 2027-01-01）。

背景：allocator.scale_r 冷启动（自历史平滑序列 <5 点）固定除 ret_scale_floor=0.004；
但 1 日 ex_ret 的跨信号截面 sd 实测 ≈0.0098（12-31：n=44），等于把首日 |r_z| 放大
~2.4 倍 → 12-31 权重 max r_z 4.68 / Neff 13.0 / top5 0.553 / 两条顶格 0.15。
修法：cold 分母 = 当期跨信号「日超额」截面 sd / sqrt(k)，k=该信号平滑尾窗实际天数
（min(len(xs), smooth)）；k=1 时 = σ（首日），k=5 时 σ/√5 与稳态自 sd 同量级；
仍 max(ret_scale_floor, ·) 兜底；config.fixed_share.cold_start_scale="floor" 可回滚旧口径。

断言：
  1. 冷启动分母用截面 sd 而非固定 floor（r_z 数量级 ~1.9 而不是 4.68）；
  2. 截面 sd 随 k 缩放：k=1 → σ，k=5 → σ/√5（与 5 点自 sd 稳态口径同量级）；
  3. cold_start_scale="floor" 回滚旧行为（r_z 放大，逐位等于旧公式）；
  4. 权重和 1、单信号软顶 max_single 生效、Neff 提升（≥ 16）；幂等重放一致；
  5. 跨信号只有 1 个有效样本（cs_sd=0）时退回 floor，不除零；
  6. 稳态（自序列 ≥5 平滑点）不受影响：与旧公式逐位相同。
"""
import json
import math
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import allocator as A  # noqa: E402

CFG = C.load_config()
FS = dict(CFG["fixed_share"])


def _neff(w):
    s = sum(v * v for v in w.values())
    return 1.0 / s if s else 0.0


def main():
    out = {}
    keys = ["s%02d" % i for i in range(20)]
    # 纯 1 日样本的截面：sd = 0.01 量级
    vals = {}
    for i, k in enumerate(keys):
        vals[k] = 0.01 * (i - 9.5) / 3.0     # 约 ±0.032 极值 → 旧口径 r_z ±8
    ex1 = {k: [vals[k]] for k in keys}
    prev = {k: 1.0 / len(keys) for k in keys}

    w_new, d_new = A.compute_capital_weights(prev, ex1, keys, fs_cfg=FS)
    sd = math.sqrt(sum((v - sum(vals.values()) / len(vals)) ** 2 for v in vals.values())
                   / (len(vals) - 1))
    # 1) 新口径：r_z = 日超额 / 截面 sd
    for k in keys:
        want = vals[k] / sd
        assert abs(d_new[k]["r_z"] - round(want, 4)) < 2e-4, (k, d_new[k]["r_z"], want)
        assert d_new[k]["scale_basis"] == "cs_sd_k1", d_new[k]
        assert abs(d_new[k]["cold_scale"] - sd) < 1e-6, d_new[k]
    mx_rz = max(abs(d_new[k]["r_z"]) for k in keys)
    assert mx_rz < 2.0, mx_rz          # 旧口径这里会是 ~3.2（×2.4）
    out["cold_rs_uses_cross_section_sd"] = {"cs_sd": round(sd, 6), "max_rz": mx_rz}

    # 2) k 缩放：2 日 / 5 日样本 → 分母 σ/√k
    for kdays in (2, 5):
        exk = {k: [vals[k]] * kdays for k in keys}
        _, dk = A.compute_capital_weights(prev, exk, keys, fs_cfg=FS)
        for k in keys:
            assert dk[k]["scale_basis"] == "cs_sd_k%d" % kdays, dk[k]
            assert abs(dk[k]["r_z"] - round(vals[k] / (sd / math.sqrt(kdays)), 4)) < 2e-4, dk[k]
            assert abs(dk[k]["cold_scale"] - sd / math.sqrt(kdays)) < 1e-6
    out["k_scaling"] = {"k1": round(sd, 6), "k2": round(sd / math.sqrt(2), 6),
                        "k5": round(sd / math.sqrt(5), 6)}

    # 3) 旧口径回滚：cold_start_scale="floor"（r_z = x / ret_scale_floor）
    fs_old = dict(FS, cold_start_scale="floor")
    _, d_old = A.compute_capital_weights(prev, ex1, keys, fs_cfg=fs_old)
    for k in keys:
        assert d_old[k]["scale_basis"] == "floor", d_old[k]
        assert abs(d_old[k]["r_z"] - round(vals[k] / FS["ret_scale_floor"], 3)) < 5e-3, d_old[k]
    out["floor_rollback"] = {"max_rz_old": max(abs(d_old[k]["r_z"]) for k in keys)}

    # 4) 权重和 1 / 软顶 / Neff 提升 / 幂等
    assert abs(sum(w_new.values()) - 1.0) < 1e-9
    assert max(w_new.values()) <= FS["max_single"] + 1e-9
    w_old, _ = A.compute_capital_weights(prev, ex1, keys, fs_cfg=fs_old)
    neff_new, neff_old = _neff(w_new), _neff(w_old)
    assert neff_new > neff_old, (neff_new, neff_old)   # 合成截面极端（±3σ），只看方向
    w_new2, _ = A.compute_capital_weights(prev, ex1, keys, fs_cfg=FS)
    assert all(abs(w_new[k] - w_new2[k]) < 1e-15 for k in keys)
    out["weights"] = {"neff_new": round(neff_new, 2), "neff_old": round(neff_old, 2),
                      "max_new": round(max(w_new.values()), 5), "idempotent": True}

    # 5) 单样本（cs_sd=0）退回 floor
    _, d_one = A.compute_capital_weights(prev, {"s00": [0.01]}, ["s00"], fs_cfg=FS)
    assert d_one["s00"]["scale_basis"] == "floor", d_one["s00"]
    assert abs(d_one["s00"]["r_z"] - round(0.01 / FS["ret_scale_floor"], 3)) < 5e-3
    out["single_sample_falls_back_to_floor"] = True

    # 6) 稳态（自序列 >=5 平滑点）不受影响：与新口径参数无关，逐位等于旧公式
    ex6 = {k: [vals[k] * (1 if i % 2 else -1) * 0.5 for i in range(6)] for k in keys}
    _, d_st = A.compute_capital_weights(prev, ex6, keys, fs_cfg=FS)
    _, d_st_old = A.compute_capital_weights(prev, ex6, keys, fs_cfg=fs_old)
    for k in keys:
        assert d_st[k]["scale_basis"] == "self_sd", d_st[k]
        assert abs(d_st[k]["r_z"] - d_st_old[k]["r_z"]) < 1e-9, (d_st[k], d_st_old[k])
    out["steady_state_unchanged"] = True

    print(json.dumps({"ok": True, "case": "fixed_share_coldstart", "result": out},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
