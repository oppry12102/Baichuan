#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性资产自给与种子信号迁移（管理员施工用；之后平台不再依赖老目录）。

把会员名单、历史估值、业绩预告、公司行动表、基本面表从老共享盘「物理复制」进
stock-live/cache/（自有副本），并把老 factor-lab 25 个最新版本因子复制到 signals/<原名>/，
对硬编码外部路径的 3 个因子改写为平台自有路径常量（运行环境无关）。
"""
import glob
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
SRC = os.path.join(BASE, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
import common as C  # noqa: E402

ARENA = "/home/oppry/work/xusi/share/stock-arena"
FL = os.path.join(ARENA, "factor-lab")
SHARED_BT = os.path.join(ARENA, "backtest")


def copy_file(src, dst):
    if not os.path.exists(src):
        return False
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(src, dst)
    return True


def main():
    os.chmod(BASE, 0o775)
    # 1) membership
    mb_src = os.path.join(ARENA, "strategy-library/mombeta-2361/membership.json")
    copy_file(mb_src, os.path.join(C.BASE, "cache", "membership.json"))

    # 2) val / forecast / actions / fund 缓存物理复制
    for sub in ("val", "forecast", "actions"):
        src_d = os.path.join(FL, "cache", sub)
        dst_d = os.path.join(C.BASE, "cache", sub)
        os.makedirs(dst_d, exist_ok=True)
        n = 0
        for f in glob.glob(os.path.join(src_d, "*.json")):
            if not os.path.exists(os.path.join(dst_d, os.path.basename(f))):
                shutil.copy2(f, os.path.join(dst_d, os.path.basename(f)))
            n += 1
        print(f"copied {sub}: {n} files")

    # 公司行动共享大缓存也复制（文件不大但覆盖广）
    act_bt = os.path.join(SHARED_BT, "cache", "actions")
    if os.path.isdir(act_bt):
        n = 0
        for f in glob.glob(os.path.join(act_bt, "*.json")):
            dp = os.path.join(C.BASE, "cache", "actions", os.path.basename(f))
            if not os.path.exists(dp):
                try:
                    shutil.copy2(f, dp)
                    n += 1
                except Exception:
                    pass
        print(f"copied backtest actions: {n} files")

    os.makedirs(os.path.join(C.BASE, "cache", "fund"), exist_ok=True)
    for fn in ("dividend_dps.json", "deduct_ratio.json"):
        copy_file(f"/home/oppry/work/xusi/share/cc80/fund_cache/{fn}",
                  os.path.join(C.BASE, "cache", "fund", fn))

    # 3) 迁移 25 个最新因子版本
    sig_root = os.path.join(C.BASE, "signals")
    os.makedirs(sig_root, exist_ok=True)
    migrated = []
    factor_dirs = sorted(glob.glob(os.path.join(FL, "factors", "*")))
    for fd in factor_dirs:
        fid = os.path.basename(fd)
        # 找最大 vN（跳过标记 superseded 的旧目录版本）
        vs = []
        for vdir in glob.glob(os.path.join(fd, "v*")):
            vn = os.path.basename(vdir)[1:]
            fp = os.path.join(vdir, "factor.py")
            if vn.isdigit() and os.path.exists(fp):
                vs.append((int(vn), vdir))
        if not vs:
            continue
        vs.sort()
        _, vdir = vs[-1]
        fp = os.path.join(vdir, "factor.py")
        meta_p = os.path.join(vdir, "meta.json")
        code = open(fp, encoding="utf-8").read()
        # 路径常量改指向自有缓存（运行时通过 STOCK_LIVE_HOME 解析，宿主/容器通用）
        code = code.replace(
            'CACHE = "/data/share/cc80/fund_cache/dividend_dps.json"',
            'CACHE = os.path.join(os.environ.get("STOCK_LIVE_HOME", "/data/share/stock-live"), "cache", "fund", "dividend_dps.json")')
        code = code.replace(
            'CACHE = "/data/share/cc80/fund_cache/deduct_ratio.json"',
            'CACHE = os.path.join(os.environ.get("STOCK_LIVE_HOME", "/data/share/stock-live"), "cache", "fund", "deduct_ratio.json")')
        code = code.replace(
            'CACHE_DIR = "/data/share/stock-arena/factor-lab/cache/val"',
            'CACHE_DIR = os.path.join(os.environ.get("STOCK_LIVE_HOME", "/data/share/stock-live"), "cache", "val")')
        # 若文件未 import os 但新代码用到 os.path，补 import
        if "os.path.join(os.environ.get(\"STOCK_LIVE_HOME\"" in code and "\nimport os" not in code and not code.startswith("import os"):
            code = "import os\n" + code
        code = code.replace('"..", "..", "..", "cache", "val"', '"..", "..", "cache", "val"')  # VAL_DIR_FIX
        dst_dir = os.path.join(sig_root, fid)
        os.makedirs(dst_dir, exist_ok=True)
        with open(os.path.join(dst_dir, "signal.py"), "w", encoding="utf-8") as f:
            f.write(code)
        meta = C.read_json(meta_p, {}) or {}
        meta.setdefault("author", fid.split("__")[0])
        meta["migrated_from"] = f"factor-lab/{fid}/{os.path.basename(vdir)}"
        C.atomic_write_json(os.path.join(dst_dir, "meta.json"), meta, indent=2)
        migrated.append(fid)
    print(f"migrated {len(migrated)} seed signals: {migrated}")

    # 4) 模板示例放 signals/_examples（下划线前缀不会自动上架，复制出来才参赛）
    ex_dir = os.path.join(sig_root, "_examples")
    os.makedirs(ex_dir, exist_ok=True)
    ex_samples = {
        "momentum_20_5.py": (
            "def factor(ctx):\n"
            "    \"\"\"20日动量剔除近5日过热（经典 12-1 短周期版）。\"\"\"\n"
            "    out = {}\n"
            "    for s in ctx.get('universe', []):\n"
            "        b = [x for x in (ctx['bars'].get(s) or []) if x['ts'] <= ctx['asof']]\n"
            "        if len(b) < 26:\n"
            "            continue\n"
            "        c0 = b[-26]['close']\n"
            "        c5 = b[-6]['close']\n"
            "        c1 = b[-1]['close']\n"
            "        if c0 > 0 and c5 > 0:\n"
            "            out[s] = c5 / c0 - c1 / c5\n"
            "    return out\n"
        ),
        "reversal_5.py": (
            "def factor(ctx):\n"
            "    \"\"\"5日反转：短期跌得多得分高。\"\"\"\n"
            "    out = {}\n"
            "    for s in ctx.get('universe', []):\n"
            "        b = [x for x in (ctx['bars'].get(s) or []) if x['ts'] <= ctx['asof']]\n"
            "        if len(b) >= 6 and b[-6]['close'] > 0:\n"
            "            out[s] = -(b[-1]['close'] / b[-6]['close'] - 1.0)\n"
            "    return out\n"
        ),
        "low_vol_mom.py": (
            "def factor(ctx):\n"
            "    \"\"\"低波动调整动量：60日收益 / 60日日收益波动。\"\"\"\n"
            "    out = {}\n"
            "    for s in ctx.get('universe', []):\n"
            "        b = [x for x in (ctx['bars'].get(s) or []) if x['ts'] <= ctx['asof']]\n"
            "        if len(b) < 61:\n"
            "            continue\n"
            "        rets = [b[i]['close']/b[i-1]['close'] - 1 for i in range(len(b)-59, len(b)) if b[i-1]['close'] > 0]\n"
            "        if len(rets) < 40 or b[-61]['close'] <= 0:\n"
            "            continue\n"
            "        m = sum(rets)/len(rets)\n"
            "        sd = (sum((x-m)**2 for x in rets)/len(rets)) ** 0.5\n"
            "        if sd > 1e-6:\n"
            "            out[s] = (b[-1]['close']/b[-61]['close'] - 1.0) / sd\n"
            "    return out\n"
        ),
    }
    for fn, txt in ex_samples.items():
        with open(os.path.join(ex_dir, fn), "w", encoding="utf-8") as f:
            f.write(txt)
    print("examples written to signals/_examples/ (underscore prefix = template only)")


if __name__ == "__main__":
    main()
