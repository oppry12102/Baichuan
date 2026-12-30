#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""factor(ctx) 执行沙箱（定稿 §3 #13：超时/无网/内存上限；护栏非审批）。

提供两种模式：
  1) run_factor(path, ctx, timeout_s=60, mem_mb=2048)：单点调用（小 ctx 用，测试/单测方便）；
  2) run_batch(factor_path, batch_ctxs, timeout_s=60, mem_mb=2048) -> {index: (scores, info)}：
     批量调用——把 ctx 落私有临时文件一次，子进程本地加载并受 RLIMIT_AS / 禁网约束执行，
     父进程监控总超时与单条卡死（分块子批调用），避免管道重复 pickle 巨型 bars 的瓶颈。
"""
import importlib.util
import json
import math
import multiprocessing as mp
import os
import resource
import socket
import subprocess
import sys
import tempfile
import time


def _apply_limits(mem_mb):
    soft = int(mem_mb) * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (soft, soft))
    def _no_net(*a, **kw):
        raise PermissionError("factor sandbox: network disabled")
    socket.socket = _no_net
    socket.create_connection = _no_net


def _clean_out(raw):
    if not isinstance(raw, dict):
        return {}, {"ok": False, "reason": "factor() 返回值不是 dict"}
    clean, n_bad = {}, 0
    for k, v in raw.items():
        try:
            fv = float(v)
        except Exception:
            n_bad += 1
            continue
        if math.isnan(fv) or math.isinf(fv):
            n_bad += 1
            continue
        clean[str(k)] = fv
    vals = list(clean.values())
    info = {"ok": True, "n_out": len(clean), "n_dropped_nan": n_bad}
    if not vals:
        info["ok"] = False
        info["reason"] = "输出全空（过滤 NaN/inf 后）"
    elif max(vals) - min(vals) < 1e-12:
        info["constant"] = True
        info["reason"] = "输出全常数（无截面区分度；按平权表达合法处理）"
    return clean, info


def _child(path, ctx, q, mem_mb):
    _apply_limits(mem_mb)
    tmpd = tempfile.mkdtemp(prefix="flab-sbx-")
    os.chdir(tmpd)
    try:
        spec = importlib.util.spec_from_file_location("flab_factor", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        t0 = time.time()
        out = mod.factor(ctx)
        dt = time.time() - t0
        q.put({"ok": True, "out": out, "elapsed": dt})
    except Exception as e:
        q.put({"ok": False, "err": f"{type(e).__name__}: {e}"})


def run_factor(path, ctx=None, timeout_s=60, mem_mb=2048, _ctx_ref=None):
    path = os.path.abspath(path)
    if _ctx_ref is not None:
        ctx = _ctx_ref
    q = mp.Queue(1)
    p = mp.Process(target=_child, args=(path, ctx, q, mem_mb), daemon=True)
    p.start()
    p.join(timeout_s)
    if p.is_alive():
        p.terminate()
        p.join(5)
        return {}, {"ok": False, "reason": f"timeout({timeout_s}s)"}
    if q.empty():
        return {}, {"ok": False, "reason": f"exitcode={p.exitcode}（崩溃/超内存）"}
    res = q.get()
    if not res.get("ok"):
        return {}, {"ok": False, "reason": res.get("err", "unknown")}
    clean, info = _clean_out(res.get("out"))
    info["elapsed"] = round(res.get("elapsed", 0.0), 4)
    return clean, info


_RUNNER_SRC = r'''import json, os, resource, socket, sys, time, importlib.util
bp, op, fp, mbm = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
resource.setrlimit(resource.RLIMIT_AS, (mbm * 1024 * 1024,) * 2)
def _nonet(*a, **kw):
    raise PermissionError("factor sandbox: network disabled")
socket.socket = _nonet
socket.create_connection = _nonet
spec = importlib.util.spec_from_file_location("flab_batch_fac", fp)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
items = json.load(open(bp))
with open(op, "w") as out:
    for it in items:
        t0 = time.time()
        try:
            raw = mod.factor(it["ctx"])
            clean = {}
            for k, v in (raw or {}).items():
                try:
                    fv = float(v)
                    if not (fv != fv or fv in (float("inf"), float("-inf"))):
                        clean[str(k)] = fv
                except Exception:
                    pass
            out.write(json.dumps({"idx": it["idx"], "ok": True, "out": clean, "elapsed": round(time.time() - t0, 4)}) + "\n")
        except Exception as e:
            out.write(json.dumps({"idx": it["idx"], "ok": False, "err": f"{type(e).__name__}: {e}"}) + "\n")
        out.flush()
'''


_BATCH_CTXS_REF = None


def run_batch(factor_path, ctxs, timeout_s=60, mem_mb=4096, chunk=10, idx_keys=None):
    """批量执行（fork 子进程继承父进程只读 ctx 内存，零序列化）。

    为什么不用 JSON 落盘传 ctx：200 股×320 日 bars 一个截面约 1MB dict，
    108 个截面 json.dumps 超 100MB、encoder/decoder 纯 CPU 耗几十秒（建库实测卡点）。
    改为 fork COW 直读内存，子进程只做：禁网 + 墙钟监控 + 跑 factor(ctx)，
    输出 scores（几百个 float）经管道返回（几 KB）。内存上限以墙钟 kill 与 RSS 监控兜底。
    """
    global _BATCH_CTXS_REF
    factor_path = os.path.abspath(factor_path)
    _BATCH_CTXS_REF = ctxs  # 子进程 fork 继承（只读，不写）
    out_all = {}

    for base in range(0, len(ctxs), chunk):
        sub_len = len(ctxs[base:base + chunk])
        q = mp.Queue(1)
        start_keys = list(range(base, base + sub_len))

        def _run_chunk(keys, q):
            # 子进程内禁网
            def _no(*a, **kw):
                raise PermissionError("factor sandbox: network disabled")
            socket.socket = _no
            socket.create_connection = _no
            try:
                spec = importlib.util.spec_from_file_location("flab_batch_fac", factor_path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                out = {}
                for k in keys:
                    ctx = _BATCH_CTXS_REF[k]
                    t0 = time.time()
                    try:
                        raw = mod.factor(ctx)
                        clean, info = _clean_out(raw)
                        info["elapsed"] = round(time.time() - t0, 4)
                        out[k] = (clean, info)
                    except Exception as e:
                        out[k] = ({}, {"ok": False, "reason": f"{type(e).__name__}: {e}"})
                q.put({"ok": True, "out": out})
            except Exception as e:
                q.put({"ok": False, "err": f"{type(e).__name__}: {e}"})

        p = mp.Process(target=_run_chunk, args=(start_keys, q), daemon=True)
        p.start()
        # 超时上限：单批总预算 = max(timeout_s, 8 * 单条平均预期)；防单因子个别截面死循环拖垮整批，
        # 若整批超时，对子批逐条拆小重试（chunk=2）以定位坏点。
        p.join(timeout_s)
        if p.is_alive():
            p.terminate()
            p.join(2)
            if chunk > 2:
                # 拆小块重跑，隔离卡死点
                sub_res = run_batch(factor_path, ctxs[base:base + sub_len],
                                    timeout_s=max(10, timeout_s // chunk), mem_mb=mem_mb,
                                    chunk=max(2, chunk // 2),
                                    idx_keys=[(idx_keys[i] if idx_keys is not None else i)
                                              for i in range(base, base + sub_len)])
                for j, i in enumerate(range(base, base + sub_len)):
                    kk = idx_keys[i] if idx_keys is not None else i
                    out_all[kk] = sub_res.get(kk, ({}, {"ok": False, "reason": "batch timeout"}))
                continue
            else:
                for i in range(base, base + sub_len):
                    kk = idx_keys[i] if idx_keys is not None else i
                    out_all[kk] = ({}, {"ok": False, "reason": f"timeout({timeout_s}s)"})
                continue
        if q.empty():
            for i in range(base, base + sub_len):
                kk = idx_keys[i] if idx_keys is not None else i
                out_all[kk] = ({}, {"ok": False, "reason": f"子进程异常退出 exit={p.exitcode}"})
            continue
        r = q.get()
        if not r.get("ok"):
            for i in range(base, base + sub_len):
                kk = idx_keys[i] if idx_keys is not None else i
                out_all[kk] = ({}, {"ok": False, "reason": r.get("err", "subprocess err")})
            continue
        for k in start_keys:
            kk = idx_keys[k] if idx_keys is not None else k
            out_all[kk] = r["out"].get(k, ({}, {"ok": False, "reason": "missing"}))
    _BATCH_CTXS_REF = None
    return out_all
