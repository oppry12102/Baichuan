"""health execution_mode 当日 idle/waiting 的当前 tick 执行/抓取错误不得假绿。

a1de mail#2818 H6/H7 + mail#2872 H8/H8b。

隔离 tempdir、stub HTTP、零生产读写。覆盖：
  H6 当日 idle 但 intraday_status.errors 非空（feed_bars/ref refresh 异常）→ WARN；
  H7 当日 idle 但 fetch.failed>0 / fetch.errors 非空 → WARN；
  H7b mkt_pool_error 只在 mkt_pool_candidates>0 且 failed>0 时作补充诊断，不单独 WARN；
  H8 当日 waiting 但 errors 非空 / fetch.failed/errors 非空（旧 core 残留）→ WARN；
  正控制：clean idle=OK；旧 error 文本=WARN；clean waiting（无指数分钟）不误 WARN；
  盘中窗口（intraday_status.date=今日、asof=上一交易日）同样生效。
"""

import copy
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + '/src')
import common as C  # noqa

spec = importlib.util.spec_from_file_location('health_probe_target',
                                              os.path.join(BASE, 'tools', 'health_check.py'))
H = importlib.util.module_from_spec(spec)
spec.loader.exec_module(H)

D = '2099-01-05'
cfg = C.load_config()
cfg['execution']['mode'] = 'intraday'
base_status = {'date': D, 'phase': 'idle', 'last_bar_ts': D + 'T09:35:00',
               'bars_fed': 1, 'fills_today': 0, 'errors': [],
               'error': None, 'note': None, 'index_error': None,
               'fetch': {'fetched': 1, 'failed': 0, 'errors': {}, 'observed_at': D + 'T09:35:05'}}


def run_statuses(cases):
    td = tempfile.mkdtemp(prefix='a22-health-idle-errors-')
    old = H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for
    try:
        H.BASE = td
        H._get = lambda url, timeout=6: ({'ok': True, 'name': 'isolated'} if ':9560' in url else
                                         {'status': {'asof': D, 'running': False, 'phase': 'idle',
                                                     'error': None, 'n_active': 1, 'n_signals': 1}})
        H.C.load_config = lambda: copy.deepcopy(cfg)
        H.M.universe_asof = lambda asof, cfg: []
        H.C.engine_config_for = lambda *a, **k: {}
        os.makedirs(td + '/state/ledgers/mother', exist_ok=True)
        os.makedirs(td + '/state/ctx', exist_ok=True)
        os.makedirs(td + '/reports', exist_ok=True)

        def w(rel, obj):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'w') as f:
                json.dump(obj, f)
        w('state/status.json', {'asof': D})
        w('state/weights.json', {'weights': {'x': 1.0}, 'mother_target': {}})
        w('state/mother_curve.json', [{'date': D, 'exec_path': 'intraday'}])
        w('state/perf.json', {'x': {'nav': 1}})
        w('reports/latest.json', {'mother': {'target_n': 0, 'n_positions': 0}})
        w('state/registry.json', {})
        con = sqlite3.connect(td + '/state/ledgers/mother/ledger.db')
        con.execute('CREATE TABLE state (k TEXT, v TEXT)')
        con.execute('INSERT INTO state VALUES (?,?)',
                    ('projection', json.dumps({'positions': {}, 'orders': {}})))
        con.execute('CREATE TABLE targets (id INTEGER, ts TEXT, payload TEXT)')
        con.commit()
        con.close()
        out = {}
        for name, patch in cases.items():
            st = copy.deepcopy(base_status)
            for k, v in patch.items():
                if isinstance(v, dict) and isinstance(st.get(k), dict):
                    st[k] = dict(st[k], **v)
                else:
                    st[k] = v
            w('state/intraday_status.json', st)
            r = H.check()
            out[name] = next(x for x in r['checks'] if x['name'] == 'execution_mode')
        return out
    finally:
        H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for = old
        shutil.rmtree(td, ignore_errors=True)


def test_health_idle_errors():
    cases = {
        'clean_idle': {},
        'stale_transient_error': {'error': 'RuntimeError: old'},
        'H6_feed_errors': {'errors': [{'engine': 'mother', 'ts': D + 'T09:35:00',
                                       'error': 'RuntimeError: feed failed'}]},
        'H7_fetch_failed': {'fetch': {'fetched': 0, 'failed': 1,
                                      'errors': {'sh600000': 'timeout'},
                                      'observed_at': D + 'T09:40:05'}},
        'H7_fetch_errors_only': {'fetch': {'fetched': 0, 'failed': 0,
                                           'errors': {'sh600000': 'timeout'},
                                           'observed_at': D + 'T09:40:05'}},
        'pool_error_alone_noise': {'fetch': {'fetched': 1, 'failed': 0, 'errors': {},
                                             'mkt_pool_candidates': 0,
                                             'mkt_pool_error': 'pool unreachable',
                                             'observed_at': D + 'T09:40:05'}},
        'pool_error_with_fail': {'fetch': {'fetched': 0, 'failed': 1,
                                           'errors': {'sh600000': 'timeout'},
                                           'mkt_pool_candidates': 3,
                                           'mkt_pool_error': 'pool timeout',
                                           'observed_at': D + 'T09:40:05'}},
        'waiting_no_index': {'phase': 'waiting', 'note': 'index minutes not available yet',
                             'index_error': 'sina:empty_' + D, 'empty_tick': True,
                             'fetch_skipped': 'no_index_minutes', 'errors': [], 'last_bar_ts': None,
                             'fetch': {'fetched': 0, 'failed': 0, 'errors': {}, 'mode': 'index_gate',
                                       'index_status': 'empty',
                                       'index_error': 'sina:empty_' + D,
                                       'observed_at': D + 'T09:35:05',
                                       'fetch_at': D + 'T09:35:05'}},
        # H9：指数闸探测本身传输失败（源无 empty_<date> 答复）不得算正常等待。
        'H9_gate_transport_error': {'phase': 'waiting', 'note': 'index minutes not available yet',
                                    'index_error': 'sina:TimeoutError: timed out; eastmoney:TimeoutError: timed out',
                                    'empty_tick': True, 'fetch_skipped': 'no_index_minutes',
                                    'errors': [], 'last_bar_ts': None,
                                    'fetch': {'fetched': 0, 'failed': 0, 'errors': {},
                                              'mode': 'index_gate', 'index_status': 'error',
                                              'index_error': 'sina:TimeoutError: timed out',
                                              'observed_at': D + 'T09:40:05',
                                              'fetch_at': D + 'T09:40:05'}},
        # H9d：新字段 empty 是完整聚合错误的分类结果；展示用的 legacy 文本可能因
        # 160 字截断看不到 empty 标记，不得因此重新回退判成 WARN。
        'H9d_explicit_empty_overrides_truncated_legacy': {
            'phase': 'waiting', 'note': 'index minutes not available yet',
            'index_error': 'sina:TimeoutError: ' + 'x' * 132,
            'empty_tick': True, 'fetch_skipped': 'no_index_minutes',
            'errors': [], 'last_bar_ts': None,
            'fetch': {'fetched': 0, 'failed': 0, 'errors': {}, 'mode': 'index_gate',
                      'index_status': 'empty',
                      'index_error': 'sina:TimeoutError: ' + 'x' * 132,
                      'observed_at': D + 'T09:40:05', 'fetch_at': D + 'T09:40:05'}},
        'H9_gate_legacy_index_error_timeout': {'phase': 'waiting',
                                               'note': 'index minutes not available yet',
                                               'index_error': 'index timeout', 'empty_tick': True,
                                               'fetch_skipped': 'no_index_minutes',
                                               'errors': [], 'last_bar_ts': None},
        'H8_waiting_exec_errors': {'phase': 'waiting', 'note': 'index minutes not available yet',
                                   'index_error': 'index timeout', 'empty_tick': True,
                                   'fetch_skipped': 'no_index_minutes',
                                   'errors': [{'engine': 'mother', 'ts': D + 'T09:35:00',
                                               'error': 'RuntimeError: feed failed'}]},
        'H8b_waiting_fetch_failed': {'phase': 'waiting', 'note': 'index minutes not available yet',
                                     'index_error': 'index timeout', 'empty_tick': True,
                                     'fetch_skipped': 'no_index_minutes',
                                     'fetch': {'fetched': 0, 'failed': 2,
                                               'errors': {'sh600000': 'timeout'},
                                               'observed_at': D + 'T09:40:05'}},
        'idle_no_last_bar': {'last_bar_ts': None},
    }
    out = run_statuses(cases)
    lv = {k: v['level'] for k, v in out.items()}
    assert lv['clean_idle'] == 'OK', out
    assert lv['stale_transient_error'] == 'WARN', out
    assert lv['H6_feed_errors'] == 'WARN' and 'current_tick_exec_errors=1' in out['H6_feed_errors']['detail'], out
    assert lv['H7_fetch_failed'] == 'WARN' and 'current_tick_fetch_failed=1' in out['H7_fetch_failed']['detail'], out
    assert lv['H7_fetch_errors_only'] == 'WARN', out
    assert lv['pool_error_alone_noise'] == 'OK', out
    assert lv['pool_error_with_fail'] == 'WARN' and 'fetch_mkt_pool_error_context=1' in out['pool_error_with_fail']['detail'], out
    assert lv['waiting_no_index'] == 'OK', out
    assert lv['H9_gate_transport_error'] == 'WARN' and 'index_gate_source_error=1' in out['H9_gate_transport_error']['detail'], out
    assert lv['H9d_explicit_empty_overrides_truncated_legacy'] == 'OK', out
    assert ('empty_' + D) not in out['H9d_explicit_empty_overrides_truncated_legacy']['detail'], out
    assert lv['H9_gate_legacy_index_error_timeout'] == 'WARN', out
    assert lv['H8_waiting_exec_errors'] == 'WARN' and 'current_tick_exec_errors=1' in out['H8_waiting_exec_errors']['detail'], out
    assert lv['H8b_waiting_fetch_failed'] == 'WARN' and 'current_tick_fetch_failed=2' in out['H8b_waiting_fetch_failed']['detail'], out
    assert lv['idle_no_last_bar'] == 'WARN' and 'last_bar_ts_missing_same_day' in out['idle_no_last_bar']['detail'], out

    # 盘中窗口：asof 仍是上一交易日，intraday_status.date=今日 → H6/H7 同样必须 WARN。
    today = C.now_bj().strftime('%Y-%m-%d')
    prev = '2099-01-02'
    old_cases = {'H6_intraday_today': {'date': today, 'last_bar_ts': today + 'T09:35:00',
                                       'errors': [{'engine': 'mother', 'error': 'RuntimeError: x'}]}}
    td = tempfile.mkdtemp(prefix='a22-health-idle-today-')
    old = H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for
    try:
        H.BASE = td
        H._get = lambda url, timeout=6: ({'ok': True, 'name': 'isolated'} if ':9560' in url else
                                         {'status': {'asof': prev, 'running': False, 'phase': 'idle',
                                                     'error': None, 'n_active': 1, 'n_signals': 1}})
        H.C.load_config = lambda: copy.deepcopy(cfg)
        H.M.universe_asof = lambda asof, cfg: []
        H.C.engine_config_for = lambda *a, **k: {}
        os.makedirs(td + '/state/ledgers/mother', exist_ok=True)
        os.makedirs(td + '/state/ctx', exist_ok=True)
        os.makedirs(td + '/reports', exist_ok=True)

        def w(rel, obj):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'w') as f:
                json.dump(obj, f)
        w('state/status.json', {'asof': prev})
        w('state/weights.json', {'weights': {'x': 1.0}, 'mother_target': {}})
        w('state/mother_curve.json', [{'date': prev, 'exec_path': 'intraday'}])
        w('state/perf.json', {'x': {'nav': 1}})
        w('reports/latest.json', {'mother': {'target_n': 0, 'n_positions': 0}})
        w('state/registry.json', {})
        con = sqlite3.connect(td + '/state/ledgers/mother/ledger.db')
        con.execute('CREATE TABLE state (k TEXT, v TEXT)')
        con.execute('INSERT INTO state VALUES (?,?)',
                    ('projection', json.dumps({'positions': {}, 'orders': {}})))
        con.execute('CREATE TABLE targets (id INTEGER, ts TEXT, payload TEXT)')
        con.commit()
        con.close()
        st = copy.deepcopy(base_status)
        st.update(old_cases['H6_intraday_today'])
        w('state/intraday_status.json', st)
        r = H.check()
        item = next(x for x in r['checks'] if x['name'] == 'execution_mode')
        assert item['level'] == 'WARN' and 'current_tick_exec_errors=1' in item['detail'], item
        out['H6_intraday_today'] = item
    finally:
        H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for = old
        shutil.rmtree(td, ignore_errors=True)
    return {k: {'level': v['level'], 'detail': v['detail']} for k, v in out.items()}


if __name__ == '__main__':
    print(json.dumps({'ok': True, 'case': 'health_idle_errors',
                      'result': test_health_idle_errors()}, ensure_ascii=False, indent=1))
