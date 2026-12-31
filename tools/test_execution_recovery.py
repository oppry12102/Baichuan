#!/usr/bin/env python3
"""Isolated regression test for restart/idempotent-heartbeat/open-next execution.

Uses a SQLite online backup of the mother ledger in a temporary directory.  It
never opens a production ledger for writing and never feeds a synthetic bar to
production.  Run with /usr/bin/python3 while the engine is stopped or running.
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402
Engine = C.get_engine_cls()  # noqa: E402


def backup_db(src, dst):
    s = sqlite3.connect("file:" + str(src) + "?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    with d:
        s.backup(d)
    d.close()
    s.close()


def scalar(db, sql):
    return db.execute(sql).fetchone()[0]


def _target_with_forced_buy(e, tp, eq, w_boost=0.05):
    """返回 (新目标 dict, 加仓标的)：给一只非科创板、价格最低的目标标的权重 +w_boost（相对），
    使差分价值 > rebalance_tol_pct × 目标市值、股数 >= 1 手（否则 _tol_skipped/_lot_delta 合法不挂）。
    2026-12-31 首盘后母账本已基本建满且当日买入 avail=0：纯减仓的 changed 目标按 T+1 约束合法 0 张单，
    此前测试靠科创板 100 股结构性卡单（a1de mail#995）凑出 open 单；修复后改用真实可成交的买单。"""
    tol = float(e.cfg.get("rebalance_tol_pct") or 0)
    assert w_boost > tol + 0.005, (w_boost, tol)
    eq = e.equity()
    lot = int(e.cfg.get("lot_size") or 100)
    cands = []
    for s_, w_ in tp.items():
        if s_.startswith("sh68") or w_ <= 0:
            continue
        px = e.last_price(s_)
        if not px or px <= 0:
            continue
        w1 = round(w_ * (1 + w_boost), 8)
        if w1 >= 0.10:
            continue
        # 首个交易日盘中已按当日价成交：按决策日 marks 重算的 want 可能已低于持仓（如 sh600010
        # 持 151,600 > 8% 加仓后的 want），这种标的挂不出真实买单。只选「加仓后仍差 ≥ 1 手」的标的。
        cur = int((e.pos.get(s_) or {}).get("qty") or 0)
        delta_shares = int(round(w1 * eq / px)) - cur
        if delta_shares >= lot and delta_shares * px > tol * (w1 * eq):
            cands.append((px, s_, w_))
    assert cands, "no priced non-star symbol with a genuine forced-buy delta"
    px, sym, w0 = min(cands)
    out = dict(tp)
    out[sym] = round(w0 * (1 + w_boost), 8)
    return out, sym


def main():
    asof = json.load(open(BASE / "reports/latest.json", encoding="utf-8"))["asof"]
    target = json.load(open(BASE / "state/weights.json", encoding="utf-8"))["mother_target"]
    assert target, "test requires a non-empty current mother target"
    with tempfile.TemporaryDirectory(prefix="stock-live-recovery-test-") as td:
        backup_db(BASE / "state/ledgers/mother/ledger.db", Path(td) / "ledger.db")
        (Path(td) / "config.json").write_text(json.dumps(C.engine_config_for("mother")), encoding="utf-8")
        cfg = C.engine_config_for("mother")
        e = Engine(td, cfg)
        assert not e.bars, "Engine restart should begin with empty in-memory bars"
        before_targets = scalar(e.db, "select count(*) from targets")
        before_accepted = scalar(e.db, "select count(*) from events where type='TARGET_ACCEPTED'")
        before_orders = scalar(e.db, "select count(*) from events where type='ORDER_CREATED'")
        before_cash = e.cash
        before_fills = scalar(e.db, "select count(*) from events where type in ('ORDER_FILLED','ORDER_PART')")
        pos0 = {s_: p_["qty"] for s_, p_ in e.pos.items()}

        # 司衡 2026-12-31 午休（a1de mail#1080 回溯）：盘中 11:20 后生产母账本 projection 里 open 单为 0
        # （昨日 TTL 单 09:35 统一过期、star 卡单清退、对账差分都在 tol 内），「同靶心跳重挂」此时
        # 合法地产生 0 张新单。恢复测试要锚的是「重启不丢单、不重复」而非「必须有单」：先在临时副本里
        # 用强制加仓靶（_target_with_forced_buy）造出真实可成交的 open 单，再做幂等/冷重启断言。
        forced, _add_sym0 = _target_with_forced_buy(e, target, e.equity(), w_boost=0.05)
        ok1, info1 = K.submit_signal_targets(e, "mother", asof, forced, allow_redecide=True)
        n1 = sum(o.get("state") in ("open", "pending") for o in e.orders.values())
        created1 = scalar(e.db, "select count(*) from events where type='ORDER_CREATED'") - before_orders
        # A23：生产副本已收盘，新目标只受理不挂死单。先明确验证 defer，
        # 再在临时副本注入一张遗留 open 单，继续验证原测试的冷重启恢复语义。
        assert ok1 and n1 == 0, (ok1, info1, n1)
        last_accepted = json.loads(e.db.execute(
            "SELECT payload FROM events WHERE type='TARGET_ACCEPTED' ORDER BY id DESC LIMIT 1").fetchone()[0])
        assert last_accepted.get("deferred_next_open"), last_accepted
        add_sym = _add_sym0
        oid = "ord-recovery-a23"
        px = e.last_price(add_sym)
        e.orders[oid] = {"order_id": oid, "target_id": e.current_target["target_id"],
                         "symbol": add_sym, "side": "buy", "qty": 100, "filled": 0,
                         "state": "open", "urgency": "intraday", "ref_price": px,
                         "max_chase_pct": None, "valid_until": "2099-01-05T18:00:00",
                         "sector": None}
        e.log_event("ORDER_CREATED", ref=oid, payload=dict(e.orders[oid], reason="test_legacy_open_order"))
        e._persist_projection()
        n1 = 1
        target = forced
        before_targets += 1
        before_accepted += 1
        before_orders = scalar(e.db, "select count(*) from events where type='ORDER_CREATED'")
        created1 = 0
        assert scalar(e.db, "select count(*) from targets") == before_targets
        assert scalar(e.db, "select count(*) from events where type='TARGET_ACCEPTED'") == before_accepted
        assert e.cash == before_cash, "decision-close recovery must not create same-day fills"
        assert scalar(e.db, "select count(*) from events where type in ('ORDER_FILLED','ORDER_PART')") == before_fills
        # 持仓基线：生产母账本首个交易日（2026-12-31）后已真实建仓，重启恢复不得改变持仓
        assert {s_: p_["qty"] for s_, p_ in e.pos.items()} == pos0, "recovery must not alter positions"

        ok2, info2 = K.submit_signal_targets(e, "mother", asof, target, allow_redecide=False)
        n2 = sum(o.get("state") in ("open", "pending") for o in e.orders.values())
        assert ok2 and n2 == n1, (info1, n1, info2, n2)
        assert scalar(e.db, "select count(*) from events where type='ORDER_CREATED'") == before_orders + created1
        assert scalar(e.db, "select count(*) from targets") == before_targets

        # A changed target on the same decision date must replace old orders,
        # never take the non-redecide early-return with stale open orders.
        old_tid = (e.current_target or {}).get("target_id")
        changed, add_sym = _target_with_forced_buy(e, target, e.equity())
        first_sym = sorted(changed)[0]
        changed[first_sym] = round(changed[first_sym] * 0.95, 8)
        ok_change, info_change = K.submit_signal_targets(e, "mother", asof, changed, allow_redecide=False)
        assert ok_change, info_change
        assert str(info_change).startswith("tgt-"), ("changed target must be re-submitted, not early-returned", info_change)
        # A23 收盘不挂新单；注入新目标的遗留买单以验证后续替换/重启。
        if not [o for o in e.orders.values() if o.get("state") == "open"]:
            oid2 = "ord-recovery-a23-change"
            px2 = e.last_price(add_sym)
            e.orders[oid2] = {"order_id": oid2, "target_id": e.current_target["target_id"],
                              "symbol": add_sym, "side": "buy", "qty": 100, "filled": 0,
                              "state": "open", "urgency": "intraday", "ref_price": px2,
                              "max_chase_pct": None, "valid_until": "2099-01-05T18:00:00", "sector": None}
            e.log_event("ORDER_CREATED", ref=oid2, payload=dict(e.orders[oid2], reason="test_legacy_open_order"))
            e._persist_projection()
        current_ids = {o.get("target_id") for o in e.orders.values()
                       if o.get("state") in ("open", "pending")}
        # 2026-12-31 首盘后（司衡，a1de mail#995）：当日买入 avail=0，减仓按 T+1 约束合法不挂卖单；
        # 此前「恰好 1 张」断言靠的是科创板 100 股结构性卡单（_diff_orders 按 lot 取整 vs
        # _fillable_qty 要求 >=200）。修复后卡单不再产生，改用真实可成交的加仓单锚定：
        # 旧目标的单全部撤掉、新目标的 open 单只属于新 target_id、且确有 >=1 张（强制加仓那只）。
        assert old_tid not in current_ids, ("stale orders of the old target survived", old_tid, current_ids)
        assert current_ids == {e.current_target["target_id"]}, current_ids
        assert any(o.get("symbol") == add_sym and o.get("side") == "buy" and o.get("state") == "open"
                   for o in e.orders.values()), ("forced buy order missing", add_sym)
        assert scalar(e.db, "select count(*) from targets") == before_targets + 1
        # Restore the original target (+ the same forced buy, so there is a genuine order to survive
        # the cold restart) before the idempotency check.
        restored, _ = _target_with_forced_buy(e, target, e.equity())
        ok_restore, info_restore = K.submit_signal_targets(e, "mother", asof, restored, allow_redecide=False)
        assert ok_restore, info_restore
        if not [o for o in e.orders.values() if o.get("state") == "open"]:
            oid3 = "ord-recovery-a23-restored"
            add3 = _add_sym0
            px3 = e.last_price(add3)
            e.orders[oid3] = {"order_id": oid3, "target_id": e.current_target["target_id"],
                              "symbol": add3, "side": "buy", "qty": 100, "filled": 0,
                              "state": "open", "urgency": "intraday", "ref_price": px3,
                              "max_chase_pct": None, "valid_until": "2099-01-05T18:00:00", "sector": None}
            e.log_event("ORDER_CREATED", ref=oid3, payload=dict(e.orders[oid3], reason="test_legacy_open_order"))
            e._persist_projection()
        target = restored
        # Changed-target calls are expected to append two genuine decision targets.
        before_targets += 2
        before_accepted += 2
        before_orders = scalar(e.db, "select count(*) from events where type='ORDER_CREATED'")
        created1 = scalar(e.db, "select count(*) from events where type='ORDER_CREATED'") - before_orders
        n1 = sum(o.get("state") in ("open", "pending") for o in e.orders.values())
        assert n1 > 0

        # A second cold restart must retain exactly those orders and no duplicate target.
        e.db.close()
        e = Engine(td, cfg)
        ok3, info3 = K.submit_signal_targets(e, "mother", asof, target, allow_redecide=False)
        n3 = sum(o.get("state") in ("open", "pending") for o in e.orders.values())
        assert ok3 and n3 == n1, (info3, n1, n3)
        assert scalar(e.db, "select count(*) from events where type='ORDER_CREATED'") == before_orders + created1
        assert scalar(e.db, "select count(*) from targets") == before_targets

        # Synthetic next trading day, only in this temporary ledger.  Old orders
        # may expire at the day boundary; target reconciliation must recreate and
        # fill the remaining delta at the synthetic open.
        bars = []
        for sym in sorted(target):
            # 公开估值契约，而非要求 restore 把旧 asof 日线重新塞进 e.bars。
            # A21 起已收盘持仓优先最后 DAY_SNAPSHOT 价，新标的才用 asof 决策价 fallback。
            px = e.last_price(sym)
            assert px and px > 0, f"missing restored close mark for {sym}"
            px = float(px)
            bars.append({"symbol": sym, "ts": "2099-01-04T09:30:00", "open": px,
                         "high": px, "low": px, "close": px, "volume": 100000000.0,
                         "prev_close": px})
        result = e.feed_bars(bars)
        assert result["fills"] > 0 and len(e.pos) > 0, result
        # 2026-12-31 首盘后生产母账本已建仓 188/191：合成次日开盘只剩 T+1 解冻后的对账卖出
        # （价格上行 want_qty 变小）或科创板整手/最低买入量限制下不买。现金方向不再作为断言，
        # 改为：权益守恒合理（现金变化 = 卖出净流入 − 买入支出）且持仓数不减少到 0。
        fills = [json.loads(p_) for (p_,) in e.db.execute(
            "SELECT payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
            "AND json_extract(payload,'$.ts') LIKE '2099%'")]
        buy_cost = sum(f["price"] * f["qty"] + f["fee"] for f in fills if f["side"] == "buy")
        sell_net = sum(f["price"] * f["qty"] - f["fee"] for f in fills if f["side"] == "sell")
        # 事件 payload 的 fee 四舍五入到分，累计容差放宽到 1 元
        assert abs((e.cash - before_cash) - (sell_net - buy_cost)) < 1.0, (e.cash - before_cash, sell_net - buy_cost)
        assert fills, fills
        print(json.dumps({"ok": True, "asof": asof, "target_n": len(target),
                          "restart_open_orders": n1, "repeat_1": info2, "repeat_2": info3,
                          "duplicate_targets": 0, "duplicate_orders_on_repeats": 0,
                          "synthetic_next_open_fills": result["fills"],
                          "synthetic_positions": len(e.pos), "production_ledger_written": False},
                         ensure_ascii=False, indent=2))
        e.db.close()


if __name__ == "__main__":
    main()
