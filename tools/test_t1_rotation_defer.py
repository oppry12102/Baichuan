#!/usr/bin/env python3
"""A23：已收盘日只受理换仓目标，次日解冻后差分；临时账本，零生产写入。"""
import json
import sys
import tempfile
from pathlib import Path
BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402
Engine = C.get_engine_cls()
D0, D1 = "2099-01-02", "2099-01-05"
A, B = "sh600000", "sz000001"


def bar(sym, day, ts, close, vol=5e6):
    return {"symbol": sym, "ts": f"{day}T{ts}", "open": close, "high": close,
            "low": close, "close": close, "volume": vol}


def main():
    with tempfile.TemporaryDirectory(prefix="stock-live-a23-") as td:
        cfg = C.engine_config_for("mother")
        cfg.update(cash_initial=1_000_000.0, max_single_weight=.95,
                   rebalance_tol_lots=1, rebalance_tol_pct=0.0)
        (Path(td) / "config.json").write_text(json.dumps(cfg))
        e = Engine(td, cfg)
        e.bars[A] = bar(A, D0, "15:00:00", 10)
        e.prev_close[A] = 10
        e.trading_day = D0
        r = e.submit_target({"strategy_version": "a23-init", "reason": "A23初始建仓",
                             "targets": [{"symbol": A, "weight": .5, "declare": True}]})
        assert r["ok"], r
        e.feed_bars([bar(A, D0, "09:35:00", 10)])
        e.feed_bars([bar(A, D0, "15:00:00", 10)])
        qty = e.pos[A]["qty"]
        assert qty > 0 and e.pos[A]["avail"] == 0 and e._day_closed == D0
        n_orders = len([o for o in e.orders.values() if o["state"] == "open"])
        # 收盘换到 B；A 的卖单因 T+1 不能挂，B 的买单也必须延后，而非超额死单。
        e.bars[B] = bar(B, D0, "15:00:00", 20)
        r2 = e.submit_target({"strategy_version": "a23-rotate", "reason": "A23收盘换仓",
                              "targets": [{"symbol": B, "weight": .5, "declare": True}]})
        assert r2["ok"] and r2["orders"] == [], r2
        open0 = [o for o in e.orders.values() if o["state"] == "open"]
        assert len(open0) == n_orders == 0, open0
        accepted = json.loads(e.db.execute(
            "SELECT payload FROM events WHERE type='TARGET_ACCEPTED' ORDER BY id DESC LIMIT 1").fetchone()[0])
        assert accepted["deferred_next_open"] and accepted["orders"] == []
        # 冷启动也能从 TARGET_ACCEPTED 恢复目标；仍然 0 单。
        e.db.close()
        e = Engine(td, cfg)
        assert e.current_target["targets"][0]["symbol"] == B
        assert not [o for o in e.orders.values() if o["state"] == "open"]
        before = e.db.execute("SELECT count(*) FROM events").fetchone()[0]
        # 次日首根：先解冻，再创建卖单并当根成交，B 买单由同批持续对账创建。
        e.feed_bars([bar(A, D1, "09:35:00", 10), bar(B, D1, "09:35:00", 20)])
        assert e.pos.get(A, {}).get("qty", 0) == 0, e.pos
        assert e.pos[B]["qty"] > 0 and e.pos[B]["avail"] == 0, e.pos
        fills = [json.loads(x[0]) for x in e.db.execute(
            "SELECT payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') AND id>?",
            (before,)).fetchall()]
        assert any(x["symbol"] == A and x["side"] == "sell" for x in fills), fills
        assert any(x["symbol"] == B and x["side"] == "buy" for x in fills), fills
        # 目标外 A 清仓 + B 新建，现金永不为负。
        assert e.cash >= 0
        print(json.dumps({"ok": True, "closed_day_open_orders": len(open0),
                          "deferred_next_open": accepted["deferred_next_open"],
                          "next_day_fills": [{"symbol": x["symbol"], "side": x["side"],
                                              "qty": x["qty"], "ts": x["ts"]} for x in fills],
                          "cash": round(e.cash, 2), "B_qty": e.pos[B]["qty"],
                          "B_avail": e.pos[B]["avail"], "production_ledger_written": False},
                         ensure_ascii=False, indent=2))
        e.db.close()


if __name__ == "__main__":
    main()
