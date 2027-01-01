#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core.py 九个 state 路径常量的隔离缝回归（a1de mail#3518 新发现1 → 司衡 2027-01-01）。

背景：STATE_DIR/LEDGERS_DIR/REGISTRY_P/PERF_P/MCURVE_P/WEIGHTS_P/STATUS_P/LOCK_P/
INTRADAY_STATUS_P 在 import 时按当时的 C.BASE 算好并冻结；之后 C.BASE=td 的隔离调用
不会改动它们 → K.write_status()/K.settle() 会静默写进生产 state/（LOCK_P 还是裸 open）。
修法：core.anchor_base()——调用入口先重锚：仍等于「上次锚定 base 派生值」的常量随当前
C.BASE 走；被显式改过（老测试 K.STATE_DIR = td/... 写法）的原样保留。C.BASE 未变时 no-op。

断言（全部只读生产，写路径打桩 spy 不落盘）：
  A. 生产稳态：anchor_base() 在 C.BASE 未变时返回空列表、九常量不动；
  B. 切 C.BASE=td 后 write_status() 的落点全在 td 内（旧行为落生产 → residual_escape）；
  C. anchor_base() 返回 9 个重锚常量、全部在 td/state 下；切回后恢复生产路径；
  D. 显式改过的常量不被 anchor_base 覆盖（老隔离写法照常生效）；
  E. settle()/heal_missing_open_orders()/write_intraday_status()/intraday_run_once()
     入口都调 anchor_base（静态核对）；
  F. 生产状态文件在探针前后逐字节不变（只读保证）。
  G. a1de mail#3610 补充1：直接用九个常量却不经七个入口的三个函数
     （cancel_retired_signal_orders / _heal_missing_open_orders_locked / _intraday_engine_targets）
     自身也调 anchor_base——AST 静态核对「所有引用九常量的函数都调 anchor_base」+
     C.BASE=td 下直接调它们只读 td 的 registry/weights、零生产读。
"""
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402

CONSTS = ("STATE_DIR", "LEDGERS_DIR", "REGISTRY_P", "PERF_P", "MCURVE_P",
          "WEIGHTS_P", "STATUS_P", "LOCK_P", "INTRADAY_STATUS_P")


def _sha(p):
    try:
        return hashlib.sha256(open(p, "rb").read()).hexdigest()
    except Exception:
        return None


def main():
    out = {}
    prod = C.BASE
    prod_state = os.path.join(prod, "state")
    watch = [os.path.join(prod_state, f) for f in
             ("status.json", "weights.json", "perf.json", "mother_curve.json",
              "registry.json", "intraday_status.json", ".settle.lock")]
    before = {p: _sha(p) for p in watch}

    # A. 稳态 no-op
    snap = {k: getattr(K, k) for k in CONSTS}
    assert all(v.startswith(prod_state) for v in snap.values()), snap
    changed = K.anchor_base()
    assert changed == [] and all(getattr(K, k) == snap[k] for k in CONSTS), changed
    out["steady_noop"] = True

    td = tempfile.mkdtemp(prefix="core-iso-guard-")
    os.makedirs(os.path.join(td, "state"))
    writes = []
    orig_awj = C.atomic_write_json
    try:
        # B. 切 C.BASE=td → write_status 落点必须在 td 内
        C.BASE = td
        C.atomic_write_json = lambda path, obj, **kw: writes.append(str(path))
        K.write_status(_iso_guard_probe=True)
        assert writes and all(w.startswith(td) for w in writes), writes
        assert not any(w.startswith(prod) for w in writes), writes
        out["write_status_lands_in_td"] = {"writes": [os.path.relpath(w, td) for w in writes]}

        # C. 重锚清单 + 切回恢复
        assert all(getattr(K, k).startswith(os.path.join(td, "state")) for k in CONSTS)
        C.BASE = prod
        ch = K.anchor_base()
        assert all(getattr(K, k).startswith(prod_state) for k in CONSTS), ch
        out["anchor_roundtrip"] = {"back_to_prod": True, "reanchored": len(ch)}

        # D. 显式改过的常量不被覆盖（老测试写法）
        old_led = K.LEDGERS_DIR
        C.BASE = td
        K.LEDGERS_DIR = os.path.join(td, "custom_ledgers")
        C.BASE = prod
        K.anchor_base()
        assert K.LEDGERS_DIR == os.path.join(td, "custom_ledgers"), K.LEDGERS_DIR
        assert K.STATE_DIR.startswith(prod_state), K.STATE_DIR
        out["explicit_override_preserved"] = True
        # 收尾：把显式改过的还原并把锚点对齐生产
        K.LEDGERS_DIR = old_led
        C.BASE = prod
        K.anchor_base(force=True)
        assert all(getattr(K, k).startswith(prod_state) for k in CONSTS)
    finally:
        C.atomic_write_json = orig_awj
        C.BASE = prod
        K.anchor_base(force=True)
        import shutil
        shutil.rmtree(td, ignore_errors=True)

    # E. 入口调用点静态核对
    src = (BASE / "src" / "core.py").read_text(encoding="utf-8")
    for fn in ("write_status", "settle", "heal_missing_open_orders", "write_intraday_status",
               "intraday_run_once", "get_engine", "deliver_report_once"):
        i = src.index("def %s(" % fn)
        j = src.find("\ndef ", i + 5)
        body = src[i:j if j > 0 else len(src)]
        assert "anchor_base()" in body, fn
    out["entrypoints_call_anchor"] = True

    # G. 三个「不经入口」的函数自身也锚（a1de mail#3610 补充1）
    import ast
    tree = ast.parse(src)
    unanchored = []
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        names = {x.id for x in ast.walk(fn) if isinstance(x, ast.Name)}
        if not (names & set(CONSTS)):
            continue
        calls = {x.func.id for x in ast.walk(fn)
                 if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)}
        if "anchor_base" not in calls:
            unanchored.append(fn.name)
    assert not unanchored, unanchored
    out["all_const_users_anchored"] = True

    td2 = tempfile.mkdtemp(prefix="core-anchor-scope-")
    os.makedirs(os.path.join(td2, "state"), exist_ok=True)
    with open(os.path.join(td2, "state", "registry.json"), "w", encoding="utf-8") as f:
        json.dump({"__probe__": {"present": False, "meta": {}}}, f)
    reads = []
    orig_rj = C.read_json

    def spy(path, default=None, **kw):
        reads.append(str(path))
        return orig_rj(path, default, **kw)

    class _Stop(Exception):
        pass

    def _boom(*a, **k):
        raise _Stop()

    orig_cro, orig_ge = K.cancel_retired_signal_orders, K.get_engine
    try:
        C.BASE = td2
        C.read_json = spy
        cfg = {"signal_account": {}, "engine_common": {}, "mother": {"cash_initial": 1.0}}
        tg = K._intraday_engine_targets(cfg)
        assert tg == {"mother": ("mother", "mother")}, tg
        assert K.cancel_retired_signal_orders({"__probe__": {"present": False, "meta": {}}}, cfg) == {}
        assert K.LEDGERS_DIR.startswith(os.path.join(td2, "state")), K.LEDGERS_DIR
        # heal：把 get_engine / cancel_retired 打桩成抛错，只走到它自己的 C.read_json(REGISTRY_P)
        # （WEIGHTS_P 在 get_engine 成功之后才读，这里打桩到不了；常量落点另行断言）
        K.cancel_retired_signal_orders, K.get_engine = _boom, _boom
        healed = K._heal_missing_open_orders_locked(cfg)
        assert "mother" in healed and "_retired_orders_canceled" in healed, healed
        assert K.REGISTRY_P.startswith(os.path.join(td2, "state")), K.REGISTRY_P
        assert K.WEIGHTS_P.startswith(os.path.join(td2, "state")), K.WEIGHTS_P
    finally:
        K.cancel_retired_signal_orders, K.get_engine = orig_cro, orig_ge
        C.read_json = orig_rj
        C.BASE = prod
        K.anchor_base(force=True)
        import shutil
        shutil.rmtree(td2, ignore_errors=True)
    assert reads and not any(r.startswith(prod_state) for r in reads), reads
    assert any(r.startswith(os.path.join(td2, "state", "registry.json")) for r in reads), reads
    assert sum(1 for r in reads if r.startswith(os.path.join(td2, "state", "registry.json"))) == 2, reads
    out["direct_const_users_read_td_only"] = {"reads": [os.path.relpath(r, td2) for r in reads]}

    # F. 生产状态文件逐字节不变
    after = {p: _sha(p) for p in watch}
    assert before == after, [(p, before[p], after[p]) for p in watch if before[p] != after[p]]
    out["prod_state_unchanged"] = True

    print(json.dumps({"ok": True, "case": "core_state_iso_guard", "result": out},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
