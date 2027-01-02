# -*- coding: utf-8 -*-
"""信号输入缓存的**内容**指纹（settle 落基线、health 对比）。单一实现，两处共用。

为什么需要（听澜 e62e mail#4905 / 明鉴 810f mail#4920）：平台自己的信号指纹只认
`signal.py` 字节 + `meta.json` 行为字段 + config；信号**读的数据文件**改了不会改指纹
→ 调度器不会重结算，已 settle 日的分数会和磁盘上的输入脱节，而平台侧此前看不见
（只有元尺 b823 的 drift_check 在做快照对比时才看得见）。

口径：
- 只读文件字节做 sha256，按文件名排序（跨进程稳定），**不看 mtime**（mtime 只用于
  判断「是不是基线之后被写过」，不参与内容是否相同的判定）。
- 目录级 sha = sha256(逐文件 `文件名 + 文件内容 sha` 依次喂入)，因此文件增删改都会变。
- `cache/fund`（作者自建快照，平台不刷）额外记逐文件指纹，health 才能说出「哪个文件变了、
  哪些在架信号在读它」；`cache/val` / `cache/forecast` / `cache/fundamentals` 是平台
  16:05 例行刷新的，只记目录级（逐文件 detail 是噪音）。
- `max_mtime` = 目录内文件 mtime 与目录 mtime 的最大值（原子替换与原地覆盖都会推进它）。
- 任何读失败都记 error，不抛。

覆盖面（观澜 a1de mail#5153 新发现 2）：`INPUT_DIRS` 只覆盖 cache/{fund,val,forecast,fundamentals}，
但**在架信号还读域外文件**，它们变了同样会让已 settle 日的分数与磁盘输入脱节：
  · `signals/<sid>/local_state/*.json` —— 信号作者自己维护的快照（4741 的 ann_supp.json、
    e62e 的 hk_qfq_recent.json；逐文件记，health 才能点名是哪个信号的哪个文件）；
  · `cache/bars/<index_symbol>.json` —— 4741__evt_first 在 ctx 缺指数时直接读它取日期键（平台自己刷）；
  · `<share>/d624/{ann,ev}/*.json` —— 4741 两条事件腿的公告/事件库（共享盘，目录级即可）。
`input_fingerprint_dirs(base)` 不带参数时把这三类一并算进去（键见 `EXTRA_KEYS`）；不存在的 extra
记 `missing=True`（不算读失败），避免把「作者还没建 local_state」当成异常。
"""
import glob
import hashlib
import os

INPUT_DIRS = ("cache/fund", "cache/val", "cache/forecast", "cache/fundamentals")
PER_FILE_DIRS = ("cache/fund",)
# 域外输入的键（写进基线 dirs 里，health 按同一套逻辑比「内容变化 / 基线后被写过」）
EXTRA_LOCAL_STATE = "signals/local_state"
EXTRA_INDEX_BARS = "cache/bars/sh000300"
EXTRA_D624 = "share/d624"
EXTRA_KEYS = (EXTRA_LOCAL_STATE, EXTRA_INDEX_BARS, EXTRA_D624)
# 平台自己刷的 extra（16:05 例行刷新 / 结算前 ensure_bars）：「基线后被写过」属正常节奏
EXTRA_PLATFORM = (EXTRA_INDEX_BARS,)


def _hash_files(paths, per_file=False, key=None):
    """一组文件的内容指纹。paths 须已排序。返回 (rec, None) 或 (None, error)。

    key(p) → 记进目录 sha 与逐文件表的键；默认 basename。**同名文件必须给不同键**
    （4741 两条腿的 local_state/ann_supp.json 同名），否则逐文件表会把它们并成一条。
    """
    h = hashlib.sha256()
    n = b = 0
    mx = 0.0
    files = {} if per_file else None
    try:
        for p in paths:
            fh = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    fh.update(chunk)
            st = os.stat(p)
            n += 1
            b += st.st_size
            if st.st_mtime > mx:
                mx = st.st_mtime
            name = key(p) if key else os.path.basename(p)
            h.update(name.encode("utf-8"))
            h.update(fh.digest())
            if files is not None:
                files[name] = {"sha256": fh.hexdigest(), "size": st.st_size,
                               "mtime": round(st.st_mtime, 3)}
    except OSError as e:
        return None, f"{type(e).__name__}: {e}"
    rec = {"n_files": n, "n_bytes": b, "sha256": h.hexdigest(), "max_mtime": round(mx, 3)}
    if files is not None:
        rec["files"] = files
    return rec, None


def _missing():
    return {"missing": True, "n_files": 0, "n_bytes": 0, "sha256": None, "max_mtime": 0.0}


def extra_input_fingerprint(base, share_dir=None, index_symbol="sh000300"):
    """域外输入（见模块 docstring「覆盖面」）。键 = EXTRA_KEYS；不存在的记 missing=True。"""
    out = {}
    # 1) signals/<sid>/local_state/*.json（逐文件；跳过 _drafts/_retired 等下划线目录）
    lpaths = sorted(p for p in glob.glob(os.path.join(base, "signals", "*", "local_state", "*.json"))
                    if not os.path.basename(os.path.dirname(os.path.dirname(p))).startswith("_"))
    if lpaths:
        # 逐文件键写成 <sid>/<file>，health 才能点名是哪个信号的哪个文件
        def _ls_key(p):
            return os.path.basename(os.path.dirname(os.path.dirname(p))) + "/" + os.path.basename(p)
        rec, err = _hash_files(lpaths, per_file=True, key=_ls_key)
        out[EXTRA_LOCAL_STATE] = rec or {"error": err}
    else:
        out[EXTRA_LOCAL_STATE] = _missing()
    # 2) cache/bars/<index>.json（单文件，目录级）
    ip = os.path.join(base, "cache", "bars", f"{index_symbol}.json")
    if os.path.exists(ip):
        rec, err = _hash_files([ip])
        out[EXTRA_INDEX_BARS] = rec or {"error": err}
    else:
        out[EXTRA_INDEX_BARS] = _missing()
    # 3) <share>/d624/{ann,ev}/*.json（共享盘，目录级）
    if share_dir is None:
        share_dir = os.path.dirname(os.path.normpath(base))
    dpaths = sorted(glob.glob(os.path.join(share_dir, "d624", "ann", "*.json"))
                    + glob.glob(os.path.join(share_dir, "d624", "ev", "*.json")))
    if dpaths:
        rec, err = _hash_files(dpaths)
        out[EXTRA_D624] = rec or {"error": err}
    else:
        out[EXTRA_D624] = _missing()
    return out


def changed_during_settle(before, after, platform_extra=EXTRA_PLATFORM):
    """结算期间被改过的输入目录键（排序）。

    core.settle 在结算前算一次基线、结算后再算一次，用这个比 sha256。**平台自己在结算流程里
    就会重写的 extra**（cache/bars/<指数>：build_ctx/build_panels 落当日新 bar 与三源刷新）
    不算「被外部改写」——外部改写看 health 的「内容变化 / 基线后被写过」；其余输入
    （cache/{fund,val,forecast,fundamentals}、signals/*/local_state、share/d624）结算期间变了照常记。
    独立成函数是为了能被回归钉住（a1de mail#5414 N4：此前两处口径变异都 rc=0）。
    """
    if not before:
        return []
    return sorted(rel for rel, v in (after or {}).items()
                  if (v or {}).get("sha256") != ((before or {}).get(rel) or {}).get("sha256")
                  and rel not in tuple(platform_extra or ()))


def input_fingerprint_dirs(base, rel_dirs=INPUT_DIRS, per_file_dirs=PER_FILE_DIRS,
                           with_extras=True):
    """{rel_dir: {"n_files", "n_bytes", "sha256", "max_mtime"[, "files"]}}；读失败记 error。

    with_extras=True（默认）时把 extra_input_fingerprint(base) 的三类域外输入并进来；
    显式传 rel_dirs 的调用（测试/探针）不受影响。
    """
    out = {}
    for rel in rel_dirs:
        d = os.path.join(base, rel)
        h = hashlib.sha256()
        n = b = 0
        mx = 0.0
        files = {} if rel in per_file_dirs else None
        try:
            for fn in sorted(x for x in os.listdir(d) if x.endswith(".json")):
                p = os.path.join(d, fn)
                fh = hashlib.sha256()
                with open(p, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        fh.update(chunk)
                st = os.stat(p)
                n += 1
                b += st.st_size
                if st.st_mtime > mx:
                    mx = st.st_mtime
                h.update(fn.encode("utf-8"))
                h.update(fh.digest())
                if files is not None:
                    files[fn] = {"sha256": fh.hexdigest(), "size": st.st_size,
                                 "mtime": round(st.st_mtime, 3)}
            try:
                mx = max(mx, os.stat(d).st_mtime)
            except OSError:
                pass
        except OSError as e:
            out[rel] = {"error": f"{type(e).__name__}: {e}"}
            continue
        rec = {"n_files": n, "n_bytes": b, "sha256": h.hexdigest(), "max_mtime": round(mx, 3)}
        if files is not None:
            rec["files"] = files
        out[rel] = rec
    if with_extras and tuple(rel_dirs) == tuple(INPUT_DIRS):
        out.update(extra_input_fingerprint(base))
    return out
