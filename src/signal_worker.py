#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stock-live 信号沙箱执行器（由主服务通过 subprocess 全新启动，绝不 fork 持 SQLite 的主进程）。

用法: python3 signal_worker.py jobs.json
jobs.json = {
  "ctx_path": ".../ctx.json",
  "future_ctx_path": ".../ctx_future.json" | null,   # 仅做未来函数检查时给
  "out_dir": "...",
  "mem_mb": 1536,
  "default_timeout": 12,
  "jobs": [{"sid","path","timeout_s","horizon_days","params","leak_check":bool}, ...]
}
每个信号独立 fork 子进程执行，墙钟超时 SIGKILL 与内存上限（均可在 config/meta 自调）、默认开放网络、独立临时 cwd；
结果原子写 <out_dir>/<sid>.json。
"""
import importlib.util
import json
import math
import os
import resource
import signal
import socket
import sys
import tempfile
import time


import common as C  # noqa: E402  设定 STOCK_LIVE_HOME 与 <BASE>/src 路径

os.environ["FACTOR_FORECAST_DIR"] = os.path.join(C.BASE, "cache", "forecast")


def clean_out(raw):
    if not isinstance(raw, dict):
        return {}, "factor() 返回值不是 dict"
    clean = {}
    for k, v in raw.items():
        try:
            fv = float(v)
        except Exception:
            continue
        if math.isnan(fv) or math.isinf(fv):
            continue
        clean[str(k).lower()] = fv
    vals = list(clean.values())
    if not vals:
        # 稀疏事件信号在无事件日合法返回空 dict（代表该信号子组合空仓）
        return {}, "empty"
    if max(vals) - min(vals) < 1e-12:
        # 全常数是合法表达（全员平权、无截面区分）：保留分数，由上层按名字顺序取 top_n 等权
        return clean, "constant"
    return clean, ""


def _rankdata(vals):
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def rank_spearman(xs, ys):
    n = len(xs)
    if n < 5:
        return None
    rx, ry = _rankdata(xs), _rankdata(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((rx[i] - mx) * (ry[i] - my) for i in range(n))
    dx = math.sqrt(sum((r - mx) ** 2 for r in rx))
    dy = math.sqrt(sum((r - my) ** 2 for r in ry))
    if dx <= 0 or dy <= 0:
        return None
    return num / (dx * dy)


def leak_compare(sc_norm, sc_fut):
    common = sorted(set(sc_norm) & set(sc_fut))
    if len(common) < 5:
        return True, f"两次打分共同标的过少（{len(common)}）"
    rho = rank_spearman([sc_norm[s] for s in common], [sc_fut[s] for s in common])
    size_ratio = len(sc_fut) / max(1, len(sc_norm))
    if rho is None:
        # 常数或极端情况
        same = all(abs(sc_norm[s] - sc_fut[s]) < 1e-9 for s in common) and len(sc_norm) == len(sc_fut)
        return (not same), f"秩相关不可计算（常数截面），输出一致={same}"
    ok = (rho >= 0.999) and (0.98 <= size_ratio <= 1.02)
    return (not ok), f"未来bar混入后 spearman={rho:.5f}, 数量比={size_ratio:.4f}"


def _alarm_handler(signum, frame):
    raise TimeoutError("signal internal alarm timeout")


def run_child(job, ctx_base, fctx_base, out_path, mem_mb):
    try:
        resource.setrlimit(resource.RLIMIT_AS, (int(mem_mb) * 1024 * 1024,) * 2)
    except Exception:
        pass
    # 默认开放网络，由信号自身自主决定；只有显式 allow_network=False 时才关闭 socket
    if not job.get("allow_network", True):
        def _nonet(*a, **kw):
            raise PermissionError("signal network disabled by own config")
        socket.socket = _nonet
        socket.create_connection = _nonet
    tmpd = tempfile.mkdtemp(prefix="sl-sbx-")
    try:
        os.chdir(tmpd)
    except Exception:
        pass
    signal.signal(signal.SIGALRM, _alarm_handler)
    timeout_s = float(job.get("timeout_s") or 12)
    res = {"sid": job["sid"], "ok": False}
    try:
        spec = importlib.util.spec_from_file_location(f"sl_sig_{os.getpid()}", job["path"])
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        ctx = dict(ctx_base)
        ctx["horizon_days"] = job.get("horizon_days") or ctx_base.get("horizon_days") or 5
        ctx["params"] = dict(job.get("params") or {})
        signal.alarm(int(timeout_s) + 3)
        t0 = time.time()
        raw = mod.factor(ctx)
        dt = time.time() - t0
        signal.alarm(0)
        clean, err = clean_out(raw)
        if err == "empty":
            res.update({"ok": True, "empty": True, "scores": {}, "n_out": 0, "elapsed": round(dt, 4)})
            clean = {}
            err = ""
        elif err == "constant":
            # 全常数也是合法表达（如择时信号认为全员平权无区分），正常打分入池不判错误
            res.update({"ok": True, "constant": True, "scores": clean, "n_out": len(clean), "elapsed": round(dt, 4)})
            err = ""
        else:
            res.update({"ok": not err, "scores": clean, "n_out": len(clean), "elapsed": round(dt, 4)})
            if err:
                res["reason"] = err
        # 未来函数检查（在同一子进程内立即对比）
        if clean and job.get("leak_check") and fctx_base is not None:
            try:
                fctx = dict(fctx_base)
                fctx["horizon_days"] = ctx["horizon_days"]
                fctx["params"] = ctx["params"]
                signal.alarm(int(timeout_s) + 3)
                raw_f = mod.factor(fctx)
                signal.alarm(0)
                cf, ferr = clean_out(raw_f)
                if ferr in ("empty", "constant"):
                    cf = {} if ferr == "empty" else cf
                    ferr = ""
                if ferr:
                    res["leak_suspect"] = True
                    res["leak_detail"] = f"混入未来bar后输出异常: {ferr}"
                else:
                    susp, detail = leak_compare(clean, cf)
                    res["leak_suspect"] = susp
                    res["leak_detail"] = detail
            except Exception as e:
                res["leak_suspect"] = True
                res["leak_detail"] = f"未来对照运行异常: {type(e).__name__}: {e}"
            finally:
                signal.alarm(0)
    except Exception as e:
        signal.alarm(0)
        res["ok"] = False
        res["reason"] = f"{type(e).__name__}: {e}"
    tmp = out_path + f".tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False)
    os.replace(tmp, out_path)


def main():
    jp = sys.argv[1]
    with open(jp, encoding="utf-8") as f:
        spec = json.load(f)
    with open(spec["ctx_path"], encoding="utf-8") as f:
        ctx_base = json.load(f)
    fctx_base = None
    if spec.get("future_ctx_path"):
        with open(spec["future_ctx_path"], encoding="utf-8") as f:
            fctx_base = json.load(f)
    out_dir = spec["out_dir"]
    os.makedirs(out_dir, exist_ok=True)
    mem_mb = int(spec.get("mem_mb", 1536))
    default_timeout = float(spec.get("default_timeout", 12))

    for job in spec.get("jobs", []):
        sid = job["sid"]
        op = os.path.join(out_dir, f"{sid}.json")
        if os.path.exists(op):
            try:
                os.remove(op)
            except Exception:
                pass
        timeout_s = float(job.get("timeout_s") or default_timeout)
        pid = os.fork()
        if pid == 0:
            # 子进程
            try:
                run_child(job, ctx_base, fctx_base, op, int(job.get('mem_mb') or mem_mb))
            except Exception:
                pass
            os._exit(0)
        deadline = time.time() + timeout_s + 4
        done = False
        while time.time() < deadline:
            wpid, status = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                done = True
                break
            time.sleep(0.03)
        if not done:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                os.waitpid(pid, 0)
            except Exception:
                pass
            if not os.path.exists(op):
                C_res = {"sid": sid, "ok": False, "reason": f"timeout({timeout_s}s) 硬杀"}
                with open(op + f".t{pid}", "w", encoding="utf-8") as f:
                    json.dump(C_res, f, ensure_ascii=False)
                os.replace(op + f".t{pid}", op)
        elif not os.path.exists(op):
            with open(op, "w", encoding="utf-8") as f:
                json.dump({"sid": sid, "ok": False, "reason": "子进程异常退出未产出结果"}, f)


if __name__ == "__main__":
    main()
