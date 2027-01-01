"""A/H 溢价 20 日变化（e62e，round61）：同一法人的 A 股相对 H 股溢价在 20 个交易日内的变化，取负。

机制：同一公司、同一现金流在两地上市，A 股相对 H 股变贵（溢价走阔）之后 A 股未来收益偏弱；
溢价收窄（A股相对变便宜）的 A 股未来偏强。这是**跨市场相对价值**，不是 A 股自身动量/反转：
同一子集、同一口径下「-A 腿 20 日收益」的 top20 超额为 -0.10%(t-0.36)，而对 A 腿 20 日收益单独做
秩残差后本因子 IC 仍 +0.065(t3.34)、top20 +0.33%(t1.41)。与池内 45 个信号逐对比较：max|rho|=0.165
(d7d0__ma_band_trend)、top20 最大重合 16.8% (c183__ep_value)，是池内尚未使用的数据域。

打分（严格点时）：
  raw(j) = -[log A_j - log A_{j-20}] + [log Hff(j-1) - log Hff(j-21)]
    A_j    = ctx bars 中该股在 A 股交易日 j 的复权收盘（比率=总收益，与复权锚点无关）；
    Hff(d) = 日期 <= d 的最后一根 H 股前复权收盘。决策日 j 只用 j-1 的 H 收盘：港股 16:00 收盘晚于
             A 股 15:00，用 j 日 H 收盘会偷看 1 小时，故一律滞后 1 个 A 股交易日；
    汇率腿在检验中与去掉它的结果逐期秩相关 1.000（20 日汇率变动 <2%），生产版不引入汇率依赖。
  score = 最近 K=10 个 A 股交易日 raw 的等权均值（每期只用当期可见数据重算，无未来信息）。
  只对「点时宇宙 ∩ 有 H 腿」的股票打分（约 60~78/200），不补零；H 腿缺失或陈旧（>10 自然日）则该股当期不打分。

数据：腾讯 web.ifzq.gtimg.cn hkfqkline（H 股前复权日线），按需联网拉取、进程内缓存、严格截到 <= asof；
      联网失败时回退到 local_state/hk_qfq_recent.json（作者维护的快照，同样受 10 日陈旧度硬约束）。
      A->H 映射为预注册名称规则（同名 / A 名+股份/集团/证券/银行/电力股份/…，排除子公司与关联方）
      得到的 123 对常量，规则与逐对质检见 playbook「A/H 溢价」一节。
无运行时写盘；网络不可用且快照过期时返回 {}（当日空仓），不拿陈旧 H 价硬算。
"""
import bisect
import json
import math
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

W = 20            # 溢价变化窗口（A 股交易日）
K = 10            # 分数时间平滑窗口（A 股交易日）
MIN_RAW = 5       # K 期内至少有效的 raw 个数（= K//2，与研究口径一致）
STALE_DAYS = 10   # H 腿陈旧度上限（自然日）
HK_BARS = 400     # 每次拉取的 H 股日线根数（决策只需最近 ~35 根，留足余量）
FETCH_BUDGET_S = 20.0   # 联网总预算；超出后剩余标的直接走本地快照
INDEX_SYM = "sh000300"

AH_MAP = {
    "sh600011": "00902", "sh600016": "01988", "sh600026": "01138", "sh600027": "01071",
    "sh600030": "06030", "sh600031": "06031", "sh600036": "03968", "sh600050": "00762",
    "sh600188": "01171", "sh600196": "02196", "sh600276": "01276", "sh600332": "00874",
    "sh600362": "00358", "sh600547": "01787", "sh600585": "00914", "sh600600": "00168",
    "sh600660": "03606", "sh600690": "06690", "sh600801": "06655", "sh600875": "01072",
    "sh600941": "00941", "sh600958": "03958", "sh600988": "06693", "sh600999": "06099",
    "sh601066": "06066", "sh601088": "01088", "sh601111": "00753", "sh601127": "09927",
    "sh601186": "01186", "sh601211": "02611", "sh601238": "02238", "sh601288": "01288",
    "sh601298": "06198", "sh601318": "02318", "sh601328": "03328", "sh601336": "01336",
    "sh601390": "00390", "sh601398": "01398", "sh601598": "00598", "sh601600": "02600",
    "sh601601": "02601", "sh601607": "02607", "sh601618": "01618", "sh601628": "02628",
    "sh601633": "02333", "sh601658": "01658", "sh601668": "03311", "sh601688": "06886",
    "sh601727": "02727", "sh601728": "00728", "sh601766": "01766", "sh601788": "06178",
    "sh601857": "00857", "sh601865": "06865", "sh601881": "06881", "sh601888": "01880",
    "sh601898": "01898", "sh601899": "02899", "sh601916": "02016", "sh601919": "01919",
    "sh601939": "00939", "sh601988": "03988", "sh601991": "00991", "sh601992": "02009",
    "sh601995": "03908", "sh601998": "00998", "sh603228": "03228", "sh603259": "02359",
    "sh603288": "03288", "sh603296": "03296", "sh603501": "00501", "sh603986": "03986",
    "sh603993": "03993", "sh605499": "09980", "sh688008": "06809", "sh688009": "03969",
    "sh688036": "02636", "sh688185": "06185", "sh688187": "03898", "sh688235": "06160",
    "sh688249": "02249", "sh688347": "01347", "sh688506": "02615", "sh688981": "00981",
    "sz000039": "02039", "sz000063": "00763", "sz000157": "01157", "sz000166": "06806",
    "sz000333": "00300", "sz000338": "02338", "sz000776": "01776", "sz000898": "00347",
    "sz001246": "02245", "sz001289": "00916", "sz001389": "01989", "sz002050": "02050",
    "sz002202": "02208", "sz002352": "06936", "sz002384": "02384", "sz002460": "01772",
    "sz002466": "09696", "sz002475": "02475", "sz002594": "01211", "sz002600": "01688",
    "sz002714": "02714", "sz002821": "06821", "sz002936": "06196", "sz300223": "03223",
    "sz300308": "03308", "sz300347": "03347", "sz300408": "06951", "sz300433": "06613",
    "sz300450": "00470", "sz300476": "02476", "sz300661": "03661", "sz300750": "03750",
    "sz300757": "03757", "sz300759": "03759", "sz300866": "00668", "sz300919": "02579",
    "sz301200": "03200", "sz301308": "09976", "sz301377": "01377"
}

_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0", "Referer": "https://gu.qq.com/"}
_HK = {}          # hk code -> (sorted dates, closes)
_SNAP = None
_SNAP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "local_state", "hk_qfq_recent.json")
_DEADLINE = None  # factor() 入口设置的联网截止时刻（time.time() 口径）


def _fetch_one(code):
    url = ("https://web.ifzq.gtimg.cn/appstock/app/hkfqkline/get?param=hk%s,day,,,%d,qfq"
           % (code, HK_BARS))
    for k in range(3):
        if _DEADLINE is not None and time.time() >= _DEADLINE:
            return code, None
        try:
            req = urllib.request.Request(url, headers=_UA)
            with urllib.request.urlopen(req, timeout=8) as f:
                j = json.load(f)
            d = j.get("data")
            if not isinstance(d, dict) or not d:
                return code, None
            kl = (d.get("hk" + code) or {}).get("qfqday") or (d.get("hk" + code) or {}).get("day") or []
            ds, cs = [], []
            for x in kl:
                try:
                    c = float(x[2])
                except (TypeError, ValueError, IndexError):
                    continue
                if c > 0 and math.isfinite(c):
                    ds.append(str(x[0])[:10])
                    cs.append(c)
            if len(ds) < W + 5:
                return code, None
            return code, (ds, cs)
        except Exception:
            if k == 2:
                return code, None
            time.sleep(0.5)
    return code, None


def _snapshot():
    """local_state/hk_qfq_recent.json：作者维护的 H 腿前复权快照，**仅在联网失败时**作回退。
    快照同样受 STALE_DAYS 陈旧度硬约束：过期后该股当期直接不打分，不会拿陈旧 H 价硬算。"""
    global _SNAP
    if _SNAP is None:
        _SNAP = {}
        try:
            with open(_SNAP_PATH, encoding="utf-8") as f:
                raw = json.load(f)
            for code, v in (raw or {}).items():
                ds = [str(x)[:10] for x in (v.get("dates") or [])]
                cs = [float(x) for x in (v.get("closes") or [])]
                if len(ds) == len(cs) and len(ds) >= W + 5:
                    _SNAP[str(code)] = (ds, cs)
        except Exception:
            _SNAP = {}
    return _SNAP


def _hk_all(codes):
    todo = [c for c in codes if c not in _HK]
    if todo:
        with ThreadPoolExecutor(6) as ex:
            for code, v in ex.map(_fetch_one, todo):
                if v is not None:
                    _HK[code] = v
        miss = [c for c in todo if c not in _HK]
        if miss:
            snap = _snapshot()
            for c in miss:
                if c in snap:
                    _HK[c] = snap[c]
    return _HK


def _hff(series, d):
    """日期 <= d 的最后一根 H 收盘；返回 (close, 该根 H 的日期) 或 (None, None)。"""
    ds, cs = series
    i = bisect.bisect_right(ds, d) - 1
    if i < 0:
        return None, None
    return cs[i], ds[i]


def _days_between(d0, d1):
    """d1 - d0 的自然日数（ISO 日期，失败返回 None）。"""
    try:
        import datetime
        return (datetime.date.fromisoformat(d1) - datetime.date.fromisoformat(d0)).days
    except Exception:
        return None


def factor(ctx):
    global _DEADLINE
    _DEADLINE = time.time() + FETCH_BUDGET_S
    asof = (ctx.get("asof") or "")[:10]
    bars = ctx.get("bars") or {}
    univ = ctx.get("universe") or sorted(bars)
    cal = sorted({(b.get("ts") or "")[:10] for b in (bars.get(INDEX_SYM) or [])
                  if (b.get("ts") or "")[:10] and (b.get("ts") or "")[:10] <= asof})
    if len(cal) < W + K + 2:
        # 指数不在 ctx 时退回全宇宙日期并集（同一交易日历，只是更慢）
        cal = sorted({(b.get("ts") or "")[:10] for bl in bars.values() for b in (bl or [])
                      if (b.get("ts") or "")[:10] and (b.get("ts") or "")[:10] <= asof})
    if len(cal) < W + K + 2:
        return {}
    need = [s for s in univ if s in AH_MAP]
    if not need:
        return {}
    hk = _hk_all(sorted({AH_MAP[s] for s in need}))

    out = {}
    for s in need:
        ser = hk.get(AH_MAP[s])
        if ser is None:
            continue
        cl = {}
        for b in bars.get(s) or []:
            t = (b.get("ts") or "")[:10]
            if not t or t > asof:
                continue
            try:
                c = float(b["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if c > 0 and math.isfinite(c):
                cl[t] = c
        raws = []
        for back in range(K):
            idx = len(cal) - 1 - back
            if idx - W - 1 < 0:
                break
            d1, d0 = cal[idx], cal[idx - W]
            a1, a0 = cl.get(d1), cl.get(d0)
            if not a1 or not a0:
                continue
            h1, hd1 = _hff(ser, cal[idx - 1])
            h0, hd0 = _hff(ser, cal[idx - 1 - W])
            if not h1 or not h0:
                continue
            ok = True
            for hd, dd in ((hd1, cal[idx - 1]), (hd0, cal[idx - 1 - W])):
                gap = _days_between(hd, dd)
                if gap is None or gap > STALE_DAYS:
                    ok = False
                    break
            if not ok:
                continue
            raws.append(-math.log(a1 / a0) + math.log(h1 / h0))
        if len(raws) >= MIN_RAW:
            out[s] = sum(raws) / len(raws)
    return out
