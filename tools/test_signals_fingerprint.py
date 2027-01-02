#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""signals_fingerprint 只认 meta.json 的「行为字段」，文字注释不入指纹。

背景（e62e mail#4478，2027-01-02）：研究员给已上架信号的 meta.json caveats 追加一段
口径说明（未动 signal.py、未动任何行为字段），compute_signals_fingerprint 含整份
meta.json 的 sha → 指纹变 → 调度器自动 settle(reason=signal_or_cfg_change,
allow_redecide=True) → 12-31 已结算日目标被重提、3 张未成交买单被撤、母目标 195→194。
修复：指纹里 meta.json 只进「会被平台代码读取的行为字段」白名单（META_BEHAVIOR_KEYS）。

覆盖：
  A 纯文字字段（thesis/caveats/evidence/name）变化 → 指纹不变
  B 行为字段变化（top_n/params/weighting/target_exposure/max_single_target/
    horizon_days/timeout_s/mem_mb/allow_network/engine_cfg）→ 指纹变
  C signal.py 字节变化 → 指纹变；cfg.signal / cfg.fixed_share 变化 → 指纹变
  D 白名单自检：扫 src/*.py 里所有 meta.get("X") / meta["X"] 键，必须 ⊆
    META_BEHAVIOR_KEYS ∪ _META_DISPLAY_ONLY（防日后新增行为字段忘加进指纹）
  E 缺 meta.json / meta.json 非法 JSON → 不炸（按空 meta 处理）
隔离 tempdir，零生产读写。
"""
import copy
import json
import os
import re
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402

CFG = C.load_config()


def setup(td, metas, sig_src="# sig\nX = 1\n"):
    sigs = {}
    for sid, meta in metas.items():
        d = Path(td) / "signals" / sid
        d.mkdir(parents=True, exist_ok=True)
        (d / "signal.py").write_text(sig_src, encoding="utf-8")
        if meta is not None:
            (d / "meta.json").write_text(meta if isinstance(meta, str)
                                         else json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        sigs[sid] = str(d / "signal.py")
    return sigs


def fp(td, metas, src="# sig\nX = 1\n", cfg=None):
    sigs = setup(td, metas, src)
    return K.compute_signals_fingerprint(sigs, cfg or CFG)


def main():
    base_meta = {"author": "xx", "name": "n", "thesis": "t", "top_n": 20,
                 "params": {"w": 60}, "horizon_days": 20}
    with tempfile.TemporaryDirectory(prefix="a94c-fp-meta-") as td:
        f0 = fp(td, {"aa__one": base_meta})
        # A 纯文字字段变化 → 指纹不变
        for k, v in (("thesis", "t2"), ("caveats", "补一段口径"), ("evidence", "e"),
                     ("name", "n2"), ("point_in_time", "x"), ("universe_rule", "y")):
            m = dict(base_meta); m[k] = v
            assert fp(td, {"aa__one": m}) == f0, k
        # B 行为字段变化 → 指纹变
        changes = {"top_n": 10, "params": {"w": 120}, "weighting": "rank",
                   "target_exposure": 0.5, "max_single_target": 0.05,
                   "horizon_days": 5, "timeout_s": 30, "mem_mb": 1024,
                   "allow_network": False, "engine_cfg": {"max_single_weight": 0.2}}
        for k, v in changes.items():
            m = dict(base_meta); m[k] = v
            assert fp(td, {"aa__one": m}) != f0, k
        # C signal.py / cfg 变化 → 指纹变
        assert fp(td, {"aa__one": base_meta}, src="# sig\nX = 2\n") != f0
        c2 = copy.deepcopy(CFG); c2["fixed_share"]["alpha"] = float(c2["fixed_share"]["alpha"]) + 0.01
        assert fp(td, {"aa__one": base_meta}, cfg=c2) != f0
        c3 = copy.deepcopy(CFG); c3["signal"]["target_exposure"] = 0.5
        assert fp(td, {"aa__one": base_meta}, cfg=c3) != f0
        # E 缺 meta.json / 非法 JSON 不炸
        assert fp(td, {"bb__nometa": None}) != ""
        assert fp(td, {"cc__bad": "{not json"}) != ""
    # D 白名单自检（只读源码）
    allowed = set(K.META_BEHAVIOR_KEYS) | set(K._META_DISPLAY_ONLY)
    used = set()
    # 只扫会接触「信号 meta.json」的模块（minute.py 里的 meta 是收盘确认元数据，无关）
    for p in [BASE / "src" / n for n in ("core.py", "server.py", "signal_worker.py", "allocator.py")]:
        txt = p.read_text(encoding="utf-8")
        used |= set(re.findall(r'(?<![A-Za-z_])meta(?:\.get\(|\[)"([a-zA-Z_]+)"', txt))
    missing = sorted(used - allowed)
    assert not missing, f"src 读了 meta 键但不在指纹白名单/展示名单里: {missing}"
    print(json.dumps({"ok": True, "cases": 5, "behavior_keys": list(K.META_BEHAVIOR_KEYS),
                      "meta_keys_read_in_src": sorted(used),
                      "production_ledger_written": False}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
