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
"""
import hashlib
import os

INPUT_DIRS = ("cache/fund", "cache/val", "cache/forecast", "cache/fundamentals")
PER_FILE_DIRS = ("cache/fund",)


def input_fingerprint_dirs(base, rel_dirs=INPUT_DIRS, per_file_dirs=PER_FILE_DIRS):
    """{rel_dir: {"n_files", "n_bytes", "sha256", "max_mtime"[, "files"]}}；读失败记 error。"""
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
    return out
