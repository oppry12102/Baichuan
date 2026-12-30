#!/usr/bin/env python3
"""Small isolated regressions for cache, worker cleanup and report fan-out."""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402
import market as M  # noqa: E402


def test_worker_group(td):
    marker = Path(td) / "grandchild-survived"
    child = "import time; time.sleep(0.65); open(" + repr(str(marker)) + ",'w').write('bad')"
    code = ("import subprocess,sys,time\n"
            "p=subprocess.Popen([sys.executable,'-c'," + repr(child) + "])\n"
            "print(p.pid,flush=True)\n"
            "time.sleep(30)\n")
    r = K._run_worker_process([sys.executable, "-c", code], str(td), 0.20)
    assert r["timed_out"], r
    time.sleep(0.85)
    assert not marker.exists(), "grandchild survived outer worker timeout"
    return {"outer_timeout": True, "grandchild_reaped": True}


def test_caches(td):
    old_base = C.BASE
    try:
        C.BASE = td
        os.makedirs(Path(td) / "cache/bars")
        os.makedirs(Path(td) / "cache/val")
        M._BARS_MEM.clear(); M._BARS_STAT.clear()
        M._VAL_CACHE.clear(); M._VAL_STAT.clear()
        bp = Path(td) / "cache/bars/xx000001.json"
        bp.write_text(json.dumps({"bars": {"2026-01-01": {"close": 10}}}))
        assert M.load_local_bars("xx000001")["2026-01-01"]["close"] == 10
        # Same path, external atomic replacement, changed size + mtime.
        bp.write_text(json.dumps({"bars": {"2026-01-01": {"close": 11}, "2026-01-02": {"close": 12}}}))
        assert M.load_local_bars("xx000001")["2026-01-01"]["close"] == 11
        vp = Path(td) / "cache/val/xx000001.json"
        vp.write_text(json.dumps({"rows": [{"date": "2025-12-31", "pe_ttm": 8, "total_market_cap": 100}]}))
        assert M.valuation_at("2026-01-02")["xx000001"]["pe_ttm"] == 8
        st = vp.stat()
        vp.write_text(json.dumps({"rows": [{"date": "2026-01-01", "pe_ttm": 9, "total_market_cap": 101}]}))
        os.utime(vp, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000))
        assert M.valuation_at("2026-01-02")["xx000001"]["pe_ttm"] == 9
        return {"bars_external_write_reloaded": True, "valuation_refresh_reloaded": True}
    finally:
        C.BASE = old_base
        M._BARS_MEM.clear(); M._BARS_STAT.clear()
        M._VAL_CACHE.clear(); M._VAL_STAT.clear()


def test_recipient_dedup(td):
    old_state = K.STATE_DIR
    old_recipients = K.peer_recipients
    old_push = K.push_reports_to_agents
    calls = []
    recipients = {"a": {"inbox_address": "http://a", "inbox_token": "x"}}
    try:
        K.STATE_DIR = td
        K.peer_recipients = lambda: dict(recipients)
        def fake_push(board, md, cfg, agents_override=None):
            ids = sorted((agents_override or {}).keys())
            calls.append(ids)
            return {"sent": len(ids), "failed": 0, "results": {x: "ok" for x in ids}}
        K.push_reports_to_agents = fake_push
        board = {"asof": "2026-12-30"}
        r1 = K.deliver_report_once(board, "md", {}, "fp1")
        r2 = K.deliver_report_once(board, "md", {}, "fp1")
        assert r1["sent"] == 1 and r2.get("skipped"), (r1, r2)
        recipients["b"] = {"inbox_address": "http://b", "inbox_token": "x"}
        r3 = K.deliver_report_once(board, "md", {}, "fp1")
        r4 = K.deliver_report_once(board, "md", {}, "fp1")
        assert calls == [["a"], ["b"]], calls
        assert r3["sent"] == 1 and r4.get("skipped")
        return {"first_delivery": calls[0], "existing_not_resent": True,
                "new_recipient_only": calls[1], "all_delivered_skip": True}
    finally:
        K.STATE_DIR = old_state
        K.peer_recipients = old_recipients
        K.push_reports_to_agents = old_push


def main():
    with tempfile.TemporaryDirectory(prefix="stock-live-infra-test-") as td:
        result = {"ok": True, "worker": test_worker_group(td),
                  "caches": test_caches(td), "reports": test_recipient_dedup(td)}
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
