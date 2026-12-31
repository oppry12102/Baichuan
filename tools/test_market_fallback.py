#!/usr/bin/env python3
"""离线双源尾部回补回归；不访问网络、不写生产缓存。"""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import market as M

CFG = {"data": {"d093_url": "http://offline-d093", "mkt_url": "http://offline-mkt"}}
D0, D1 = "2026-12-30", "2026-12-31"

def raw(day, close, preclose=None):
    return {"ts": day, "open": close, "high": close, "low": close, "close": close,
            "volume": 1000, "preclose": preclose, "amount": 10000}

def run(primary_rows, secondary_rows, end=D1):
    calls = []
    def fake_urlopen(url, timeout=0):
        url = url.full_url if hasattr(url, "full_url") else url
        calls.append(url)
        body = {"data": primary_rows} if "offline-d093" in url else {"rows": secondary_rows}
        class R:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return json.dumps(body).encode()
        return R()
    old_u, old_t = M.urllib.request.urlopen, M.C.load_tokens
    M.urllib.request.urlopen, M.C.load_tokens = fake_urlopen, lambda: {}
    try:
        bars, src = M.fetch_remote("sh000300", D0, end, CFG, timeout=0)
    finally:
        M.urllib.request.urlopen, M.C.load_tokens = old_u, old_t
    return bars, src, calls

def main():
    # 主源缺尾、备源有 D1：并集、prev_close 链正确。
    b, src, calls = run([raw(D0, 3950.52)], [raw(D1, 3985.7973, 3950.52), raw(D0, 3950.52)])
    assert src == "d093+mkt" and sorted(b) == [D0, D1] and len(calls) == 2
    assert b[D0]["src"] == "d093" and b[D1]["src"] == "mkt"
    assert b[D1]["close"] == 3985.7973 and b[D1]["prev_close"] == 3950.52
    # 重叠同日不同价：d093 优先，不被备源覆盖。
    b2, src2, _ = run([raw(D0, 111)], [raw(D0, 999), raw(D1, 122)])
    assert b2[D0]["close"] == 111 and b2[D1]["close"] == 122
    # 新路径并行取两源：当日 mkt 优先；历史重叠仍 d093。
    b3, src3, calls3 = run([raw(D0, 111), raw(D1, 122)], [raw(D1, 123)], end=D1)
    assert src3 == "d093+mkt" and sorted(b3) == [D0, D1] and len(calls3) == 2
    assert b3[D0]["src"] == "d093" and b3[D1]["src"] == "mkt" and b3[D1]["close"] == 123
    # 主源空：纯备源；两源均空：none。
    b4, src4, _ = run([], [raw(D1, 122)])
    assert src4 == "mkt" and list(b4) == [D1]
    b5, src5, _ = run([], [])
    assert src5 == "none" and not b5
    print(json.dumps({"ok": True, "network_access": False, "source": src,
                      "dates": sorted(b), "d093_priority": b2[D0]["close"],
                      "parallel_both_sources": len(calls3)}, ensure_ascii=False))

if __name__ == "__main__":
    main()
