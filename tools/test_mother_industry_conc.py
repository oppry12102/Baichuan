"""health mother_industry_conc 只读观察项（810f mail#3710 平台层行业集中度口径）。

隔离 tempdir、stub HTTP/universe、零生产读写。覆盖：
  A 正常：母目标 3 只电子设备 + 1 只金融，按 EM2016 一级行业归并，top 占比/基准占比/HHI 正确，恒 OK；
  B 缺 industry.json → OK unavailable（不 WARN、不 FAIL）；
  C 母目标里含行业表没有的标的 → 归「未分类」并计 unknown；
  D 该检查不改变 verdict：无其它 WARN 时（sources 空、无账本问题）verdict 不为 FAIL。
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


def run_case(mt, ind, univ):
    td = tempfile.mkdtemp(prefix='a22-health-indconc-')
    old = (H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for)
    try:
        H.BASE = td
        H._get = lambda url, timeout=6: ({'ok': True, 'name': 'isolated'} if ':9560' in url else
                                         {'status': {'asof': D, 'running': False, 'phase': 'idle',
                                                     'error': None, 'n_active': 1, 'n_signals': 1}})
        H.C.load_config = lambda: copy.deepcopy(cfg)
        H.M.universe_asof = lambda asof, cfg: list(univ)
        H.C.engine_config_for = lambda *a, **k: {}
        os.makedirs(td + '/state/ledgers/mother', exist_ok=True)
        os.makedirs(td + '/state/ctx', exist_ok=True)
        os.makedirs(td + '/reports', exist_ok=True)
        os.makedirs(td + '/cache/fund', exist_ok=True)

        def w(rel, obj):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'w') as f:
                json.dump(obj, f)
        w('state/status.json', {'asof': D})
        w('state/weights.json', {'weights': {'x': 1.0}, 'mother_target': mt})
        w('state/mother_curve.json', [{'date': D, 'exec_path': 'intraday'}])
        w('state/perf.json', {'x': {'nav': 1}})
        w('reports/latest.json', {'mother': {'target_n': 0, 'n_positions': 0}})
        w('state/registry.json', {})
        if ind is not None:
            w('cache/fund/industry.json', ind)
        con = sqlite3.connect(td + '/state/ledgers/mother/ledger.db')
        con.execute('CREATE TABLE state (k TEXT, v TEXT)')
        con.execute('INSERT INTO state VALUES (?,?)',
                    ('projection', json.dumps({'positions': {}, 'orders': {}})))
        con.execute('CREATE TABLE targets (id INTEGER, ts TEXT, payload TEXT)')
        con.commit()
        con.close()
        r = H.check()
        item = next(x for x in r['checks'] if x['name'] == 'mother_industry_conc')
        return item, r['verdict'], [c['name'] for c in r['checks']]
    finally:
        (H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for) = old
        shutil.rmtree(td, ignore_errors=True)


def main():
    ind = {'ind': {'sh600000': '电子设备', 'sh600001': '电子设备', 'sh600002': '电子设备',
                   'sh600003': '金融', 'sh600004': '金融'}}
    univ = ['sh600000', 'sh600001', 'sh600002', 'sh600003', 'sh600004']
    mt = {'sh600000': 0.3, 'sh600001': 0.3, 'sh600002': 0.2, 'sh600003': 0.2}
    a, verdict, names = run_case(mt, ind, univ)
    assert a['level'] == 'OK', a
    assert 'top=电子设备 80.0%' in a['detail'], a
    assert 'universe 电子设备 60.0%' in a['detail'], a
    assert 'n_ind=2' in a['detail'] and 'unknown=0' in a['detail'], a
    assert 'pit_ref: 长期顶行业=金融' in a['detail'], a  # 点时回放注脚（810f mail#3785）
    assert '归因(810f #3846): 44/45腿普押' in a['detail'] and '权重倍数1.27(银行1.69)' in a['detail'], a
    assert not any(n.endswith('_fail') for n in names), names

    b, _, _ = run_case(mt, None, univ)
    assert b['level'] == 'OK' and 'unavailable' in b['detail'], b

    c, _, _ = run_case(dict(mt, sz000999=0.1), ind, univ)
    assert c['level'] == 'OK' and 'unknown=1' in c['detail'] and '未分类' in c['detail'], c

    # 行业恒 OK：即便极端集中也不得变 WARN/FAIL（平台不设行业软顶）
    ext = {'sh600000': 0.9, 'sh600003': 0.1}
    d, _, _ = run_case(ext, ind, univ)
    assert d['level'] == 'OK' and 'top=电子设备 90.0%' in d['detail'], d
    print(json.dumps({'ok': True, 'case': 'mother_industry_conc',
                      'A': a['detail'], 'B': b['detail'], 'C': c['detail'], 'D': d['detail']},
                     ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
