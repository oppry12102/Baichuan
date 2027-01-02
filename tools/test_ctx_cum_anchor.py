#!/usr/bin/env python3
"""钉住 ctx 复权锚口径（元探 5c41 mail#6321，2027-01-02）。

口径：build_ctx 先切 lookback 根再 adjusted_view → cum 从窗口首根 1.0 起算；窗口滑动左端
掉出除权日 → 整条复权价乘常数、收益率不变。**不打算改**；本测试钉三件事：
  A. 首根 cum 恒 1.0、首根当日除权事件被忽略（构造序列）；
  B. 窗口右移一根、左端掉出除权日 → 同一 raw 日复权 close 乘常数、日收益率逐位不变；
  C. health_check 的 ctx_cum_anchor 项存在、恒 OK、文案含 anchor=window_first。
"""
import json, os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(BASE, "src"))
import common as C  # noqa: E402


def _bars(closes, start_day=1):
    out = []
    for i, c in enumerate(closes):
        d = f"2026-01-{start_day + i:02d}"
        out.append({"ts": d, "open": c, "high": c, "low": c, "close": c, "volume": 1000.0,
                    "prev_close": closes[i - 1] if i else (closes[0] + 1.0), "amount": None})
    return out


def test_a_first_bar_ex_event_ignored():
    ca = C.get_ca()
    closes = [10.0, 9.0, 9.0, 9.0, 9.0]          # 第 1 根（窗口首根）除息 1.0，前收 10
    acts = {_bars(closes)[0]["ts"]: {"share_mult": 1.0, "cash_div": 1.0}}
    adj = ca.adjusted_view(_bars(closes), acts)
    assert adj[0]["close"] == 10.0, adj[0]                # 首根 cum 恒 1.0、不缩放
    assert adj[0]["prev_close"] == 11.0, adj[0]            # 首根 prev_close 保持 raw
    assert abs(adj[1]["close"] - 9.0) < 1e-9, adj[1]       # 首根事件被忽略 → 后面 cum 仍 1.0
    assert abs(adj[4]["close"] - 9.0) < 1e-9, adj[4]
    # 同一事件若不在首根（前面多一根）：事件日 cum = 前收/ex_ref = 10/9，之后每根 ×10/9
    closes2 = [11.0, 10.0, 9.0, 9.0, 9.0]
    acts2 = {_bars(closes2)[2]["ts"]: {"share_mult": 1.0, "cash_div": 1.0}}
    adj2 = ca.adjusted_view(_bars(closes2), acts2)
    assert abs(adj2[1]["close"] - 10.0) < 1e-9
    assert abs(adj2[2]["close"] - 10.0) < 1e-9     # 9 * 10/9
    assert abs(adj2[4]["close"] - 10.0) < 1e-9
    print("A ok")


def test_b_window_slide_drops_ex_day():
    ca = C.get_ca()
    closes = [11.0, 10.0, 10.0, 9.0, 9.0, 8.1]
    bars = _bars(closes)
    ex_ts = bars[2]["ts"]
    acts = {ex_ts: {"share_mult": 1.0, "cash_div": 1.0}}
    # 窗口 [0..5]：含除权日
    w_full = ca.adjusted_view(bars, acts)
    # 窗口 [1..5]：首根 = bars[1]，除权日仍在窗口内第 2 根 → 仍乘
    w_drop0 = ca.adjusted_view(bars[1:], acts)
    # 窗口 [3..5]：除权日掉出 → 后段 cum 回 1.0
    w_drop = ca.adjusted_view(bars[3:], acts)
    assert abs(w_full[3]["close"] - 10.0) < 1e-9          # 9 * 10/9
    assert abs(w_drop[0]["close"] - 9.0) < 1e-9           # 掉出后 cum=1
    k = w_drop[0]["close"] / w_full[3]["close"]           # 常数 = 0.9
    assert abs(k - 0.9) < 1e-9, k
    for i in range(3, 6):
        assert abs(w_drop[i - 3]["close"] / w_full[i]["close"] - k) < 1e-9
    # 收益率逐位不变
    for i in range(4, 6):
        r_full = w_full[i]["close"] / w_full[i - 1]["close"] - 1
        r_drop = w_drop[i - 3]["close"] / w_drop[i - 4]["close"] - 1
        assert abs(r_full - r_drop) < 1e-12, (i, r_full, r_drop)
    print("B ok")


def test_c_health_item():
    out = subprocess.run([sys.executable, os.path.join(HERE, "health_check.py")],
                         capture_output=True, text=True, timeout=300)
    line = [ln for ln in out.stdout.splitlines() if re.search(r"\]\s+ctx_cum_anchor\s{2,}", ln)]
    assert line, "health 缺 ctx_cum_anchor（精确项名）"
    assert "[OK" in line[0] and "anchor=window_first[" in line[0] and "首根除权日=" in line[0], line[0]
    print("C ok:", line[0][:140])


if __name__ == "__main__":
    test_a_first_bar_ex_event_ignored()
    test_b_window_slide_drops_ex_day()
    test_c_health_item()
    print("ALL OK")
