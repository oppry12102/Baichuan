"""intraday_status 生命周期与同日 prog 兜底边界回归（a1de mail#2780）。

隔离 tempdir、无网络、零生产写入。覆盖：
  H2 普通抓取 failed/errors/mkt_pool_error 是本次 fetch 观测，不被旧成功盖住；
  H3 空 tick 恢复真喂 bar 后 empty_tick/fetch_skipped 清理；
  H4 暂时 phase=error 后正常 idle 清旧 error；
  H5 D-1 no_index_minutes 的 note/index_error 不泄漏到 D 日正常 tick；
  G2 同日目标已重放时 prog 不并回已退出标的；目标未重放/仍有持仓挂单时保险仍在；
  H9d 首源长错误 + 第二源 empty 经真实聚合器后，分类看完整错误、存储仍截断；
  H9e 跨日 waiting 清上一交易日的 fills_tick/ref_refreshed。
"""

import copy
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + '/src')
import common as C, core as K, minute as MIN, market as M  # noqa

D, PREV, S = '2099-01-05', '2099-01-02', 'sh600000'


def bar(sym, ts, c=11.55):
    return {'symbol': sym, 'ts': f'{D}T{ts}', 'open': c, 'high': c + .05,
            'low': c - .05, 'close': c, 'volume': 3e6}


def test_status_lifecycle():
    td = tempfile.mkdtemp(prefix='a22-status-life-')
    old = (C.BASE, dict(K._ENG_CACHE), M.fetch_remote_pair, MIN.fetch_minutes, MIN.load_minutes,
           dict(M._FETCHED_TAIL), dict(M._LAST_FETCH), dict(M._BARS_MEM),
           K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P)
    try:
        C.get_engine_cls(); C.BASE = td
        for sub in ('state', 'state/ledgers', f'cache/minute/{D}', 'cache/bars',
                    'cache/actions', 'cache/val', 'reports', 'web', 'ops', 'data_plane'):
            os.makedirs(f'{td}/{sub}', exist_ok=True)
        K.STATE_DIR = td + '/state'; K.LEDGERS_DIR = td + '/state/ledgers'
        K.REGISTRY_P = td + '/state/registry.json'; K.INTRADAY_STATUS_P = td + '/state/intraday_status.json'
        K._ENG_CACHE.clear(); M._FETCHED_TAIL.clear(); M._LAST_FETCH.clear(); M._BARS_MEM.clear()
        C.atomic_write_json(K.REGISTRY_P, {})
        cfg = C.load_config(); cfg['execution']['mode'] = 'intraday'
        cfg['mother']['cash_initial'] = 1_000_000; cfg['engine_common']['max_single_weight'] = .95
        M.save_local_bars(S, {PREV: {'ts': PREV, 'open': 11.4, 'high': 11.5, 'low': 11.3,
                                     'close': 11.45, 'volume': 9e7, 'prev_close': 11.36,
                                     'src': 'mkt', 'sources': {'price': 'mkt', 'volume': 'mkt'}}})
        e = K.get_engine('mother', 'mother', cfg)
        e.bars[S] = {'symbol': S, 'ts': PREV, 'open': 11.4, 'high': 11.5, 'low': 11.3,
                     'close': 11.45, 'volume': 1, 'prev_close': 11.36}
        e.prev_close[S] = 11.45; e.trading_day = PREV
        e.pos[S] = {'qty': 10000, 'avail': 10000, 'last_price': 11.45, 'sector': None}
        e.marks[S] = 11.45; e.cash = 1_000_000 - 10000 * 11.45
        rr = e.submit_target({'strategy_version': 'x', 'reason': 'status lifecycle probe',
                              'targets': [{'symbol': S, 'weight': .95, 'declare': True}]})
        assert rr['ok'], rr
        p = K.get_prog(e); p.update(last_decided_asof=PREV, last_bar_date=PREV, intraday_fills=0)
        K.set_prog(e, p)
        M.fetch_remote_pair = lambda *a, **k: ({}, {'selected': 'none', 'errors': {},
                                                   'dates': {'d093': [], 'mkt': []}}, {'d093': {}, 'mkt': {}})
        idx = cfg['universe'].get('index_symbol', 'sh000300')
        MIN.fetch_minutes = lambda s, date, **k: ([bar(idx, '09:35:00')], 'sina', None)
        steps = [
            ({S: [bar(S, '09:35:00')]}, {'fetched': 1, 'failed': 0, 'sources': {'sina': 1},
                                         'errors': {}, 'mode': 'net'}),
            ({S: [bar(S, '09:35:00')]}, {'fetched': 0, 'failed': 1, 'sources': {},
                                         'errors': {S: 'timeout'}, 'mode': 'net'}),
            ({S: [bar(S, '09:35:00'), bar(S, '09:40:00', 11.56)]},
             {'fetched': 1, 'failed': 0, 'sources': {'sina': 1}, 'errors': {}, 'mode': 'net'}),
            ({S: [bar(S, '09:35:00'), bar(S, '09:40:00', 11.56), bar(S, '09:45:00', 11.57)]},
             {'fetched': 1, 'failed': 0, 'sources': {'sina': 1}, 'errors': {}, 'mode': 'net'}),
        ]
        cur = {'i': 0}
        def load_minutes(*a, **k):
            return copy.deepcopy(steps[cur['i']])
        MIN.load_minutes = load_minutes
        # 前一交易日曾处于 no_index_minutes：这些字段在下一交易日正常 tick 应清理。
        K.write_intraday_status(date=PREV, phase='waiting', note='index minutes not available yet',
                                index_error='old-index-error', empty_tick=True, fetch_skipped='old-skip',
                                last_bar_ts=PREV + 'T15:00:00', bars_fed=41, engines=41,
                                fills_today=1696, close_confirmed=True, close_corrections=3,
                                close_unconfirmed=2, close_unconfirmed_syms=[S, 'sh688836'],
                                close_deferred=['mother'])
        times = ['10:00:05', '10:05:05', '10:10:05', '10:15:05']
        results, statuses = [], []
        for i, hms in enumerate(times):
            cur['i'] = i
            if i == 3:
                # 与 server.intraday_loop 外层 except 完全相同的写法，模拟一个暂时异常。
                K.write_intraday_status(phase='error', error='RuntimeError: transient')
            r = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + 'T' + hms), cfg=cfg,
                                    minutes_override=None, engines_filter=['mother'], write_status=True)
            s = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
            results.append({'returned_bars_fed': r.get('bars_fed'),
                            'returned_fetch': r.get('fetch'), 'returned_errors': r.get('errors')})
            statuses.append({k: s.get(k) for k in
                             ('date', 'phase', 'error', 'note', 'index_error', 'last_bar_ts',
                              'bars_fed', 'engines', 'empty_tick', 'fetch_skipped', 'fetch')})
        out = {'steps': [{'time': t, 'result': r, 'status': s}
                         for t, r, s in zip(times, results, statuses)]}
        out['residuals'] = {
            'H2_current_fetch_failure_hidden': (statuses[1]['fetch'].get('failed') == 0
                                                and not statuses[1]['fetch'].get('errors')
                                                and results[1]['returned_fetch'].get('failed') == 1),
            'H3_empty_tick_stuck_after_recovery': (statuses[1]['empty_tick'] is True
                                                   and statuses[2]['empty_tick'] is True
                                                   and statuses[2]['last_bar_ts'] == D + 'T09:40:00'),
            'H4_error_text_stuck_after_phase_idle': (statuses[3]['phase'] == 'idle'
                                                     and statuses[3]['error'] == 'RuntimeError: transient'),
            'H5_cross_day_waiting_note_stuck': (statuses[0]['phase'] == 'idle'
                                                and statuses[0]['note'] == 'index minutes not available yet'
                                                and statuses[0]['index_error'] == 'old-index-error'),
        }
        assert not any(out['residuals'].values()), out
        # 不只检查布尔复现标记：逐项锁定恢复语义和 fetch 观测时点。
        assert statuses[1]['fetch']['failed'] == 1
        assert statuses[1]['fetch']['errors'] == {S: 'timeout'}
        assert statuses[1]['fetch']['observed_at'] == D + 'T10:05:05'
        assert statuses[1]['fetch']['fetch_at'] == statuses[1]['fetch']['observed_at']
        assert statuses[1]['last_bar_ts'] == statuses[0]['last_bar_ts']
        assert statuses[1]['bars_fed'] == statuses[0]['bars_fed']
        assert statuses[1]['engines'] == statuses[0]['engines']
        assert statuses[2]['empty_tick'] is False
        assert statuses[2]['fetch_skipped'] is None
        assert statuses[3]['phase'] == 'idle' and statuses[3]['error'] is None
        for st in statuses:
            assert st['note'] is None and st['index_error'] is None
            assert st['fetch_skipped'] is None
        # G2：同日目标已重放，prog 旧清单不得再并回已退出标的。
        ee = SimpleNamespace(current_target={'targets': [{'symbol': S}]}, pos={}, orders={})
        pp = {'intraday_date': D, 'intraday_syms': [S, 'sh688836']}
        gs = K._intraday_ledger_symbols(ee, pp, date=D)
        out['G_same_day_target_shrink'] = {
            'current_targets': [S], 'positions': [], 'open_orders': [],
            'prog_intraday_syms': [S, 'sh688836'], 'returned': gs,
            'stale_symbol_leaked': 'sh688836' in gs,
            'normal_scheduler_reachable': False,
            'reachability_note': '正常 09:00–15:30 禁止重决策；仅 force_intraday_override/直接改目标等非常规路径'
        }
        assert not out['G_same_day_target_shrink']['stale_symbol_leaked'], out
        assert gs == [S], out
        # current_target.targets 为空 = 目标未重放，必须保留完整 prog 恢复保险。
        unreplayed = SimpleNamespace(current_target={'targets': []}, pos={}, orders={})
        assert K._intraday_ledger_symbols(unreplayed, pp, date=D) == sorted([S, 'sh688836'])
        # 已退出目标但仍有持仓或未结挂单时，仍由 targets∪positions∪open 正常喂入。
        held = SimpleNamespace(current_target={'targets': [{'symbol': S}]},
                               pos={'sh688836': {'qty': 100}}, orders={})
        assert K._intraday_ledger_symbols(held, pp, date=D) == sorted([S, 'sh688836'])
        opened = SimpleNamespace(current_target={'targets': [{'symbol': S}]}, pos={},
                                 orders={'o': {'symbol': 'sh688836', 'state': 'open'}})
        assert K._intraday_ledger_symbols(opened, pp, date=D) == sorted([S, 'sh688836'])
        out['G_recovery_fallback'] = {'unreplayed_targets_full_prog': True,
                                      'held_symbol_kept': True, 'open_order_symbol_kept': True}

        # H2 扩展：空 tick 的 mkt_pool_error 同样是一次真实观测；上一收盘确认
        # 只以 prev_* 留档，不能与当前普通抓取混成一份成功 fetch。
        marker = {'confirmed': 1, 'failed': 0}
        K.write_intraday_status(date=D, phase='idle', fetch={
            'fetched': 1, 'failed': 0, 'errors': {}, 'close_confirmation': marker})
        statuses_before = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
        cur['i'] = 1
        # mkt_pool_error 只改变 fmeta；load_minutes 的分钟数据仍无新 bar。
        base_load = MIN.load_minutes
        def pool_error_load(*a, **k):
            mm, fm = base_load(*a, **k)
            fm['mkt_pool_error'] = 'temporary pool timeout'
            return mm, fm
        MIN.load_minutes = pool_error_load
        K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + 'T10:20:05'), cfg=cfg,
                            minutes_override=None, engines_filter=['mother'], write_status=True)
        sp = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
        out['H2_pool_error'] = {
            'fetch_failed': (sp.get('fetch') or {}).get('failed'),
            'mkt_pool_error': (sp.get('fetch') or {}).get('mkt_pool_error'),
            'prev_close_confirmation_preserved': (sp.get('fetch') or {}).get('prev_close_confirmation'),
            'last_bar_ts_preserved': sp.get('last_bar_ts') == statuses_before.get('last_bar_ts')}
        assert sp['fetch']['mkt_pool_error'] == 'temporary pool timeout', out
        assert sp['fetch']['prev_close_confirmation'] == marker, out
        assert sp['last_bar_ts'] == statuses_before['last_bar_ts'], out
        MIN.load_minutes = base_load

        # H8：no_index_minutes 分支也清旧 errors，并写入本 tick 指数闸观测，
        # 不得保留上一 tick 的个股 fetch.observed_at 冒充当前抓取。
        K.write_intraday_status(phase='error', error='RuntimeError: before waiting',
                                errors=[{'engine': 'mother', 'error': 'RuntimeError: old feed'}],
                                fetch={'fetched': 1, 'failed': 0, 'errors': {},
                                       'observed_at': D + 'T10:20:05',
                                       'close_confirmation': marker})
        MIN.fetch_minutes = lambda *a, **k: ([], 'sina', 'index timeout')
        rw = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + 'T10:25:05'), cfg=cfg,
                                 minutes_override=None, engines_filter=['mother'], write_status=True)
        sw = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
        out['waiting_clears_error'] = {'skipped': rw.get('skipped'), 'phase': sw.get('phase'),
                                       'error': sw.get('error'), 'note': sw.get('note'),
                                       'index_error': sw.get('index_error'),
                                       'empty_tick': sw.get('empty_tick'),
                                       'fetch_skipped': sw.get('fetch_skipped'),
                                       'errors': sw.get('errors'), 'fetch': sw.get('fetch'),
                                       'last_bar_ts': sw.get('last_bar_ts'),
                                       'bars_fed': sw.get('bars_fed'),
                                       'engines': sw.get('engines')}
        assert rw.get('skipped') == 'no_index_minutes', out
        assert sw['phase'] == 'waiting' and sw['error'] is None, out
        assert sw['note'] and sw['index_error'] == 'index timeout', out
        assert sw['empty_tick'] is True and sw['fetch_skipped'] == 'no_index_minutes', out
        assert sw['errors'] == [], out
        assert sw['fetch']['mode'] == 'index_gate', out
        assert sw['fetch']['observed_at'] == D + 'T10:25:05', out
        assert sw['fetch']['fetch_at'] == sw['fetch']['observed_at'], out
        assert sw['fetch']['fetched'] == 0 and sw['fetch']['failed'] == 0, out
        assert sw['fetch']['errors'] == {}, out
        assert sw['fetch']['index_error'] == 'index timeout', out
        # H9：'index timeout' 无 empty_<date> 答复 → 判为源故障（休市源答复含 empty_<date>）
        assert sw['fetch']['index_status'] == 'error', out
        assert sw['fetch']['prev_close_confirmation'] == marker, out
        assert sw['last_bar_ts'] == sp['last_bar_ts'], out
        assert sw['bars_fed'] == sp['bars_fed'] and sw['engines'] == sp['engines'], out
        assert rw['fetch']['observed_at'] == sw['fetch']['observed_at'], out
        # 连续 waiting 只刷新当前指数探测时点；prev_close_confirmation 不得层层嵌套。
        rw2 = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + 'T10:30:05'), cfg=cfg,
                                  minutes_override=None, engines_filter=['mother'], write_status=True)
        sw2 = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
        out['waiting_repeat'] = {'observed_at': sw2['fetch'].get('observed_at'),
                                 'prev_close_confirmation': sw2['fetch'].get('prev_close_confirmation'),
                                 'nested_prev_keys': sorted(k for k in sw2['fetch']
                                                            if k.startswith('prev_prev_'))}
        assert rw2['fetch']['observed_at'] == D + 'T10:30:05', out
        assert sw2['fetch']['prev_close_confirmation'] == marker, out
        assert not out['waiting_repeat']['nested_prev_keys'], out
        # H9c/H9d/H9e：新交易日（次日）首 tick 进 waiting，不得沿用上一交易日的
        # 日域摘要或单 tick 计数；首源长传输错误 + 第二源明确 empty 时，走真实
        # MIN.fetch_minutes 聚合器，分类必须看完整聚合错误（最多 300 字），不能先按
        # 展示长度 160 字截断再把 empty 误判成传输故障。
        ND = '2099-01-06'
        K.write_intraday_status(fills_tick=12, ref_refreshed=2)
        real_fetch = old[3]
        real_sina, real_em = MIN._fetch_sina, MIN._fetch_em
        try:
            MIN._fetch_sina = lambda *a, **k: (None, 'TimeoutError: ' + 'x' * 160)
            MIN._fetch_em = lambda *a, **k: ([], None)
            MIN.fetch_minutes = real_fetch
            abars, asrc, aerr = real_fetch('sh000300', ND, source='sina')
            out['H9d_real_aggregator'] = {
                'bars': abars, 'source': asrc, 'error': aerr, 'error_len': len(aerr or ''),
                'empty_marker_pos': (aerr or '').find('empty_' + ND),
                'first160_has_empty': ('empty_' + ND) in (aerr or '')[:160]}
            assert abars is None and asrc is None, out
            assert len(aerr) > 160 and ('empty_' + ND) in aerr, out
            assert ('empty_' + ND) not in aerr[:160], out
            K.intraday_run_once(date=ND, now=C.get_parse_cn_ts()(ND + 'T09:35:05'), cfg=cfg,
                                minutes_override=None, engines_filter=['mother'], write_status=True)
        finally:
            MIN._fetch_sina, MIN._fetch_em = real_sina, real_em
        sw3 = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
        out['waiting_cross_day'] = {k: sw3.get(k) for k in
                                    ('date', 'phase', 'last_bar_ts', 'bars_fed', 'engines',
                                     'fills_today', 'fills_tick', 'ref_refreshed', 'empty_tick',
                                     'index_error', 'close_confirmed', 'close_corrections',
                                     'close_unconfirmed', 'close_unconfirmed_syms', 'close_deferred')}
        out['waiting_cross_day']['index_status'] = sw3['fetch'].get('index_status')
        out['waiting_cross_day']['fetch_index_error'] = sw3['fetch'].get('index_error')
        assert sw3['date'] == ND and sw3['phase'] == 'waiting', out
        assert sw3['last_bar_ts'] is None and sw3['fills_today'] is None, out
        assert sw3['bars_fed'] == 0 and sw3['engines'] == 0, out
        assert sw3['close_confirmed'] is None and sw3['close_corrections'] is None, out
        assert sw3['close_unconfirmed'] is None and sw3['close_unconfirmed_syms'] is None, out
        assert sw3['close_deferred'] is None, out
        assert sw3['fetch']['index_status'] == 'empty', out
        assert sw3['fills_tick'] is None and sw3['ref_refreshed'] is None, out
        assert sw3['index_error'] == aerr[:160], out
        assert sw3['fetch']['index_error'] == aerr[:160], out
        assert ('empty_' + ND) not in sw3['fetch']['index_error'], out
        out['waiting_cross_day_close_fields_cleared'] = True
        out['H9d_classified_before_display_truncation'] = True
        out['H9e_cross_day_tick_fields_cleared'] = True
        e.db.close()
        return out
    finally:
        (C.BASE, _c, M.fetch_remote_pair, MIN.fetch_minutes, MIN.load_minutes, _t, _l, _m,
         K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P) = old
        K._ENG_CACHE.clear(); K._ENG_CACHE.update(_c)
        M._FETCHED_TAIL.clear(); M._FETCHED_TAIL.update(_t)
        M._LAST_FETCH.clear(); M._LAST_FETCH.update(_l)
        M._BARS_MEM.clear(); M._BARS_MEM.update(_m)
        shutil.rmtree(td, ignore_errors=True)


if __name__ == '__main__':
    print(json.dumps({'ok': True, 'case': 'status_lifecycle',
                      'result': test_status_lifecycle()}, ensure_ascii=False, indent=1))
