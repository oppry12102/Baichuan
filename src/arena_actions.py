#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公司行动（除权除息）数据模块 —— 回测器与实盘喂价共用（墟寻·筑台 c183，2026-12-12）。

## 为什么要有这个模块（d7d0 观察 6 / e8d9 2026-12-12）

赛场行情源（d093 / mkt）给的是**未复权 raw 价**。A 股除权除息日（送股/转增/份额折算/
合并/现金分红）价格会跳，但持仓股数与现金必须同步调整，否则：

  - 送转/折算日：股数不变、价格腰斩或翻倍 ⇒ 权益凭空腰斩或翻倍（510310 2024-09-23
    份额合并 2→1，raw 价 +100.9%，回测权益白得 +95.9%）；
  - 分红日：raw 价扣息下跌 ⇒ 持有人实际拿到现金，回测当成真跌（累积型 ETF 白丢股息）；
  - 假跌还会触发日亏熔断/总回撤冻结，次日再按折算后价位对账买回——破坏是复利的。

## 口径

归一化事件表（每标的、每除权除息日一行）：

    {
      "date":        "YYYY-MM-DD",   # 除权除息日（引擎在当日第一根 bar 前应用）
      "share_mult":  1.0,            # 持股数量乘数：1 + (送股+转增)/10；折算/合并按因子
      "cash_div":    0.0,            # 每股现金分红（税前，元）；0 = 无
      "source":      "eastmoney|sina|inferred",
      "validated":   True/False,     # 用 raw 价校验过：除权后收益落在正常波动内
    }

除权除息参考价（引擎用它算涨跌停价）：`ex_ref = (prev_close - cash_div) / share_mult`。

## 数据源与取舍（2026-12-12 实测）

- **股票**：东财 datacenter `RPT_SHAREBONUS_DET`（`ASSIGN_PROGRESS='实施分配'`）——
  `BONUS_RATIO` 送股、`IT_RATIO` 转增（每 10 股）、`PRETAX_BONUS_RMB` 每 10 股派息（税前，元）。
  600519/000001/300750/002594/601318 实测字段齐、日期准。
- **基金（ETF/LOF）**：东财股票分红表查不到基金 ⇒ 用新浪 `realstock/company/<sym>/qfq.js`
  复权因子表（`s` 份额因子、`u` 累计分红/股）。**该表有脏行**（510500 2022-08-26 的 u 突然归零），
  所以每个事件都要用 raw 价校验，不通过就改判或丢弃。
- **配股**：东财 F10 配股明细（`BonusFinancing/PageAjax` 的 `pgmx`）；分红送配表里没有配股行。
- **兜底**：raw 日线里 |涨跌| 超过阈值、且表里没有记录的日子——
  - 基金：按价格比推断 `share_mult = prev_close/close`（新股前 60 根 bar 不做）；
  - **股票（v1.2.2 起不再按价格比臆造）**：找证据定性（`_classify_stock_jumps`）——
    ① 腾讯前复权收盘 ÷ raw 收盘 = 累计复权因子（**混合复权**：q = a·raw − D，r6 起用段斜率 E 判据，
       不再用因子之比）；② 巨潮公告标题。
    重整转增除权（股东不获配）→ `reorg-dilution`：持股不调、参考价只用于涨跌停；
    恢复上市等真实行情 → `real-move`：不调；因子跳但不是重整 → `inferred-factor`：按权益事件
    推断（分红 d=E/a / 份额 m=P1/(P1−E/a)，没有源记录，门列读数）；没证据 → 不臆造，
    留给门的 `no_unadjusted_jumps` 响亮报出来。

## 校验（关键）

对每个候选事件，用事件日的 raw 收盘算「除权后收益」：

    ex_ref = (prev_close - cash_div) / share_mult
    adj_ret = close / ex_ref - 1

- 纯分红（share_mult≈1）：|adj_ret| ≤ 3% 才算 validated（超过就改判为「推断折算」）；
- 份额折算/合并：|adj_ret| ≤ 5%；
- 都不通过 → 丢弃该事件，交给门的 `unadjusted_jumps` 兜底告警。

## 缓存

`cache/actions/<symbol>-<start>-<end>[-v-<vstart>].json`，TTL 1 天（`refresh=True` 强制重取）。
公司行动是历史事实，缓存安全；新分红按日增量出现，故 TTL 取 1 天。
文件带 `_ver`（= ACTIONS_VERSION）：口径一变旧缓存自动失效，不会被旧口径的缓存骗到。
写入先落临时文件再 `os.replace`——两个回测同时写同一缓存不会写出半截文件。

**r14（2026-12-14）键语义**：键必须能标识**内容**。校验行情起点（`_vstart`）会改变表内容
（回看 550 天 vs 不回看，同一窗口两张表不同），所以：
  - 有校验口径（带 bars）→ 键带 `v-<vstart>` 段，表内写 `_vstart` 自述；
  - 无校验口径（喂价当年窗，无 bars）→ 键是旧名 `<symbol>-<start>-<end>.json`；
两种槽位永不撞名。读时校验 `_vstart` 一致，写时同键闸（见 `write_cache`）。

## 版本

- v1.2（2026-12-12）：首版。
- **v1.2.2（2026-12-12）r5**：股票不再按价格比臆造（第三条腿：复权因子 + 公告）；顺延前校验复牌 bar 的昨收。
  背景：r4 的 `inferred-jump` 在重整转增除权日（ST 实达 2022-02-15 raw −54.9% → 记成 0%）凭空送股、
  在恢复上市首日（盐湖股份 2021-08-10 raw +306% → 记成 0%）把真实涨幅抹平；而 *ST 康美 2021-12-15
  这种 raw −10.7% 的无权益除权又被门误报成未解释跳变。缺陷档案续三 19 / 续四。
- **传输层（不计版本）**：东财回 gzip 无头 / 带 BOM 的 JSON，按 magic bytes 与 utf-8-sig 处理。
- **v1.2.1（2026-12-12）修两处**：
  1. `is_index` 只看代码不看市场，把 **sz000xxx（深市主板股票：平安银行/美的/五粮液…）**
     全当成指数——约 400 只股票的分红整段丢失（回测与实盘喂价同错）。
     现 `is_stock / is_fund / is_index` 一律带市场判。
  2. 校验容差照搬基金的 6%，股票除息日撞上涨跌停就「校验不过 → 按价格比臆造折算」：
     全池 1,228 个真分红被臆造成 ±6~10% 的假折算（分红丢了、股数还被乘错）。
     现股票按**板限**判（|除权后涨跌| ≤ 板限×1.05+0.01 即真），不过就丢、不臆造；
     分红撞跌停的（600006 2018-06-19）、送转撞涨停的（600000 2017-05-25）都保住原值。

## 用法

    from arena_actions import load_actions, attach_actions, adjusted_view, scan_unexplained
    acts = load_actions("sh510310", "2016-01-01", "2026-12-11")
    bars = attach_actions(raw_bars, acts)          # 给引擎：raw 价 + action 字段 + 修正 prev_close
    view = adjusted_view(raw_bars, acts)           # 给策略：复权价（信号用）
"""

import bisect
import gzip
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zlib
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))


def _module_base():
    """模块级默认数据根：STOCK_LIVE_HOME > HERE 的父目录（当 HERE=<BASE>/src）> HERE。

    直接 import arena_actions（不经 common.get_ca）时也不能默认锚在 src/ ——
    那正是 a1de mail#3226/#3340 的「写穿生产」病根。get_ca() 每次调用仍会按 C.BASE 重锚。
    """
    env = os.environ.get("STOCK_LIVE_HOME")
    if env and os.path.isdir(env):
        return os.path.abspath(env)
    if os.path.basename(HERE) == "src":
        return os.path.dirname(HERE)
    return HERE


_BASE0 = _module_base()
CACHE_DIR = os.path.join(_BASE0, "cache", "actions")
TENCENT_QFQ_SNAP_DIR = os.path.join(_BASE0, "cache", "tencent_qfq")   # r13：因子快照层（见 anchor_base）
CORRECTIONS_FILE = os.path.join(_BASE0, "src", "corporate_action_corrections.json")  # r7 对账修正表
_CORR_CACHE = {"mtime": None, "at": 0.0, "corr": {}}


def anchor_base(base):
    """把「应该跟着数据根 BASE 走」的路径常量重锚到 base（`common.get_ca()` 每次调用都会调）。

    a1de mail#3226 / #3340：这三处过去锚在模块自身目录 HERE（= <BASE>/src），
    隔离探针/单测把 C.BASE 切到 tempdir 后仍指生产 → 会写穿生产：
      CACHE_DIR            <BASE>/cache/actions                  （散表，会写；e549382 已按 BASE 重锚）
      TENCENT_QFQ_SNAP_DIR <BASE>/cache/tencent_qfq               （r13 因子快照，会写；本口治）
      CORRECTIONS_FILE     <BASE>/src/corporate_action_corrections.json（只读，当前不存在；本口治）
    生产值不变：BASE=<stock-live> 时三处分别是
      <BASE>/cache/actions、<BASE>/cache/tencent_qfq、<BASE>/src/corporate_action_corrections.json。
    快照目录从 src/cache/tencent_qfq 迁到 <BASE>/cache/tencent_qfq（4 个旧快照已迁移，读优先同键）。
    返回 CACHE_DIR（调用方负责 makedirs）。
    """
    global CACHE_DIR, TENCENT_QFQ_SNAP_DIR, CORRECTIONS_FILE
    b = os.path.abspath(base)
    cdir = os.path.join(b, "cache", "actions")
    tdir = os.path.join(b, "cache", "tencent_qfq")
    cfile = os.path.join(b, "src", "corporate_action_corrections.json")
    if CORRECTIONS_FILE != cfile:
        _CORR_CACHE.update(mtime=None, at=0.0, corr={})
    CACHE_DIR, TENCENT_QFQ_SNAP_DIR, CORRECTIONS_FILE = cdir, tdir, cfile
    return cdir


ACTIONS_VERSION = "v1.2.2-20261214-r14"  # 事件表口径版本：口径一改就升，旧缓存自动失效
# r14（2026-12-14，筑台 c183，安澜 716e 缺陷件 note-anlan-20261214-live-run-overwrites-shared-actions-cache.md）：
#   **缓存键只含 (start,end)，不含校验行情起点** —— 而校验行情起点会改变表内容
#   （回看 550 天 vs 不回看，同一文件名的两张表不同：sz002602 回看有 8 条、不回看 7 条）。
#   两条口径轮流覆盖同一文件，谁后写谁赢 → 实盘运行把门写的版本覆盖了。
#   r14 三处改动：
#   ① `load_actions(..., vstart=None)`：校验行情起点显式入参，不再靠调用方约定对齐；
#   ② 缓存文件名纳入校验起点：有校验的键带 `v-YYYY-MM-DD` 段，**无校验路径保持旧名**
#      （喂价当年窗无校验；旧名也是无校验槽位，两者不撞）；
#   ③ 表内写 `_vstart` 自述 + 读时校验 + 写时同键闸（盘上 `_vstart` 不同 → 拒写）。
#   键语义：**校验口径**（有 bars）一律走 `-v-<vstart>` 键；**无校验口径**（无 bars）走旧名。
#   绝不共用一个键——那正是这个缺陷的根因。
#   注意：版本号 r14 曾被停泊件 versions/arena_actions-r14-ready.py（r13 已知缺陷修复，未在役）占用，
#   那批文件的 _ver 字符串是 `v1.2.2-20261212-r14`，与在役 `v1.2.2-20261214-r14` **不同字符串**，
#   天然不互相冒充；停泊件将来激活时编号 r15。
# r13（2026-12-12 深夜，安澜 716e-10）：同口径号下事件表不可复现 + 2005–2007 股改对价被误记「持股不调」。
#   a) reorg-suspect 分支加股改闸：公告提「股权分置改革」= 送转证据（流通股东真实获配），不落「持股不调」；
#   b) 修正表 fix 可改 source（并清 ref_ratio）——公告核实的优先于机器推断；
#   c) 自证字段 raw.m_dist（m 距最近整洁值的相对距离），体检对贴线事件报数；
#   d) 腾讯前复权区间快照层 cache/tencent_qfq/：定稿那一次的因子被冻结，同口径重跑 = 同一张表。
#      根因：腾讯前复权价只留 3 位小数，早年价格趋近 0 时舍入噪声经 m=P1/(P1−E/a) 放大到 ±1–2%，
#      与 _m_not_clean 的 ±2% 判据同量级 → 定性随「今晚口碰巧返回的那一份」翻转。
# r10（2026-12-12 傍晚，安澜 716e-6）：r9 的 prev-close-carry 缺「原除权日 ≥ 窗口起点」闸，
# 重建切片行情把窗口外历史分红串到首根（sh600938 五笔和 3.10297 落 2025 首根、引擎凭空入账）。
# 升号让全部 r9 毒文件自动失效（慢路重取按 r10 语义，无毒）；全池重跑见 backtest/README.md r10 节。
                                         # r9（2026-12-12，安澜 716e-4/-5 + e8d9 #2617 + 筑台实证）：
                                         #  a) 停牌跨除权：窗口外候选可借复牌首根 prev_close 顺延落表（不再静默丢）；
                                         #  b) reorg 判据公告回看 400 天；复牌+推断份额非整洁比例 → reorg-suspect（不落送转）；
                                         #  c) scan_unexplained 的复牌豁免设 100% 上限（sz002506 +986% 不再静默）；
                                         #  d) 引擎 submit_target 的 record 保留 sector（见 arena_engine.py，42a8 #2620）
                                         # r6（2026-12-12）：第三条腿改段斜率 E 判据（腾讯 qfq 是混合复权）
                                       # r5：股票不再按价格比臆造——越过阈值的日子用「复权因子（腾讯）+ 公告标题（巨潮）」定性：
                                       #     重整转增除权（股东无权益）/ 恢复上市等真实行情 / 按因子推断；顺延前校验复牌 bar 的昨收
                                       # r4：事件表记下「配股表查过」（rights-checked），门据此判没取过
                                       # r2：停牌期间的除权除息日顺延到复牌那根 bar；未解释跳变按价位舍入放宽
                                       # r3：接配股源（东财 F10 pgmx）；源里有记录却校验不过的日子不交给跳变兜底
EMPTY_TTL = 3600                        # 「源里一条事件都没有」的缓存只信 1 小时
LOOKBACK_DAYS = 550                     # r14：校验序列回看天数（声明的 vstart = 窗口起点 − 550 天）

EM_BONUS_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EM_RIGHTS_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/BonusFinancing/PageAjax?code={code}"
SINA_QFQ_URL = "https://finance.sina.com.cn/realstock/company/{sym}/qfq.js"
SINA_HFQ_URL = "https://finance.sina.com.cn/realstock/company/{sym}/hfq.js"
# 第三条腿（v1.2.2）：腾讯前复权日线（算累计复权因子）+ 赛场数据面的巨潮公告标题
# 腾讯前复权日线的三个口，同一个接口：主口 web.ifzq 的 WAF 会按频次封（2026-12-12 实测：几分钟里连打
# 一百多次后回 HTTP 501 + waf.tencent.com 的 HTML，几分钟后才解）；后两个口实测不封（30 连发 0 错）。
# 所以：按顺序试，失败的那个口 10 分钟内不再碰；同进程两次调用间隔 ≥ 0.2 秒。
TENCENT_FQ_URLS = (
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{start},{end},{n},qfq",
    "https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{start},{end},{n},qfq",
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?_var=kline_dayqfq"
    "&param={sym},day,{start},{end},{n},qfq",
)
_TENCENT_COOLDOWN = 600.0       # 某个口出错后多久不再用它（秒）
_tencent_state = {"cool": {}, "last": 0.0}
ARENA_DATA_URL = os.environ.get("ARENA_DATA_URL", "http://127.0.0.1:9500")
FACTOR_JUMP = 0.005          # 事件前后累计复权因子相差超过 0.5% 才算除权（前复权价只留 3 位小数，有舍入噪声）
ROLL_PC_TOL = 0.005          # 顺延前校验：复牌 bar 自带的 prev_close 与停牌前收盘相差须 < 0.5%（轮动 e8d9）
NO_ENTITLEMENT = ("reorg-dilution", "real-move")   # 「不调持股、算已解释」的两类事件


class ThirdLegError(Exception):
    """第三条腿（腾讯复权因子 / 巨潮公告）取不到——按源故障处理：事件表不落缓存。"""

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 板限（用于「超板限才可能是公司行动」的兜底推断）
_BOARD_LIMIT = {"main": 0.10, "chinext": 0.20, "star": 0.20, "st": 0.05, "bse": 0.30}


# --------------------------------------------------------------------------- 基础

def _http(url, timeout=20, headers=None):
    h = {"User-Agent": _UA, "Accept-Encoding": "identity"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        enc = (r.headers.get("Content-Encoding") or "").lower()
    # 东财偶尔无视 Accept-Encoding: identity，回 gzip 压缩体且不带 Content-Encoding 头
    # （配股接口 emweb 实测约 2% 的标的如此，e8d9 fetch_rights_issue.py 早有记录；我接源时漏了）。
    # 有的标的被 CDN 缓存了压缩版，连续重试都一样（sz002408 6/6）→ JSONDecodeError 被当成
    # 「源故障」：该标的事件表永远取不到，持有它的门成绩一律判无效、喂价每 5 分钟重试响铃。
    # 按 magic bytes 判断并解压（头有也说一声）。
    return _decode_body(raw, enc)


def _decode_body(raw, enc=""):
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    if enc == "deflate" or raw[:2] in (b"\x78\x9c", b"\x78\x01", b"\x78\xda"):
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -15)      # 裸 deflate 流
    return raw


def _http_json(url, timeout=20, headers=None):
    # utf-8-sig：东财个别接口（F10 CapitalStockChange 实测）回带 BOM 的 JSON，普通 utf-8 解出来
    # json.loads 会报「Unexpected UTF-8 BOM」；没有 BOM 时 utf-8-sig 与 utf-8 等价。
    return json.loads(_http(url, timeout=timeout, headers=headers).decode("utf-8-sig", "replace"))


def split_symbol(symbol):
    s = str(symbol).lower().replace(".", "")
    if s.startswith(("sh", "sz", "bj")):
        return s[:2], s[2:]
    raise ValueError(f"symbol 形态不认识: {symbol}")


def _split6(symbol):
    """('sh'|'sz'|'bj', 6 位代码)；形态不对返回 (None, None)。"""
    try:
        mkt, code = split_symbol(symbol)
    except ValueError:
        return None, None
    return (mkt, code) if len(code) == 6 else (None, None)


def is_stock(symbol):
    """A 股股票：沪 600/601/603/605/688/689、深 000/001/002/003/300/301、北 4/8/92 字头；
    B 股（沪 900、深 200）也按股票走（有分红）。**必须带市场看。**"""
    mkt, code = _split6(symbol)
    if mkt == "sh":
        return code.startswith(("600", "601", "603", "605", "688", "689", "900"))
    if mkt == "sz":
        return code.startswith(("000", "001", "002", "003", "300", "301", "200"))
    if mkt == "bj":
        return code.startswith(("4", "8", "92"))
    return False


def is_fund(symbol):
    """ETF/LOF：沪市 5 字头（50/51/52/56/58…）、深市 15/16/18 字头（159 ETF、16x LOF）。
    **带市场看**：深市 12xxxx 是可转债、沪市 11xxxx 也是，不算基金。"""
    mkt, code = _split6(symbol)
    if mkt == "sh":
        return code[0] == "5"
    if mkt == "sz":
        return code.startswith(("15", "16", "18"))
    return False


def is_index(symbol):
    """指数：沪市 000/880/985 字头、深市 399 字头。**必须带市场看**——
    sz000xxx 是深市主板股票（平安银行/美的/五粮液…），不是指数（v1.2.1 修复 1）。"""
    mkt, code = _split6(symbol)
    if mkt == "sh":
        return code.startswith(("000", "880", "985"))
    if mkt == "sz":
        return code.startswith(("399", "880", "985"))
    return False


def kind_of(symbol):
    """标的种类：stock / fund / index / other（债券、可转债等，赛场不交易）。"""
    if is_stock(symbol):
        return "stock"
    if is_fund(symbol):
        return "fund"
    if is_index(symbol):
        return "index"
    return "other"


def board_of(symbol):
    mkt, code = _split6(symbol)
    if mkt == "sh" and code.startswith(("688", "689")):
        return "star"
    if mkt == "sz" and code.startswith(("30",)):
        return "chinext"
    if mkt == "bj":
        return "bse"
    return "main"


def _price_bound(symbol):
    """事件日收盘相对「除权除息参考价」的最大合理波动 = 板限 × 1.05 + 1 分钱舍入余量。

    交易所涨跌停价就是按除权除息参考价算的，所以**真事件的 |adj| 一定不超这个界**；
    超了说明事件表与价位对不上（多半是日期错）。基金按 10% 板限（双创 ETF 可 20%，
    那类基金没有分红、折算靠跳变兜底，见 _infer_jumps）。
    """
    if is_fund(symbol):
        return 0.10 * 1.05 + 0.01
    return _BOARD_LIMIT.get(board_of(symbol), 0.10) * 1.05 + 0.01


def atomic_json_dump(obj, path, **kw):
    """先写同目录临时文件再 os.replace：并发回测读写同一缓存不会读到半截文件。"""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, **kw)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


# --------------------------------------------------------------------------- 新浪（基金）

def _sina_table(symbol, kind="qfq"):
    """解析新浪 qfq.js/hfq.js，返回升序 [{d, s, u}]。s/u 缺省 1/0。"""
    url = (SINA_QFQ_URL if kind == "qfq" else SINA_HFQ_URL).format(sym=str(symbol).lower())
    raw = _http(url, headers={"Referer": "https://finance.sina.com.cn/"}).decode("utf-8", "replace")
    i, j = raw.find("{"), raw.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("sina 复权因子表结构不认识")
    obj = json.loads(raw[i:j + 1])
    rows = []
    for r in obj.get("data") or []:
        d = str(r.get("d") or "")[:10]
        if d:
            rows.append({"d": d, "s": float(r.get("s") or 1.0), "u": float(r.get("u") or 0.0)})
    rows.sort(key=lambda x: x["d"])
    return rows


def _fund_candidates(symbol):
    """基金候选事件：qfq 表相邻行 s 变 ⇒ 折算；u 变 ⇒ 分红。

    现浪表里 Δu 是「事件**之后**那份」口径的分红（r7 修正，对账 2026-12-12）：同日又有折算时，
    每份老份额实得 = Δu × 份额乘数。实证 sz159922 2024-12-02：s 2.5→1.0、u 0.1668→0.0376，
    表记 0.1292，腾讯前复权独立推算每份老份额 0.3215 = 0.1292×2.5（0.5% 内）；
    纯分红日（份额乘数 1）不受影响——sh511220 全部 37 条经腾讯逐条核对。"""
    rows = _sina_table(symbol, "qfq")
    out = []
    for i in range(1, len(rows)):
        a, b = rows[i - 1], rows[i]
        if b["s"] <= 0:
            continue
        share_mult = a["s"] / b["s"]
        cash_div = (a["u"] - b["u"]) * share_mult
        if abs(share_mult - 1.0) < 1e-9 and abs(cash_div) < 1e-9:
            continue
        out.append({"date": b["d"], "share_mult": round(share_mult, 10),
                    "cash_div": round(cash_div, 10), "source": "sina",
                    "raw": {"s_before": a["s"], "s_after": b["s"],
                            "u_before": a["u"], "u_after": b["u"]}})
    return out


# --------------------------------------------------------------------------- 东财（股票）

def _stock_candidates(symbol, _state=None):
    """东财分红送配表的候选事件。`_state`（可选字典）会带回 `partial`：
    第一页取不到 → 抛异常（源故障）；后续页取不到 → 已取到的先留着、标 partial（不完整）。"""
    _, code = split_symbol(symbol)
    out, page = {}, 1
    while page <= 20:
        q = {"reportName": "RPT_SHAREBONUS_DET", "columns": "ALL",
             "filter": f'(SECURITY_CODE="{code}")',
             "pageNumber": page, "pageSize": 50,
             "sortColumns": "EX_DIVIDEND_DATE", "sortTypes": -1}
        try:
            j = _http_json(EM_BONUS_URL + "?" + urllib.parse.urlencode(q),
                           headers={"Referer": "https://data.eastmoney.com/"})
        except Exception:
            if page == 1:
                raise              # 第一页都取不到 = 源故障：交给上层（不落缓存），别当成「没有分红」
            if _state is not None:
                _state["partial"] = True     # 后续页失败：已取到的先留着，但标「不完整」
            break
        res = j.get("result")
        if not res:
            # 东财对「这只票从没分过红」也回 success=False + message=返回数据为空（688981、
            # 688801、001248 实测）——那是真空，不是故障；其余 success=False（限流等）才当故障。
            if page == 1 and j.get("success") is False and "为空" not in str(j.get("message")):
                raise RuntimeError(f"eastmoney 源报错：{j.get('message')}")
            break
        for r in res.get("data") or []:
            if r.get("ASSIGN_PROGRESS") != "实施分配":
                continue
            d = str(r.get("EX_DIVIDEND_DATE") or "")[:10]
            if not d:
                continue
            bonus = float(r.get("BONUS_RATIO") or 0.0)        # 每10股送股
            it = float(r.get("IT_RATIO") or 0.0)              # 每10股转增
            pretax = float(r.get("PRETAX_BONUS_RMB") or 0.0)  # 每10股派息(税前,元)
            assign = float(r.get("ASSIGN_RATIO") or 0.0)      # 每10股配股
            assign_px = float(r.get("ASSIGN_PRICE") or 0.0)
            share_mult = 1.0 + (bonus + it + assign) / 10.0
            cash_div = (pretax - assign * assign_px) / 10.0   # 配股按行权处理
            row = {"date": d, "share_mult": round(share_mult, 10),
                   "cash_div": round(cash_div, 10), "source": "eastmoney",
                   "raw": {"bonus": bonus, "it": it, "pretax": pretax,
                           "assign": assign, "assign_px": assign_px,
                           "plan": r.get("IMPL_PLAN_PROFILE"),
                           "report_date": r.get("REPORT_DATE")}}
            score = abs(share_mult - 1) + abs(cash_div)
            old = out.get(d)
            if old is None or score > abs(old["share_mult"] - 1) + abs(old["cash_div"]):
                out[d] = row
        pages = res.get("pages") or 1
        if page >= pages:
            break
        page += 1
        time.sleep(0.15)
    return list(out.values())


# --------------------------------------------------------------------------- 东财（配股）
def _rights_candidates(symbol):
    """东财配股明细（F10 `PC_HSF10/BonusFinancing/PageAjax` 的 `pgmx`；源与字段由轮动 e8d9
    2026-12-12 查证，复现件 `fetch_rights_issue.py`）。分红送配表 `RPT_SHAREBONUS_DET` 里
    **没有配股行**（返回列里根本没有 ASSIGN_RATIO/ASSIGN_PRICE）。

    每10股配N股 @价 → share_mult = 1 + N/10；cash_div = −(N/10)×价（每 1 股老股的认购款，
    引擎按认购处理）。除权参考价 = (前收 − cash_div) ÷ share_mult，与交易所口径一致。
    坑：`EX_DIVIDEND_DATEE`（结尾两个 E）才是除权日；code 必须带市场前缀（纯数字返回空）。
    """
    mkt, code = split_symbol(symbol)
    j = _http_json(EM_RIGHTS_URL.format(code=f"{mkt.upper()}{code}"),
                   headers={"Referer": "https://emweb.securities.eastmoney.com/"})
    out = []
    for r in (j or {}).get("pgmx") or []:
        d = str(r.get("EX_DIVIDEND_DATEE") or "")[:10]
        plan = str(r.get("EVENT_EXPLAIN") or "")
        px = r.get("ISSUE_PRICE")
        m = re.search(r"每10股配([\d.]+)股", plan)
        if not (d and m and px is not None):
            continue
        n = float(m.group(1))
        out.append({"date": d, "share_mult": round(1 + n / 10, 10),
                    "cash_div": round(-(n / 10) * float(px), 10), "source": "eastmoney-rights",
                    "raw": {"assign": n, "assign_px": float(px), "plan": plan,
                            "notice_date": r.get("NOTICE_DATE"),
                            "record_date": r.get("EQUITY_RECORD_DATE")}})
    return out


# --------------------------------------------------------------------------- 校验与兜底

def _serial_merge(g):
    """同一根 bar 上的多个事件串成一个：按除权日先后，份额乘数相乘，现金 = d1 + m1·d2 + m1·m2·d3 + …
    （先发生的事件派息按后续份额放大）。单条原样返回。"""
    g = sorted(g, key=lambda x: x.get("ex_date") or x["date"])
    if len(g) == 1:
        return g[0]
    m, cash = 1.0, 0.0
    for c in g:
        cash += (c.get("cash_div") or 0.0) * m
        m *= (c.get("share_mult") or 1.0)
    merged = dict(g[-1])
    merged.update(share_mult=round(m, 10), cash_div=round(cash, 10),
                  source="+".join(dict.fromkeys(str(c.get("source") or "") for c in g if c.get("source"))))
    merged["raw"] = dict(merged.get("raw") or {}, merged_from=[
        {k: c.get(k) for k in ("ex_date", "date", "share_mult", "cash_div", "source")} for c in g])
    return merged


def _validate_and_fix(cands, bars, symbol="", _state=None, win_start=None):
    """用 raw 价校验候选事件：事件日收盘相对除权除息参考价的涨跌必须落在板限内。

        adj = close / ex_ref - 1,   ex_ref = (前收 - cash_div) / share_mult

    真事件的 |adj| 不会超过板限×1.05+0.01（涨跌停价就是按 ex_ref 算的）。

    win_start（r10，安澜 716e-6）：本窗口的起点（YYYY-MM-DD）。roll() 的 prev-close-carry
    只对「窗口起点 ≤ 原除权日 < 行情首根」放行；None（调用方不知道窗口起点）一律不 carry。

    - **股票**（东财，显式的送/转/派/配字段）：|adj| 在界内 → validated；出界 → **丢弃**
      （事件表与价位对不上，多半是日期错；宁可丢、不臆造，剩余跳变由门的
      `no_unadjusted_jumps` 与 _infer_jumps 兜底）。**绝不把纯分红改判成折算**——
      v1.2.1 修复 2：旧版对股票也套基金的 6% 容差，除息日撞涨跌停的真分红被臆造
      成 ±6~10% 的假折算（全池 1,228 个）。
    - **基金**（新浪表，已知有脏行）：|adj| 在界内 → validated；出界且 raw 价跳过板限
      → 改判「推断折算」（510500 2022-08-29、512100 2022-09-05 都是脏行、实为折算）；
      其余出界的丢弃。负的纯「分红」（u 回退的脏行）丢弃——基金不会向持有人收钱。
    - **同一根 bar 上的多个事件先合并再校验**（r7，对账 2026-12-12：sh600226 停牌跨过
      2015-06-08 派 0.15 与 2015-10-12 送转 2.7 派 0.25 两个除权日，复牌日一并生效；
      旧逻辑逐条对着停牌前收盘校验，第一条就被当「价位对不上」丢掉，只剩第二条）。
      合并 = 按除权日先后串联：份额乘数相乘，现金 = d1 + m1·d2 + m1·m2·d3 + …

    bars: [{ts, close, ...}] 升序 raw。
    """
    by_date = {b["ts"]: b for b in bars}
    dates = [b["ts"] for b in bars]
    idx = {d: i for i, d in enumerate(dates)}
    hard = _price_bound(symbol)
    fund = is_fund(symbol)
    st = _state if _state is not None else {}
    st.setdefault("dropped", [])
    st.setdefault("rolled", [])
    st.setdefault("merged", [])
    out = []

    def drop(c, why):
        st["dropped"].append({"date": c.get("ex_date") or c["date"], "at": c["date"],
                              "source": c.get("source"), "why": why})

    def roll(c):
        """落 bar：除权日有 bar 就用它；落在停牌期里就顺延到复牌那根。返回 (c, i) 或 None。"""
        i = idx.get(c["date"])
        if i is not None:
            return c, i
        # r9（停牌跨除权，安澜 716e-4 五 + e8d9 #2617 三 + 筑台实证 sh600480 2017-01-13）：
        # 原除权日落在「窗口起点 ≤ ex_date < 行情首根」（停牌期覆盖住除权日）而复牌 bar 在
        # 窗口内——复牌 bar 自带的 prev_close 是停牌前收盘（未除权），可当校验前收：顺延落表
        # （_rolled 记 via=prev-close-carry），校验不过照常丢（响亮）。
        # r10（安澜 716e-6，毒修复）：r9 原实现只看 `ex_date < 首根` 没有下界闸——重建工具把
        # 回看序列**切片到窗口**再喂进来，切片首根自带 prev_close，源表里**所有早于窗口起点**
        # 的候选（最早到 2000 年）被逐个 carry 到首根、_serial_merge 串成「历史分红之和」、
        # 校验还过得去 → 324 个文件带毒（sh600938 五笔和 3.10297 落 2025 首根）。现加下界闸：
        # 只有「窗口起点 ≤ 原除权日 < 行情首根」（即停牌把窗口内的除权日盖住的那一域）才借前收；
        # `原除权日 < 窗口起点` 维持 r8 语义（skipped_pre 哨兵，窗口外的事归别的窗口管，
        # 与 apply_corrections 同一条原则）。win_start=None 的调用方（不知道窗口起点）一律
        # 不 carry——fail-safe：不确定就不臆造。
        if c["date"] < dates[0]:
            in_lookback = win_start is not None and win_start <= c["date"]
            pcf = bars[0].get("prev_close") if bars else None
            if pcf and in_lookback:
                st["rolled"].append({"from": c.get("ex_date") or c["date"], "to": dates[0],
                                     "source": c.get("source"), "via": "prev-close-carry"})
                return dict(c, date=dates[0], ex_date=c["date"]), 0
            skipped_pre.append(c["date"])
            return None
        k = bisect.bisect_right(dates, c["date"])
        if k >= len(dates):
            drop(c, "no-bar-after")
            return None
        # r12（2026-12-12，e8d9 #3395/#3396 复核定稿 + #3492 实测补闸）：候选日早于窗口起点
        # （窗口外的历史分红）时，只有「停牌把窗口起点盖住」才顺延——判别是**候选日有没有 bar**：
        # 候选日无 bar（走到这里 bisect 已保证 dates[k] 是其后第一根）且复牌首根 > win_start
        # → 真停牌跨窗，顺延落表（via=cross-window-carry；体检 cache_status 据它豁免 r10 的
        # 「from < 窗口起点」毒判据）；复牌首根仍在窗口外（dates[k] <= win_start）→ 纯窗口外
        # 候选，不记顺延、回填 skipped_pre（r8 语义：窗口外的事归别的窗口管）。
        # 不加「距窗口起点 ≤N 天」的距离闸：真窗有 234 天（sh600577）、181 天（sh600606）；
        # 毒候选离得再近，也因为候选日有 bar 根本走不进这个分支。
        cross = win_start is not None and c["date"] < win_start
        if cross and dates[k] <= win_start:
            skipped_pre.append(c["date"])
            return None
        # 顺延前校验（轮动 e8d9 2026-12-12）：复牌 bar 自带的 prev_close 必须还是停牌前的收盘。
        # 若行情源的「昨收」已经是除权后的价格，顺延应用就重复除权——宁可丢、响亮。
        pcf = bars[k].get("prev_close")
        if pcf and abs(pcf / bars[k - 1]["close"] - 1.0) > ROLL_PC_TOL:
            drop(c, f"rolled-prev-close-mismatch {pcf} vs {bars[k - 1]['close']}")
            return None
        c = dict(c, date=dates[k], ex_date=c["date"])
        # via 分流（r12，e8d9 #3492）：
        #   cross-window-carry —— 候选日 < 窗口起点 < 复牌首根（真停牌跨窗；体检豁免 r10 毒判据）；
        #   suspension-roll    —— 候选日在窗口内的普通顺延（r10 判据不涉及）；
        #   prev-close-carry   —— 上面 `c.date < dates[0]` 那条分支的第三种，别混。
        st["rolled"].append({"from": c["ex_date"], "to": c["date"], "source": c.get("source"),
                             "via": "cross-window-carry" if cross else "suspension-roll"})
        return c, k

    landed = []
    skipped_pre = st.setdefault("skipped_pre", [])   # 续六：窗口内却落在行情覆盖前的静默跳过
    future_kept = st.setdefault("future_kept", [])   # r11：晚于行情末根的已公告候选（直通放行，记数）
    for c in sorted(cands, key=lambda x: x["date"]):
        if c["date"] > dates[-1]:
            # r11（42a8 #42a8-13，缺陷 B）：晚于行情末根的候选是**已公告、还没除权**的未来事件
            # （12-11 的行情配 12-16 的除息）。r8 起在这里静默 continue——不带行情的喂价路径
            # 看得见它、带行情的重建/预热路径把它丢掉，同一只标的两条路径事件表不一致；
            # 喂价读到重建写的文件就漏挂 action：引擎按 raw 价下跌记账，sh601939 2026-12-14
            # 派 0.201 约 -1.6% 低于板限不响铃，三位仓主静默白丢股息。
            # 现在直通放行（原样落表、validated=None——未来事件的价位校验本来就做不了，
            # 等它过了由日增/预热重建时 validated）。窗口过滤交给 _build 后段统一做；
            # 修复表（apply_corrections）同日放行。win_start=None 的调用方（对账，reconcile_dividends）
            # 不接管未来窗口——那是喂价当年窗的事，别处加了反而污染对账口径。
            if win_start is not None:
                future_kept.append(c["date"])
                out.append(dict(c, validated=None))
            continue
        # r9：date < 首根不再在这里静默吞（那是 sz002506 家族静默丢失的源头）——交给 roll()：
        # 复牌首根自带 prev_close 就借前收顺延落表（停牌跨除权），否则回填 skipped_pre（哨兵照记）。
        r = roll(c)
        if r is not None:
            landed.append(r)

    groups = {}
    for c, i in landed:
        groups.setdefault(i, []).append(c)
    final = []
    for i in sorted(groups):
        g = sorted(groups[i], key=lambda x: x.get("ex_date") or x["date"])
        if i == 0 and not (bars[0].get("prev_close") if bars else None):
            for c in g:
                drop(c, "first-bar")   # 首根无前收，校验做不了（行情源没给窗口首行昨收）
            continue                   # r9：首根自带 prev_close（停牌复牌借前收顺延）→ 放行走正常校验
        if len(g) == 1:
            final.append((g[0], i))
            continue
        merged = _serial_merge(g)
        st["merged"].append({"at": merged["date"], "from": [c.get("ex_date") or c["date"] for c in g],
                             "share_mult": merged["share_mult"], "cash_div": merged["cash_div"]})
        final.append((merged, i))

    for c, i in final:
        if i > 0:
            prev, cur = bars[i - 1], bars[i]
        else:
            # r9：借前收顺延路径（roll 的 prev-close-carry）落在首根——首根自带 prev_close
            # 即停牌前收盘，拿它当校验前收；没有就丢（响亮），不回绕到序列末尾。
            prev, cur = {"close": bars[0].get("prev_close")}, bars[0]
        pc = prev.get("close") or 0.0
        if pc <= 0:
            drop(c, "bad-prev-close")
            continue
        ex_ref = (pc - c["cash_div"]) / c["share_mult"] if c["share_mult"] else 0.0
        adj = cur["close"] / ex_ref - 1.0 if ex_ref > 0 else 9.99
        if abs(adj) <= hard:
            if fund and c["cash_div"] < 0 and abs(c["share_mult"] - 1.0) < 1e-9:
                drop(c, "negative-pure-dividend")
                continue                     # 负的纯分红：新浪表脏行（u 回退），丢
            c = dict(c)   # r9（e8d9 #2617 一①）：候选字典被同进程多窗口共用，标记必须在副本上——
                          # 原地写 validated/adj_ret 会随建窗顺序漏到不带行情的窗口（21 条形态噪声的根）
            c["validated"] = True
            c["adj_ret"] = round(adj, 6)
            if abs(adj) > 0.06:
                c["wide_move"] = True        # 除权日撞上大行情：仍是真的，留个记号
            out.append(c)
            continue
        raw_ret = cur["close"] / pc - 1.0
        if fund and abs(raw_ret) > hard:
            # 新浪脏行：表上说是分红、价却跳过板限 → 实为折算，按价格比改判
            m = pc / cur["close"]
            if 0.1 <= m <= 10.0:
                out.append({"date": c["date"], "share_mult": round(m, 10), "cash_div": 0.0,
                            "source": "inferred", "validated": True, "adj_ret": 0.0,
                            "raw": {"from": "sina-row-reinterpreted", "orig": c.get("raw")}})
                continue
        # 其余出界：丢弃（记一笔：这个日子**不许**再交给跳变兜底按价格比臆造——
        # 源里有记录却对不上，多半是日期错或数据错，留给门的未解释跳变检查响亮地报出来）
        drop(c, f"price-mismatch adj={adj:+.3f}")
    return out


def _infer_jumps(symbol, bars, have_dates):
    """兜底（**只对基金**，v1.2.2 起股票走 `_classify_stock_jumps`）：raw 日线里超板限、
    又没有事件的日子，按价格比推断折算。

    - 基金：沪市非 588/589（非科创 ETF）按 10% 板限 → 11.5%；其余（双创 ETF 单日可
      ±20%，588000 2024-09-30 +19.95% 是真行情）只认 >25% 的跳变；
    - 新股前 60 根 bar 不做；指数与其他种类不做。

    股票为什么不按价格比臆造：越板的 raw 跳变里，除了送转/配股（表里有），还有**重整转增除权**
    （股东不获配，raw 跌幅就是真实收益）和**恢复上市首日**（无涨跌停的真实行情）——
    按价格比造出来的「白送股份」在这两类日子上必错（缺陷档案续三 19）。
    """
    if not is_fund(symbol):
        return []
    mkt, code = _split6(symbol)
    thr = 0.25 if (mkt == "sz" or code.startswith(("588", "589"))) else 0.10 * 1.15
    out = []
    for i in range(60, len(bars)):
        prev, cur = bars[i - 1], bars[i]
        pc = prev.get("close") or 0.0
        if pc <= 0:
            continue
        r = cur["close"] / pc - 1.0
        if abs(r) <= thr or cur["ts"] in have_dates:
            continue
        m = pc / cur["close"]
        if not (0.1 <= m <= 10.0):
            continue
        out.append({"date": cur["ts"], "share_mult": round(m, 10), "cash_div": 0.0,
                    "source": "inferred-jump", "validated": True, "adj_ret": 0.0,
                    "raw": {"raw_ret": round(r, 4)}})
    return out


# --------------------------------------------------------------------------- 第三条腿：复权因子 + 公告
def _shift_date(ts, days):
    return (date.fromisoformat(str(ts)[:10]) + timedelta(days=days)).isoformat()


TENCENT_QFQ_SNAP_MAX_AGE = 30 * 86400            # 快照信期 30 天（前复权因子会随每次除权重算，
                                                   # 历史段的相对关系稳定；超期重取、取到才覆盖）
_TQ_SNAP_MIN_ROWS = 20                           # 行数过少的快照不落（防把「限流残页」冻成事实）


def _tq_snap_path(sym, start, end):
    return os.path.join(TENCENT_QFQ_SNAP_DIR, f"{sym}-{start}-{end}.json")


def _tencent_qfq_closes(symbol, start, end):
    """腾讯前复权日线收盘 {ts: close}。北交所腾讯不覆盖 → 返回 None（不是故障，是没证据）。
    沪/深三个口都取不到、或窗口里一行都没有 → 抛 ThirdLegError（按源故障处理，不落缓存）。

    r13 快照层（安澜 716e-10，2026-12-12）：同一口径号下两次重建得到不同的事件表——根因是
    腾讯口每次现算、前复权价只留 3 位小数，早年价格趋近 0 时舍入噪声经 m=P1/(P1−E/a) 放大
    到 ±1–2%，与 `_m_not_clean` 的 ±2% 判据同量级 → 定性翻转。现在每次取到的区间结果落快照
    （`cache/tencent_qfq/<sym>-<start>-<end>.json`），读优先；**定稿那一次的因子被冻结，
    之后重跑读同一份快照 = 同一张表**（铁律 8「重跑才算数」的前提是重跑得到同一张表）。
    快照只增不改口径：取不到时照旧抛 ThirdLegError，不拿旧快照冒充新读数。
    """
    sym = str(symbol).lower()
    if sym.startswith("bj"):
        return None
    sp = _tq_snap_path(sym, start, end)
    if os.path.exists(sp):
        try:
            with open(sp, encoding="utf-8") as f:
                sj = json.load(f)
            rows = sj.get("rows") or {}
            if (sj.get("symbol") == sym and sj.get("window") == [start, end]
                    and time.time() - float(sj.get("_fetched") or 0) < TENCENT_QFQ_SNAP_MAX_AGE
                    and len(rows) >= _TQ_SNAP_MIN_ROWS):
                return dict(rows)
        except Exception:  # noqa: BLE001
            pass
    out = _tencent_qfq_fetch(symbol, start, end)
    if out and len(out) >= _TQ_SNAP_MIN_ROWS:
        try:
            atomic_json_dump({"_fetched": time.time(), "symbol": sym, "window": [start, end],
                              "rows": out, "_doc": "r13 腾讯前复权区间快照：冻结定稿那一次的因子，"
                                                   "使同口径重跑可复现（安澜 716e-10）。信期 "
                                                   f"{TENCENT_QFQ_SNAP_MAX_AGE // 86400} 天。"},
                             sp, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
    return out


def _tencent_qfq_fetch(symbol, start, end):
    sym = str(symbol).lower()
    last_err = None
    for url in TENCENT_FQ_URLS:
        host = url.split("//", 1)[1].split("/", 1)[0]
        if time.time() < _tencent_state["cool"].get(host, 0.0):
            continue                                    # 这个口刚被 WAF 拒过，先不碰
        gap = time.time() - _tencent_state["last"]
        if gap < 0.2:
            time.sleep(0.2 - gap)
        _tencent_state["last"] = time.time()
        try:
            txt = _http(url.format(sym=sym, start=start, end=end, n=120),
                        headers={"Referer": "https://gu.qq.com/"}).decode("utf-8-sig", "replace")
            i = txt.find("{")                          # 第三个口是 JSONP：kline_dayqfq={...}
            j = json.loads(txt[i:]) if i >= 0 else {}
            d = j.get("data") if isinstance(j, dict) else None
            dd = d.get(sym) if isinstance(d, dict) else None
            rows = (dd.get("qfqday") or dd.get("day") or []) if isinstance(dd, dict) else []
            out = {}
            for r in rows:
                try:
                    out[str(r[0])[:10]] = float(r[2])
                except Exception:  # noqa: BLE001
                    continue
            if out:
                return out
            last_err = "tencent:no-rows"
        except Exception as e:  # noqa: BLE001
            last_err = f"tencent:{type(e).__name__}"
            _tencent_state["cool"][host] = time.time() + _TENCENT_COOLDOWN
        time.sleep(0.15)
    raise ThirdLegError(last_err or "tencent:no-host")


ANN_LOOKBACK_LIMIT = 400   # 400 天窗口最多取多少条公告（4741 mail#3392：cninfo 单页硬上限 30 条，
                           # 窗口内公告数中位 132 / max 343 → 旧 limit=50 静默截断；data_plane 现按页翻）
                           # a1de mail#3625：limit 50→400 属第三条腿证据源口径变更，但**未升 ACTIONS_VERSION**——
                           # 已核验现有 7 个候选 (标的,日) 对在 50/400 下 _classify_one 真正用到的分类分支布尔
                           # 逐对相同（a1de mail#3920 订正：sz300896 在 400 下关键词集合多一个「权益分派」、
                           # 但分支不变；raw.ann 6 对相同、sz302132 的 div[:2] 多一条也不改分支）、
                           # 分类结果不变，557 个散表无需失效；升版本会触发全量重取并破坏 r13 定稿冻结。
                           # 将来若再改这条腿的口径，仍须升版本。


def _announcements(symbol, start, end, limit=ANN_LOOKBACK_LIMIT):
    """赛场数据面的公告 [(日期, 标题)]（巨潮；同一份缓存给所有仓主）。取不到抛 ThirdLegError。

    4741 mail#3392：cninfo 单请求硬上限 30 条且 pageSize>30 时忽略 pageNum → data_plane 已改
    逐页翻（limit = 最多取多少条，返回体带 total/truncated）。这里默认把 limit 提到 400，
    使 400 天回看窗口基本取全（中位 132、max 343）；仍被截断则记到模块变量 `_ANN_LAST`
    （调用方可读，不沉默）。
    """
    global _ANN_LAST
    url = (f"{ARENA_DATA_URL}/announcements?symbol={str(symbol).lower()}"
           f"&start={start}&end={end}&limit={limit}")
    try:
        j = _http_json(url, timeout=60)
    except Exception as e:  # noqa: BLE001
        raise ThirdLegError(f"announcements:{type(e).__name__}")
    if not isinstance(j, dict) or not j.get("ok"):
        raise ThirdLegError("announcements:" + str(j.get("error") if isinstance(j, dict) else j)[:60])
    _ANN_LAST = {"symbol": str(symbol), "window": [start, end], "rows": len(j.get("data") or []),
                 "total": j.get("total"), "truncated": bool(j.get("truncated")),
                 "stop_reason": j.get("stop_reason"),
                 "total_mismatch": bool(j.get("total_mismatch")),
                 "legacy_cache": bool(j.get("legacy_cache"))}
    out = [(str(a.get("time") or "")[:10], str(a.get("title") or ""))
           for a in (j.get("data") or []) if isinstance(a, dict)]
    if _ANN_LAST["truncated"]:
        # 取不全 → 标题证据可能缺（第三条腿的除权/复牌/重整判定会落「没证据」分支）。留痕不臆造。
        sys.stderr.write(f"[arena_actions] announcements truncated: {_ANN_LAST}\n")
    elif _ANN_LAST["total_mismatch"]:
        # a1de mail#3610 补充3(a)：服务端 total 虚高但已明确 hasMore=false → 证据没缺，只是数据质量标记。
        sys.stderr.write(f"[arena_actions] announcements total_mismatch: {_ANN_LAST}\n")
    return out


_ANN_LAST = {}


def _seg_slope(q, bars, i, end_i, min_pts=4):
    """段内最小二乘 q = a·raw + b。腾讯前复权是「分红减法 + 份额乘法」混合：
    q[t] = a[t]·raw[t] − D[t]（a = Π 之后的 1/m，D = Σ 之后的 d·a），段内是一条直线。
    返回 (a, 点数)；点太少返回 (None, 点数)。"""
    pts = []
    for k in range(i, min(end_i, len(bars))):
        cq = q.get(bars[k]["ts"])
        if cq and bars[k].get("close"):
            pts.append((float(bars[k]["close"]), float(cq)))
    n = len(pts)
    if n < min_pts:
        return None, n
    sx = sum(p[0] for p in pts)
    sy = sum(p[1] for p in pts)
    sxx = sum(p[0] * p[0] for p in pts)
    sxy = sum(p[0] * p[1] for p in pts)
    den = n * sxx - sx * sx
    if abs(den) < 1e-9:
        return None, n
    return (n * sxy - sx * sy) / den, n


def _seg_slope(q, bars, i, end_i, min_pts=4):
    """段内最小二乘 q = a·raw + b。腾讯前复权是「分红减法 + 份额乘法」混合：
    q[t] = a[t]·raw[t] − D[t]（a = Π 之后的 1/m，D = Σ 之后的 d·a），段内是一条直线。
    返回 (a, 点数)；点太少返回 (None, 点数)。"""
    pts = []
    for k in range(i, min(end_i, len(bars))):
        cq = q.get(bars[k]["ts"])
        if cq and bars[k].get("close"):
            pts.append((float(bars[k]["close"]), float(cq)))
    n = len(pts)
    if n < min_pts:
        return None, n
    sx = sum(p[0] for p in pts)
    sy = sum(p[1] for p in pts)
    sxx = sum(p[0] * p[0] for p in pts)
    sxy = sum(p[0] * p[1] for p in pts)
    den = n * sxx - sx * sx
    if abs(den) < 1e-9:
        return None, n
    return (n * sxy - sx * sy) / den, n


def _classify_one(symbol, bars, i, raw_ret, prev_idx=None, next_idx=None):
    """给「越过阈值、表里又没记录」的那一天找证据（r6：E 判据）。返回 (event 或 None, 说明)。

    腾讯前复权**不是乘法复权**，是「分红减法 + 份额乘法」混合（轮动 e8d9 2026-12-12 实测，
    段内最小二乘残差 0.000）：q[t] = a[t]·raw[t] − D[t]，a[t] = Π(之后每个份额事件的 1/m)，
    D[t] = Σ(之后每笔分红 d_e·a[e])。所以「前复权因子之比 = 参考价 ÷ 前收」只在乘法复权下成立
    （r5 的 `ratio = f_before/f_after` 就错在这：低价高股息股无除权的大跌日也会臆造出份额，
    典型 sz000155 2017-12-18 复牌跌停被记成 share_mult=0.9696、adj_ret −31.1%，真实 −28.9%）。

    r6 判据（三步，全部只用价格与因子，类型不靠猜）：
      ① E = (q[t] − q[t−1]) − a·(raw[t] − raw[t−1])，a = t 之后段的斜率。E 不含当日真实涨跌
         （两条相消），复牌/涨跌停日照样成立。|E| ≈ 0 → 没除权，真实行情。
      ② 类型看前后段斜率之比：a_before = a_after/m ⟹ m_slope = a_after/a_before。
         |m_slope − 1| ≤ 1% → 纯分红；m_slope 明显 > 1 → 送转（或送转+派息）。
      ③ 金额用精确式（e8d9）：m = P1/(P1 − E/a)（P1 = 前收 raw），
         d = m·(E/a) − (m−1)·P1（同日「先按送转前股数派息、再乘份额」）。
    配股：腾讯对配股可能按实际配股价另算（实测残差 0.028 > 纯分红 0.023），只标记未判。
    第三条腿取不到抛 ThirdLegError（上层按源故障处理）。
    """
    prev, cur = bars[i - 1], bars[i]
    d = cur["ts"]
    # 腾讯口单次最多回 120 行、取区间里**最后** 120 行：起点放到 i 前 80 根 bar，
    # 这样前段（i 之前约 40 根）与后段（i 之后约 80 根）都有读数
    q = _tencent_qfq_closes(symbol, bars[max(0, i - 80)]["ts"], _shift_date(d, 120))
    # r9（安澜 716e-4）：重整实施公告常在复牌前 7–11 个月（sz002506 2014-12-16 → 复牌
    # 2015-08-12；sh600725 2016-12-23 → 2017-12-01），只看前 30 天必然漏 → 回看 400 天。
    titles = [t for _, t in _announcements(symbol, _shift_date(d, -400), d)]
    exr_ann = [t for t in titles if "除权" in t]
    resum_ann = [t for t in titles if "恢复上市" in t or "退市整理期" in t]
    base = {"date": d, "validated": True, "wide_move": True, "share_mult": 1.0, "cash_div": 0.0}
    gap_days = (date.fromisoformat(d) - date.fromisoformat(prev["ts"])).days
    long_gap = gap_days >= 10
    if not q:
        if resum_ann or long_gap:
            return dict(base, source="real-move", adj_ret=round(raw_ret, 6),
                        raw={"raw_ret": round(raw_ret, 4), "factor": [None, None],
                             "evidence": "resumption-announcement" if resum_ann else "series-start-after-long-gap",
                             "ann": (resum_ann or titles)[:2]}), None
        return None, "腾讯前复权不覆盖：没证据，不臆造"
    q_prev, q_cur = q.get(prev["ts"]), q.get(d)
    if q_prev is None or q_cur is None:
        if exr_ann:
            return None, "复权因子缺一边、公告又提除权：疑似除权但无法定性，不臆造"
        if resum_ann or long_gap:
            return dict(base, source="real-move", adj_ret=round(raw_ret, 6),
                        raw={"raw_ret": round(raw_ret, 4), "factor": [q_prev, q_cur],
                             "evidence": "resumption-announcement" if resum_ann else "series-start-after-long-gap",
                             "ann": (resum_ann or titles)[:2]}), None
        return None, "复权因子缺一边：没证据，不臆造"
    end_i = next_idx if next_idx is not None else min(len(bars), i + 90)
    start_i = prev_idx if prev_idx is not None else max(0, i - 90)
    a_before, n_before = _seg_slope(q, bars, start_i, i)
    a_after, n_after = _seg_slope(q, bars, i, end_i)
    if a_after is None:                      # 事件离序列末尾近：放宽到 3 点、2 点
        a_after, n_after = _seg_slope(q, bars, i, end_i, min_pts=3)
    if a_after is None:
        a_after, n_after = _seg_slope(q, bars, i, end_i, min_pts=2)
    P1, P = float(prev["close"]), float(cur["close"])
    fac = [round(q_prev / P1, 6), round(q_cur / P, 6)]
    if a_after is None:
        if a_before is not None:              # 后段一根 bar 都没有：按「没份额事件」用前段斜率
            a_after, n_after = a_before, 0
        else:
            return None, f"t 之后段太短（{n_after} 点）：没法算斜率，不臆造"
    E = q_cur - q_prev - a_after * (P - P1)
    noise = max(0.02, 0.001 * P)          # 噪声底：实测 |E| ≤ 0.0007（3 位小数口）；腾讯 2 位小数口 ±0.01
    ev_a = E / a_after
    # 重整转增除权（原股东不获配）：公告提「重整」+（标题写「转增…除权」或除权幅度 > 5%）
    explicit = any(("转增" in t and "除权" in t) for t in titles)
    reorg = any("重整" in t for t in titles) and (explicit or ev_a / P1 > 0.05)
    if reorg:
        ref_ratio = 1.0 - ev_a / P1
        return dict(base, source="reorg-dilution", adj_ret=round(raw_ret, 6),
                    ref_ratio=round(ref_ratio, 6),        # 参考价 = 前收 × ref_ratio（只用于涨跌停价，持股不调）
                    raw={"raw_ret": round(raw_ret, 4), "ref_price": round(P1 * ref_ratio, 4),
                         "factor": fac, "E": round(E, 4), "a": round(a_after, 6),
                         "ann": ([t for t in titles if "重整" in t][:1] + exr_ann[:2])}), None
    if abs(E) <= noise:
        if resum_ann:
            return dict(base, source="real-move", adj_ret=round(raw_ret, 6),
                        raw={"raw_ret": round(raw_ret, 4), "factor": fac, "E": round(E, 4),
                             "evidence": "factor-flat+resumption-announcement", "ann": resum_ann[:2]}), None
        return None, "复权因子按段斜率解释：不是除权（真实行情或数据异常）"
    common = {"raw_ret": round(raw_ret, 4), "factor": fac, "E": round(E, 4), "a": round(a_after, 6),
              "a_before": None if a_before is None else round(a_before, 6),
              "from": "tencent-factor", "unverified": True, "resumption": bool(resum_ann) or long_gap}
    # r9（安澜 716e-4 建议三）：复牌场景的推断份额若不是整洁比例，极可能是「重整转增按总股本
    # 算的除权参考价之比」被误读成持股倍数（sz002506 m=1.5656、sh600725 m=2.0 都是这种）。
    # 真送转的 m 落在整洁值附近（±2%）；对不上 → 记 reorg-suspect：持股不调、参考价照扣，
    # 响亮留给门，公告核实前不落送转。注意这是筛查信号不是判据：sh600733 m=4.0008 不整洁
    # 却是真送转——所以只拦「公告也没说送转」的；确要落成送转须公告核实（走修正表 fix）。
    resuming = bool(resum_ann) or long_gap
    _CLEAN_M = (1.0, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 6.0, 7.0, 8.0, 10.0)
    def _m_not_clean(m):
        return all(abs(m - c0) / c0 > 0.02 for c0 in _CLEAN_M)
    def _m_dist(m):
        """r13：m 距最近整洁值的相对距离（自证字段）。<1% = 贴着判据线，体检报数。"""
        return round(min(abs(m - c0) / c0 for c0 in _CLEAN_M), 6)
    # r13（安澜 716e-10，2026-12-12）：股改对价（股权分置改革，2005–2007 高峰）是流通股东**真实获配**
    # ——「每 10 股获 10.2 股」「每 10 股获 3.4 股」这种比例天然不在 _CLEAN_M 里（×1.34 距 1.3 有
    # 3.1%、距 1.5 有 10.7%，无论因子多准都算「不整洁」），旧判据把它们整族判成 reorg-suspect。
    # 公告提「股权分置改革」= 送转证据，视同 split_kw：复牌 + 份额不整洁也不落 suspect，
    # 按推断份额落成送转（unverified=True 留痕，公告核实后走修正表定值）。
    # 注意：reorg（含「重整」）判据在前面已返回，这里不会误伤真重整转增。
    splitreform_kw = [t for t in titles if "股权分置改革" in t or "股权分置" in t]
    div_kw = [t for t in titles if any(k in t for k in
               ("派息", "派发", "利润分配", "权益分派", "分红", "除息", "特别派息"))]
    split_kw = [t for t in titles if any(k in t for k in ("送股", "转增", "转增股本"))]
    if splitreform_kw and resuming and long_gap:
        # 股改实施后复牌：定向转增+定向送股是真实获配，不落「持股不调」
        split_kw = split_kw + splitreform_kw
    rights_kw = [t for t in titles if "配股" in t]
    if rights_kw and ev_a / P1 > 0.05:
        # 配股：腾讯可能按实际配股价另算（e8d9 实测残差 0.028 > 纯分红 0.023），只标记未判
        return dict(base, source="inferred-factor", share_mult=1.0, cash_div=0.0,
                    adj_ret=round(raw_ret, 6),
                    raw=dict(common, type="rights-suspect", ann=rights_kw[:2])), None
    # ② 类型：前后段斜率之比 = 份额倍数（段太短时按公告关键词 + 量级兜底）
    m_slope = None
    if a_before is not None and a_before > 0:
        m_slope = a_after / a_before
    typed = False
    if m_slope is not None and 0.05 <= m_slope <= 20.0:
        if abs(m_slope - 1.0) <= 0.01:
            # 纯分红：d = E/a
            return dict(base, source="inferred-factor", share_mult=1.0, cash_div=round(ev_a, 10),
                        adj_ret=round((P + ev_a) / P1 - 1.0, 6),
                        raw=dict(common, type="dividend", m_slope=round(m_slope, 6),
                                 ann=div_kw[:2] or exr_ann[:2])), None
        if m_slope > 1.01:
            # 送转（或送转+派息）：m 用精确式，d 由 E 分解
            denom = P1 - ev_a
            if denom <= 0:
                return None, f"份额反推分母非正（P1={P1:.2f}, E/a={ev_a:.4f}）：不臆造"
            m = P1 / denom
            if resuming and _m_not_clean(m) and not split_kw:
                # r9：复牌 + 份额不整洁 + 公告没说送转 → 疑似重整转增参考价之比（sz002506 形态）
                ref_ratio = 1.0 - ev_a / P1
                return dict(base, source="reorg-suspect", adj_ret=round(raw_ret, 6),
                            ref_ratio=round(ref_ratio, 6),
                            raw=dict(common, type="reorg-suspect", m_implied=round(m, 6), m_dist=_m_dist(m),
                                     ref_price=round(P1 * ref_ratio, 4),
                                     note="复牌且推断份额非整洁比例：疑似重整转增按总股本算的参考价之比；"
                                          "持股不调，公告核实前不落送转", ann=(resum_ann or titles)[:2])), None
            dv = m * ev_a - (m - 1.0) * P1
            if abs(dv) < 0.05:              # 纯送转的残差：斜率拟合噪声
                dv = 0.0
            if dv < -0.05:
                return dict(base, source="inferred-factor", share_mult=round(m, 10), cash_div=0.0,
                            adj_ret=round(P * m / P1 - 1.0, 6),
                            raw=dict(common, type="rights-suspect", m_slope=round(m_slope, 6),
                                     d_implied=round(dv, 4), ann=rights_kw[:2] or split_kw[:2])), None
            return dict(base, source="inferred-factor", share_mult=round(m, 10), cash_div=round(dv, 10),
                        adj_ret=round((P * m + dv) / P1 - 1.0, 6),
                        raw=dict(common, type="split+dividend" if dv > 0 else "split",
                                 m_slope=round(m_slope, 6), m_dist=_m_dist(m),
                                 ann=(split_kw + div_kw)[:2])), None
        typed = True
    # ③ 兜底：段太短/斜率不可靠——按公告关键词 + 量级（小额多半是分红）
    if rights_kw:
        return dict(base, source="inferred-factor", share_mult=1.0, cash_div=0.0,
                    adj_ret=round(raw_ret, 6),
                    raw=dict(common, type="rights-suspect", m_slope=None, ann=rights_kw[:2])), None
    if split_kw and not div_kw:
        denom = P1 - ev_a
        if denom <= 0:
            return None, f"份额反推分母非正（P1={P1:.2f}, E/a={ev_a:.4f}）：不臆造"
        m = P1 / denom
        if resuming and _m_not_clean(m):
            ref_ratio = 1.0 - ev_a / P1
            return dict(base, source="reorg-suspect", adj_ret=round(raw_ret, 6),
                        ref_ratio=round(ref_ratio, 6),
                        raw=dict(common, type="reorg-suspect", m_implied=round(m, 6), m_dist=_m_dist(m),
                                 ref_price=round(P1 * ref_ratio, 4),
                                 note="复牌且推断份额非整洁比例（公告提送转但比例对不上）；"
                                      "持股不调，公告核实前不落送转", ann=(split_kw + resum_ann)[:2])), None
        return dict(base, source="inferred-factor", share_mult=round(m, 10), cash_div=0.0,
                    adj_ret=round(P * m / P1 - 1.0, 6),
                    raw=dict(common, type="split", m_slope=None, m_dist=_m_dist(m),
                             ann=split_kw[:2])), None
    if (div_kw or ev_a < 0.10 * P1) and not split_kw:
        return dict(base, source="inferred-factor", share_mult=1.0, cash_div=round(ev_a, 10),
                    adj_ret=round((P + ev_a) / P1 - 1.0, 6),
                    raw=dict(common, type="dividend", m_slope=None, ann=div_kw[:2] or exr_ann[:2])), None
    return None, f"有除权（E/a={ev_a:.4f}）但类型定不了（段 {n_before}/{n_after} 点，公告没写清）：不臆造"


def _classify_stock_jumps(symbol, bars, have_dates, notes=None):
    """股票 raw 价越过「未解释跳变」阈值、表里又没有记录的日子：找证据定性（v1.2.2，缺陷档案续三 19）。

    r4 及以前按价格比臆造「白送股份」（share_mult = 前收/收盘），两类日子必错：
      - **重整转增除权**（*ST 康美 2021-12-15、ST 实达 2022-02-15、ST 海投 2021-12-22…）：
        资本公积转增的股份全部给了重整投资人和债权人，**原股东不获配**，raw 跌幅就是真实收益；
      - **恢复上市/重新上市首日**（盐湖股份 2021-08-10 +306%、攀钢钒钛 2018-08-24 +25%）：
        无涨跌幅限制的真实行情，臆造成「份额合并」就把涨幅记成 0。
    两条证据：① 腾讯前复权收盘 ÷ 本地 raw 收盘 = 累计复权因子（**混合复权**，r6 起用段斜率 E 判据，
              不再用因子之比，见 `_classify_one`）；② 巨潮公告标题（重整计划资本公积金转增股本除权 /
              恢复上市 / 退市整理期 / 派息实施 / 转增股本实施）。
    定性见 `_classify_one`。第三条腿取不到抛 ThirdLegError（上层按源故障处理）。
    """
    lim = _BOARD_LIMIT.get(board_of(symbol), 0.10)
    out = []
    have_sorted = sorted(have_dates)
    for i in range(60, len(bars)):
        prev, cur = bars[i - 1], bars[i]
        pc = prev.get("close") or 0.0
        if pc <= 0 or cur["ts"] in have_dates:
            continue
        raw_ret = cur["close"] / pc - 1.0
        if abs(raw_ret) <= lim + 0.005 / pc + 0.003:       # 与 scan_unexplained 同一个阈值
            continue
        # 段终点：表里下一个事件（E 判据要算 t 之后段的斜率，不能跨过下一个事件）
        nxt_date = None
        k = bisect.bisect_right(have_sorted, cur["ts"])
        if k < len(have_sorted):
            nxt_date = have_sorted[k]
        next_idx = len(bars)
        if nxt_date is not None:
            for j in range(i + 1, len(bars)):
                if bars[j]["ts"] >= nxt_date:
                    next_idx = j
                    break
        # 段起点：表里上一个事件（前段斜率）
        prev_idx = 0
        if k > 0:
            pv = have_sorted[k - 1]
            for j in range(i - 1, -1, -1):
                if bars[j]["ts"] <= pv:
                    prev_idx = j
                    break
        ev, why = _classify_one(symbol, bars, i, raw_ret, prev_idx, next_idx)
        if ev:
            out.append(ev)
        elif notes is not None:
            notes.append({"date": cur["ts"], "raw_ret": round(raw_ret, 4), "why": why})
    return out


# --------------------------------------------------------------------------- 主入口

def _cache_path(symbol, start, end, vstart=None):
    """事件表缓存路径。

    r14（2026-12-14）：**键必须能标识内容**。校验行情起点（vstart）会改变表内容——
    回看 550 天与不回看建出来的同一窗口表不同（安澜 716e 缺陷件：sz002602 8 条 vs 7 条）。
    旧键只含 (symbol,start,end)，两条口径轮流覆盖同一文件，谁后写谁赢。

    新键语义（r14）：
      - `vstart` 非空（**校验槽位**：声明了校验起点）→ `<sym>-<start>-<end>-v-<vstart>.json`
        vstart = **声明的**校验起点（= 窗口起点 − 550 天，`lookback_start()`）。
        声明值是**调用方之间的公约**（各路径都按同一条规则算），所以同一窗口的表在
        门/重建/影子仓/喂价之间共享同一个键；而口径不同（回看 vs 不回看）时声明值不同
        → 不同的键 → 谁也覆盖不了谁（安澜 716e 缺陷件由此根除）。
      - `vstart` 为空（**无校验槽位**：调用方压根没声明校验起点）→ `<sym>-<start>-<end>.json`（旧名）
    两个槽位永不撞名：键里带不带 `v-` 段就是分界。
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    base = f"{str(symbol).lower().replace('.', '_')}-{start}-{end}"
    if vstart:
        base = f"{base}-v-{vstart}"
    return os.path.join(CACHE_DIR, f"{base}.json")


def lookback_start(window_start, days=None):
    """校验序列起点 = 窗口起点 − 550 天（r14 的统一规则，**唯一出处**）。

    门（`arena_backtest.run`）、重建脚本、影子仓提交器、喂价都用这一条算声明的 vstart，
    于是同一窗口的表落在**同一个键**上，各路径共享一张表；口径不同（回看 vs 不回看）
    的调用方则落在不同的键上——安澜 716e 缺陷件（两口径轮流覆盖同一文件）由此根除。
    """
    d = int(days if days is not None else LOOKBACK_DAYS)
    return (date.fromisoformat(str(window_start)[:10]) - timedelta(days=d)).isoformat()


def parse_cache_name(fn):
    """解析事件表缓存文件名 → (symbol, start, end, vstart)；不是事件表键 → None。

    r14 的键有两种形态：
      - `<sym>-<start>-<end>-v-<vstart>.json`（有校验口径）
      - `<sym>-<start>-<end>.json`（无校验口径：喂价当年窗）
    所有遍历 cache/actions 的工具（重建、体检、对账、迁移）都用这一个函数解析，
    免得各处各写一套正则、各漏一处。
    """
    fn = str(fn)
    if not fn.endswith(".json"):
        return None
    stem = fn[:-5]
    parts = stem.split("-")
    if len(parts) == 7:
        sym = parts[0]
        start = "-".join(parts[1:4])
        end = "-".join(parts[4:7])
        return sym, start, end, None
    if len(parts) == 11 and parts[7] == "v":
        # sym-YYYY-MM-DD-YYYY-MM-DD-v-YYYY-MM-DD
        sym = parts[0]
        start = "-".join(parts[1:4])
        end = "-".join(parts[4:7])
        vstart = "-".join(parts[8:11])
        return sym, start, end, vstart
    return None


def _feed_start(bars):
    """**实际喂进去的校验序列首根**——表内 `_vstart_actual`（内容真相）。

    与「声明值」（`_vstart`，键里 v- 段的值）分开记：
      - 键按**声明值**命名 → 调用方之间有公约（同一窗口共享同一张表）；
      - 表内按**实际值**自述 → 内容真相。实际值与声明值不同 = 喂的序列比声明的窄
        （安澜旧版 run_live 的形态：声称回看、实际没回看）→ 写闸挡住（不许互相覆盖）。
    """
    if bars:
        try:
            return str(bars[0]["ts"])[:10]
        except Exception:  # noqa: BLE001
            return None
    return None


def _declared_vstart(symbol, start, bars, vstart=None):
    """**声明的**校验起点（名义值）——缓存键里 `v-` 段的值。

    语义（r14）：
      - **显式声明了 vstart** → 用它。调用方声明「我的校验序列从哪天起」——
        门/重建/影子仓/喂价都给「窗口起点 − 550 天」（`lookback_start()`），
        键可由 (symbol,start,end) + 规则算出，各路径共享同一张表。
      - **给了 bars 没声明 vstart** → **按统一规则推**：窗口起点 − 550 天
        （`lookback_start(start)`），**不用 bars[0]["ts"]**。
        为什么不用 bars[0]：那是**源返回的第一根行情日**，会因首根落在非交易日而逐日漂移
        （2013-06-30 是周六，源给的第一根是 2013-07-01）→ 同一条路径两次跑出两个键，
        缓存命中率归零、共享表也共享不上。名义值由「窗口起点 + 固定天数」算出，
        **跨路径、跨天、跨源都稳定**。
        「口径不同」的调用方（旧版 run_live 不回看）算出的名义值也不同
        （它的窗口起点没减 550 天）→ 落在**另一个键**上，谁也覆盖不了谁
        （安澜 716e 缺陷件由此根除），不必依赖调用方自觉。
      - **两者都没有** → None（无校验槽位：调用方压根没给校验序列，键是旧名）。
    """
    if vstart:
        return str(vstart)[:10]
    if bars:
        try:
            return lookback_start(start)
        except Exception:  # noqa: BLE001  start 形态不认识 → 退回实际首根
            return _feed_start(bars)
    return None


def fetch_candidates(symbol):
    """取源表候选事件（不含价格校验）：返回 (sources, cands, src_err, partial)。

    股票→东财；基金→新浪；指数→无；其他种类（债券/可转债）赛场不交易、不取。
    src_err=True 表示源当时取不到（网络/限流）——调用方**不要落缓存**。
    partial=True 表示只取到一部分（东财后续页失败）——能用但不完整，同样不落缓存。
    """
    symbol = str(symbol).lower()
    kind = kind_of(symbol)
    sources = [f"kind:{kind}"]
    if kind == "index":
        return sources + ["index-no-actions"], [], False, False
    if kind not in ("stock", "fund"):
        return sources + ["no-source-for-kind"], [], False, False
    state = {}
    try:
        cands = _fund_candidates(symbol) if kind == "fund" else _stock_candidates(symbol, state)
        if cands:
            sources.append("sina" if kind == "fund" else "eastmoney")
        if kind == "stock":
            # 配股与分红送转合并：同日两者都有 → 股数乘数与现金都相加
            # （1 股老股 = (1+s) 股送转 + n 股配股；除权参考价 = (前收 − 派息 + n×配股价)/(1+s+n)）
            rights = _rights_candidates(symbol)
            sources.append("rights-checked")          # 配股表查过（空也是查过；门据此判「没取过」）
            if rights:
                sources.append("eastmoney-rights")
                by_date = {c["date"]: c for c in cands}
                for r in rights:
                    b = by_date.get(r["date"])
                    if b is None:
                        cands.append(r)
                        by_date[r["date"]] = r
                    else:
                        b["share_mult"] = round(b["share_mult"] + (r["share_mult"] - 1.0), 10)
                        b["cash_div"] = round(b["cash_div"] + r["cash_div"], 10)
                        b["source"] = b.get("source", "") + "+rights"
                        b.setdefault("raw", {})["rights"] = r["raw"]
        if state.get("partial"):
            return sources + ["eastmoney-partial"], cands, True, True
        return sources, cands, False, False
    except Exception as e:  # noqa: BLE001
        sources.append(f"{'sina' if kind == 'fund' else 'eastmoney'}-error:{type(e).__name__}")
        return sources, [], True, False


# --------------------------------------------------------------------------- 对账修正（r7）
# CORRECTIONS_FILE / _CORR_CACHE 定义在文件顶部 anchor_base 旁（随 BASE 重锚）。


def load_corrections():
    """对账修正表 → {(标的, 官方除权日): 修正}。文件缺/坏 → {}（当没有修正）。

    表是「规则」的一部分（改表 = 改口径，必须同时升 ACTIONS_VERSION、先公示）；
    每条必须有 evidence（公告链接/对账报告行）与 as_of。按 mtime 缓存 60 秒。
    """
    now = time.time()
    if now - _CORR_CACHE["at"] < 60 and _CORR_CACHE["mtime"] is not None:
        return _CORR_CACHE["corr"]
    try:
        mt = os.path.getmtime(CORRECTIONS_FILE)
        if mt != _CORR_CACHE["mtime"]:
            j = json.load(open(CORRECTIONS_FILE, encoding="utf-8"))
            corr = {}
            for k, v in (j.get("corrections") or {}).items():
                sym, _, d = str(k).partition("|")
                corr[(sym.lower(), d)] = v
            _CORR_CACHE.update(mtime=mt, corr=corr)
    except Exception:
        _CORR_CACHE.update(mtime=None, corr={})
    _CORR_CACHE["at"] = now
    return _CORR_CACHE["corr"]


def apply_corrections(symbol, cands, dropped, bars=None):
    """把修正表套到候选事件上。返回 (cands, hits)。

    - fix：这一天已有事件 → 改金额/份额，记 `corrected`（原值、证据、as_of）；
    - add：这一天没有事件 → 新增一条（公告核实过，**不做价格校验**：validated=True）；
    - drop：删掉这一天的事件。
    修正表里的日子一律从「校验丢弃」名单里撤掉——公告核实过的事件不许再被丢。
    除权日落在停牌期里 → 顺延到其后第一根 bar（与 `_validate_and_fix` 同一套，记 ex_date）。
    """
    mine = sorted((d, v) for (s, d), v in load_corrections().items() if s == str(symbol).lower())
    if not mine:
        return cands, []
    dates = [b["ts"] for b in bars] if bars else []
    hits = []
    for d, v in mine:
        op = v.get("op", "fix")
        if op == "drop":
            n0 = len(cands)
            cands = [c for c in cands if (c.get("ex_date") or c["date"]) != d]
            dropped[:] = [x for x in dropped if x.get("at") != d]
            if len(cands) != n0:
                hits.append({"date": d, "op": "drop"})
                continue
        at = d
        if dates:
            if d < dates[0]:
                continue                      # 窗口外的事件归别的窗口管
            if d > dates[-1]:
                # r11（42a8 #42a8-13，缺陷 B 同族）：晚于行情末根的修正条不再吞——未来事件校验
                # 本来做不了（add/fix 公告核实过，validated=True 是它的语义），直接落在原日期
                # at=d，与不带行情的喂价路径同口径；add 撞源事件（含 r11 直通的未来源事件）照旧让位。
                pass
            else:
                at = dates[bisect.bisect_left(dates, d)]   # 落停牌期/非交易日 → 顺延到其后第一根 bar
        dropped[:] = [x for x in dropped if x.get("at") != d]
        tgt = [c for c in cands if (c.get("ex_date") or c["date"]) == d]
        ev = {"as_of": v.get("as_of"), "evidence": v.get("evidence"), "note": v.get("note")}
        if tgt and op == "add":
            # r8（安澜 716e 2026-12-12，缺陷档案 note-…-add-correction-double-count.md）：
            # add 撞上源事件 → **不叠**。r7 的 88 条 add 是「东财表整条漏记」，而东财表是活数据源——
            # 它日后回填其中一条时，这里再叠一条 correction 事件，同一笔分红就被 _build 的同 bar
            # 合并相加成两遍（回测与喂价路径都中；actions_version 不动、scan_unexplained 为空，
            # 读数全绿，是颗定时雷）。公告核实过的是「这一天有这笔分红」：源表既然也记了，就以
            # 源表为准、修正让位，响亮记 skipped 供体检与门读。
            hits.append({"date": d, "op": "add", "at": at, "skipped": "source-has-event"})
            continue
        if op == "fix" and tgt:
            # 改在**副本**上：候选字典可能被多个窗口共用（重建脚本一份候选连建多个窗口），
            # 原地改会让 source 一次窗多一个「+correction」、corrected.orig 丢掉真正的表值（r7 落地当天实测）
            tset = {id(c) for c in tgt}
            new_c = []
            for c in cands:
                if id(c) in tset:
                    c = dict(c)
                    orig = {k: c.get(k) for k in ("share_mult", "cash_div", "ref_ratio", "source")}
                    # r13（安澜 716e-10，2026-12-12）：修正表 fix 可以改 source。r12 把两条经公告核实的
                    # 真送转（sh600108 2006-06-14 ×2.02、sh600170 2005-11-08 ×1.34）记成 reorg-suspect
                    # （share_mult=1.0、带 ref_ratio，语义「持股不调」）——只把 share_mult 改对没用，
                    # source 仍是 reorg-suspect，引擎与 scan_unexplained 照旧走 NO_ENTITLEMENT 分支。
                    # 公告核实的优先级高于机器推断：修正表写了 source 就一并改写。
                    # 改写时清掉 ref_ratio（那是「不调持股」的语义，留着会让引擎按它算涨跌停价）。
                    for k in ("share_mult", "cash_div", "ref_ratio"):   # r9：reorg 语义带 ref_ratio
                        if v.get(k) is not None:
                            c[k] = float(v[k])
                    if v.get("source"):
                        c["source"] = str(v["source"])
                        c.pop("ref_ratio", None)
                        if (c.get("raw") or {}).get("type") == "reorg-suspect":
                            c["raw"] = dict(c["raw"], type="corrected-from-reorg-suspect",
                                            m_orig=(c["raw"] or {}).get("m_implied"))
                    c["source"] = "+".join(dict.fromkeys(((c.get("source") or "").split("+")) + ["correction"])).strip("+")
                    c["validated"] = True
                    c["corrected"] = dict(ev, orig=orig)
                new_c.append(c)
            cands = new_c
            hits.append({"date": d, "op": "fix", "at": at})
        elif op in ("fix", "add"):
            cands.append({"date": at, "share_mult": float(v.get("share_mult") or 1.0),
                          "cash_div": float(v.get("cash_div") or 0.0),
                          **({"ref_ratio": float(v["ref_ratio"])} if v.get("ref_ratio") is not None else {}),
                          "source": "correction", "validated": True,
                          "raw": {"plan": v.get("plan"), "report_date": v.get("report_date")},
                          "corrected": ev, **({"ex_date": d} if at != d else {})})
            hits.append({"date": d, "op": "add", "at": at})
    cands.sort(key=lambda c: c["date"])
    return cands, hits


def _build(symbol, start, end, sources, cands, src_err, bars, kind=None, partial=False, bars_win=None,
           vstart=None):
    """候选事件 + raw 价 → 归一化事件表（字典）。纯函数，不落盘。

    bars_win（r12）：窗口内的行情。自描述字段 _bars_first/_bars_last/_bars_first_line/_bars_gap
    一律按它算；bars 可以比窗口宽（校验要窗口外的回看段：停牌跨窗口起点的除权日，只有
    窗口外的 bar 才有前收）。不给 bars_win → 退回 bars（窄喂的调用方与旧测试兼容）。

    vstart（r14）：本次建表用的**校验序列起点**，写进表内 `_vstart` 自述字段。
    不给 → 从 bars[0]["ts"] 派生；两者都没有 → None（无校验口径）。
    """
    kind = kind or kind_of(symbol)
    # r14：声明值（键）= 调用方声明的校验起点；实际值（内容真相）= 实际喂进去的首根。
    # 给了 bars 没声明 vstart → 声明值退化为实际值（键仍与内容一致，不会两说）。
    out_vstart_actual = _feed_start(bars)
    out_vstart = _declared_vstart(symbol, start, bars, vstart)
    cands = list(cands)      # 不许动调用方的候选列表（r7 落地当天实测：无行情路径下 apply_corrections 往传入的
                             # 列表里 append，一份候选连建多个窗口时，后面的窗口会多出一条修正事件——现金翻倍）
    if not bars and kind == "fund":
        # 没有行情可校验（实盘喂价路径）：至少把新浪表里「u 回退」的脏行挡掉——
        # 负的纯分红会让引擎倒扣持有人现金。有行情时交给 _validate_and_fix 按价格判。
        clean = []
        for c in cands:
            if (c.get("cash_div") or 0.0) < 0:
                if abs(c.get("share_mult", 1.0) - 1.0) < 1e-9:
                    continue
                c = dict(c, cash_div=0.0)
            clean.append(c)
        cands = clean
    n_cand = len(cands)
    dropped, rolled, merged, merged_conflicts = [], [], [], []
    third_err, jump_notes = None, []
    if bars:
        st = {"dropped": dropped, "rolled": rolled, "merged": merged}
        cands = _validate_and_fix(cands, bars, symbol, st, win_start=start)
        cands, corr_hits = apply_corrections(symbol, cands, dropped, bars)
        # 源里有记录、校验没过的日子不交给跳变兜底臆造（配股被当成送转就是这么来的，e8d9）
        have = ({c["date"] for c in cands} | {c["ex_date"] for c in cands if c.get("ex_date")}
                | {d["at"] for d in dropped})
        # r12：兜底扫描只喂窗口内行情（bars_win）——校验行情带 550 天回看段，
        # 回看段里的超板限跳变不该被推断成本窗事件，「前 60 根不扫」也要按窗口内索引算。
        _scan_bars = bars_win if bars_win is not None else bars
        if kind == "fund":
            cands += _infer_jumps(symbol, _scan_bars, have)
        elif kind == "stock" and not src_err:
            try:                                   # 第三条腿：复权因子 + 公告（v1.2.2）
                cands += _classify_stock_jumps(symbol, _scan_bars, have, jump_notes)
            except ThirdLegError as e:  # noqa: BLE001
                third_err = str(e)
        sources = sources + ["validated"]
        if kind == "stock" and not src_err:
            sources = sources + [f"third-leg-error:{third_err}" if third_err else "third-leg"]
    if not bars:
        cands, corr_hits = apply_corrections(symbol, cands, dropped, None)
    cands = [c for c in cands if start <= c["date"] <= end]
    # 修正表补进来的事件可能与顺延/合并事件落在同一根 bar 上：同样串联，不许静默覆盖（r7）
    groups = {}
    for c in cands:
        groups.setdefault(c["date"], []).append(c)
    cands = []
    for d in sorted(groups):
        g = groups[d]
        if len(g) > 1:
            # r8 判别式（安澜 716e 2026-12-12，缺陷档案 note-…-add-correction-double-count.md）：
            # 同 bar 一组事件的**原除权日**全相同、且其中有 correction 来源 → 不是停牌顺延链
            # （顺延链的 ex_date 各不相同），是同一笔分红被「修正表」与「源表（日后回填）」各认领
            # 一遍——串联相加就是双记，且 _ver 不动、读数全绿，没人会想到重跑门。
            # 处理：保留 correction 那条（公告核实过的优先），其余记进 _dropped 与 _merged_conflict
            # （响亮；cache_status 据此判坏）。纯源表的同除权日碰撞不在此拆：基金新浪差分表同日
            # 相邻行各出「顺序分量」，串联相加正是它的合法语义（股票东财表按日去重，出不了）。
            exs = {x.get("ex_date") or x["date"] for x in g}
            has_corr = any("correction" in str(x.get("source") or "") for x in g)
            if len(exs) == 1 and has_corr:
                g_sorted = sorted(g, key=lambda x: (0 if "correction" in str(x.get("source") or "") else 1,
                                                    x.get("ex_date") or x["date"]))
                keep, outs = g_sorted[0], g_sorted[1:]
                for x in outs:
                    dropped.append({"date": next(iter(exs)), "at": d, "source": x.get("source"),
                                    "why": f"duplicate-same-ex-date（同一除权日被两条事件认领；保留 "
                                           f"{keep.get('source') or '?'}，丢弃这条，不串联相加）"})
                merged_conflicts.append({"at": d, "ex_date": next(iter(exs)),
                                         "kept": {k: keep.get(k) for k in ("source", "share_mult", "cash_div")},
                                         "dropped": [{k: x.get(k) for k in ("source", "share_mult", "cash_div")}
                                                     for x in outs]})
                g = [keep]
            else:
                g = [_serial_merge(g)]
                merged.append({"at": d, "from": [x.get("ex_date") or x["date"] for x in groups[d]],
                               "share_mult": g[0]["share_mult"], "cash_div": g[0]["cash_div"], "with": "correction"})
        cands.extend(g)
    out = {c["date"]: c for c in cands}
    if corr_hits:
        out["_corrections"] = corr_hits
    out["_sources"] = sources or ["none"]
    out["_symbol"] = symbol
    out["_window"] = [start, end]
    out["_kind"] = kind
    out["_ver"] = ACTIONS_VERSION
    out["_vstart"] = out_vstart              # r14：声明的校验起点 = 键里 v- 段的值
    out["_vstart_actual"] = out_vstart_actual  # r14：实际喂进去的校验序列首根（内容真相）
    out["_candidates"] = n_cand          # 源表里的候选数（含校验不过被丢弃的）
    out["_empty"] = (n_cand == 0 and not cands and kind in ("stock", "fund"))
    # 行情覆盖自描述（2026-12-12 续六，安澜 716e 缺陷档案 note-…-r8-zero-event-windows.md）：
    # 候选落在行情覆盖之前会被 _validate_and_fix 第一行静默跳过（连「丢」都不记），
    # 体检只看版本号与坏标记就照不到。这里把「校验用的行情首/尾根」和「窗口内却落在
    # 覆盖之前的候选数」一并写进文件：_bars_gap 存在 = 有候选被静默跳过（现场铁证，
    # 体检判 incomplete）；_bars_first 在且无 _bars_gap = 窗口内候选全部过了校验流程
    # （含「候选都在窗口起点之前」的良构空表，自证清白，不靠外部审计豁免）。
    _bw = bars_win if bars_win is not None else bars       # r12：自描述一律按窗口内行情
    if bars:
        out["_bars_first"], out["_bars_last"] = _bw[0]["ts"], _bw[-1]["ts"]
        # r11 附（716e #3000 / e8d9 #3004 发现 B）：首根 prev_close 是「行情覆盖是否
        # 良构」的自证——None = 源覆盖本来就从这开始（窗口内候选全在首根之前 = 良构空表，
        # 体检不算坏）；非 None = 源知道更早的价却被切掉了（截尾/停牌跨窗）= 真缺口。
        # 体检 cache_status 按它区分 _bars_gap 的良构与真缺口。
        out["_bars_first_line"] = {"ts": _bw[0]["ts"],
                                   "prev_close": _bw[0].get("prev_close")}
        # 窗口内、行情首根之前被静默跳过的候选日（_validate_and_fix 记在 skipped_pre）；
        # 窗口外的不算（那本就不是本窗口的事件）。有就是「行情覆盖不足吞候选」的铁证。
        gap = sorted({d for d in st.get("skipped_pre") or [] if start <= d < _bw[0]["ts"]})
        # r12：窗口起点之前被跳过的候选只记数（不判坏——窗口外的事归别的窗口管，
        # 扩域判坏会误伤 45% 的文件，e8d9 #3396 实测 10,922/24,296）。真停牌跨窗由上面的
        # 闸门顺延落表，不走这里。
        _pw = sorted({d for d in st.get("skipped_pre") or [] if d < start})
        if _pw:
            out["_pre_window_skipped"] = {"n": len(_pw), "first": _pw[0], "last": _pw[-1]}
        if gap:
            out["_bars_gap"] = {"n": len(gap), "first": gap[0], "last": gap[-1]}
        # r11（42a8 #42a8-13）：晚于行情末根、直通放行的已公告候选（validated=None）。
        # 有它 = 本窗表里有「数据源已知、行情还验证不了」的未来事件——正常；一条都没有
        # 且源表后来补挂了，说明建表时源还没这份公告（下次预热重建自然带上）。
        # r11 附（716e #3000 建议 3）：first 距行情末根超过一年 ≠「已公告的未来」——
        # 分红公告最多提前几个月，隔年多半是「行情断在过去」（如 sh600561 行情被 8000 行
        # 截尾断在 2020-06-24，2022-06-30 除息成了假·未来）。标 suspect，体检判不完整。
        fk = sorted(d for d in (st.get("future_kept") or []) if start <= d <= end)
        if fk:
            out["_future_kept"] = {"n": len(fk), "first": fk[0], "last": fk[-1]}
            try:
                import datetime as _dt3
                _gap = (_dt3.date.fromisoformat(fk[0]) - _dt3.date.fromisoformat(bars[-1]["ts"])).days
                if _gap > 366:
                    out["_future_kept"]["suspect"] = True
                    out["_future_kept"]["bars_last"] = bars[-1]["ts"]
                    out["_future_kept"]["why"] = f"first 距行情末根 {_gap} 天——多半是行情断在过去，不是已公告的未来"
            except Exception:
                pass
    if dropped:
        out["_dropped"] = dropped
    if rolled:
        out["_rolled"] = rolled
    if merged:
        out["_merged"] = merged          # 同一复牌 bar 上多个事件合并（r7）
    if merged_conflicts:
        out["_merged_conflict"] = merged_conflicts   # 同 bar 同除权日的重复认领（r8，响亮；体检判坏项）
    if jump_notes:
        out["_jump_notes"] = jump_notes        # 越过阈值但没证据定性的日子（门会照报未解释跳变）
    if third_err:
        out["_third_leg_error"] = third_err
    if src_err or third_err:
        out["_not_cached"] = (f"第三条腿取数失败（{third_err}），不落缓存" if third_err and not src_err else
                              "源只取到一部分（不完整）" if partial else
                              "源取数失败，不落缓存（落了就把「暂时取不到」缓存成「没有事件」）")
        out["_source_failed"] = not (partial and not third_err)
        out["_partial"] = bool(partial)
    return out


_VER_RANK = re.compile(r"-r(\d+)$")


def _ver_rank(ver):
    """口径版本号的大小：`v1.2.2-20261212-r6` → 6；认不出（没有 -rN 尾巴）→ None。"""
    m = _VER_RANK.search(str(ver or ""))
    return int(m.group(1)) if m else None


def write_cache(out):
    """把事件表落到缓存（原子写）。`_not_cached` 的不落。返回是否落了盘。

    **写保护**（2026-12-12，缺陷档案续五）：盘上文件的口径版本号比本进程**新**时不许覆盖。
    内存里还是旧代码的长跑进程（升级前 import 的）会把新口径文件当失效重取、再用旧口径
    写回去（r5 迁移期间 478 个文件被写回 r4；r6 期间 42a8 的回测工人写回 200+ 个 r5）。
    被挡下时返回 False，调用方照常用自己刚算的结果——门会照报它自己的 actions_version。

    **同键校验闸**（r14，2026-12-14，安澜 716e 缺陷件）：键里已含校验起点（`_vstart`），
    同一键下的表本该只有一种校验口径；若盘上文件的 `_vstart` 与本次不同 → **拒写**。
    （键不同就不会撞；这一道是给「旧进程用旧键名写回」与「手工改坏」兜底的第二层保险。）
    """
    if out.get("_not_cached"):
        return False
    vstart = out.get("_vstart")
    vstart_actual = out.get("_vstart_actual")
    path = _cache_path(out["_symbol"], *out["_window"], vstart=vstart)
    try:
        with open(path, encoding="utf-8") as f:
            cur = json.load(f)
        cur_ver = cur.get("_ver")
        cur_vstart = cur.get("_vstart")
        cur_actual = cur.get("_vstart_actual")
    except Exception:
        cur_ver, cur_vstart, cur_actual = None, None, None
    a, b = _ver_rank(cur_ver), _ver_rank(out.get("_ver"))
    if a is not None and b is not None and a > b:
        return False
    if cur_ver == out.get("_ver"):
        # 同一键、同一口径版本：声明值或实际值不同 = 键与内容脱节 → 拒写。
        # 实际值这层是「内容口径」的闸：同一键下，内容是另一口径建的表（安澜旧版 run_live 的形态：
        # 声称回看、实际没回看）不许覆盖。盘上件的 `_vstart_actual` 未知（迁移来的旧件）→ 放行。
        if (cur_vstart or None) != (vstart or None):
            return False
        if cur_actual is not None and (cur_actual or None) != (vstart_actual or None):
            return False
        if cur_vstart is not None and (cur_vstart or None) != (vstart or None):
            return False
    try:
        atomic_json_dump(out, path, ensure_ascii=False, indent=1)
    except Exception:
        return False
    return True


def load_actions(symbol, start, end, bars=None, refresh=False, ttl=86400, vstart=None):
    """取某标的在 [start,end] 内的除权除息事件，返回 {date: action}。

    bars: 可选，raw 日线（用于校验与兜底推断）；不给则只用源数据不校验。
    vstart（r14，2026-12-14）：**校验行情起点**，是缓存键的一部分。
      - 给了 bars 不给 vstart → 从 bars[0]["ts"] 派生（键自动带上校验起点）；
      - 给了 bars 又给 vstart → 用给的（门/重建/影子仓都显式给，口径唯一）；
      - 没有 bars → vstart 强制 None（无校验槽位，键是旧名）。
      读缓存时校验表内 `_vstart` 与本次一致，不一致 → 当失效重算。
    顺序：股票→东财；基金→新浪；指数→无；校验不过丢弃（基金脏行可改判折算）；
    最后用 raw 跳变兜底。
    """
    # r14：声明值 = 调用方声明的校验起点（键）；实际值 = 实际喂进去的首根（内容真相）。
    feed_actual = _feed_start(bars)
    feed_declared = _declared_vstart(symbol, start, bars, vstart)
    cp = _cache_path(symbol, start, end, vstart=feed_declared)
    if os.path.exists(cp) and not refresh:
        try:
            cached = json.load(open(cp, encoding="utf-8"))
            # r14 读时校验：口径版本 + **声明值**（键里的 v- 段）一致。
            # 实际值（内容真相）不进读闸：它依赖源返回的首根行情日（vstart 常落在非交易日），
            # 同一口径的两次取数可能差一天 → 拿它当读闸会误判失效、逼着走慢路。
            # 内容宽窄的防护放在**写闸**（write_cache）：内容口径不同的表不许互相覆盖。
            if cached.get("_ver") == ACTIONS_VERSION and \
                    (cached.get("_vstart") or None) == (feed_declared or None):
                # 「源里一条都没有」只信 1 小时：空结果既可能是真没有，也可能是源当时抽风
                ttl_eff = min(ttl, EMPTY_TTL) if cached.get("_empty") else ttl
                if time.time() - os.path.getmtime(cp) < ttl_eff:
                    return cached
        except Exception:
            pass
    sources, cands, src_err, partial = fetch_candidates(symbol)
    out = _build(symbol, start, end, sources, cands, src_err, bars, partial=partial,
                 vstart=feed_declared)
    write_cache(out)
    return out


# --------------------------------------------------------------------------- 应用

def _clean(acts):
    return {d: a for d, a in (acts or {}).items() if not d.startswith("_")}


def attach_actions(bars, acts):
    """给引擎的 bar：除权日挂 action 字段，并把 prev_close 修正为除权除息参考价。"""
    acts = _clean(acts)
    out, prev = [], None
    for b in bars:
        a = acts.get(b["ts"])
        if a:
            b = dict(b)
            if prev is not None and prev.get("close"):
                if a.get("ref_ratio"):
                    # 无权益除权（重整转增）：持股不调，prev_close 只改成除权参考价——涨跌停价按它算
                    b["prev_close"] = round(prev["close"] * a["ref_ratio"], 6)
                else:
                    b["prev_close"] = round((prev["close"] - a["cash_div"]) / a["share_mult"], 6)
            b["action"] = {k: a.get(k) for k in ("date", "share_mult", "cash_div",
                                                "source", "validated", "ref_ratio")}
        out.append(b)
        prev = b
    return out


def adjusted_view(bars, acts):
    """给策略看的复权价（后复权、分红再投资口径）：逐日乘累计因子。

    事件日因子 F = 前收 ÷ 除权除息参考价 = prev_close / ((prev_close - cash_div) / share_mult)。
    于是复权价在事件日的涨跌 = close / ex_ref - 1，正是交易所的「除权涨跌幅」、
    也正是持有人把现金红利按参考价再投资后的真实收益。
    （v1.2 首版用 share_mult × (1 + cash_div/前收)，送转+分红同时发生时差一个
    (股息率)² 的二阶小量——600188 2023-07-17 实测差 0.8pp，v1.2.1 改精确。）
    """
    acts = _clean(acts)
    out, cum, prev = [], 1.0, None
    for b in bars:
        a = acts.get(b["ts"])
        if a and prev and prev.get("close") and a.get("share_mult"):
            ex_ref = (prev["close"] - a["cash_div"]) / a["share_mult"]
            if ex_ref > 0:
                cum *= prev["close"] / ex_ref
        nb = dict(b)
        if abs(cum - 1.0) > 1e-12:
            for k in ("open", "high", "low", "close"):
                if nb.get(k) is not None:
                    nb[k] = round(nb[k] * cum, 6)
            if nb.get("volume") and a and a.get("share_mult"):
                nb["volume"] = round(nb["volume"] / a["share_mult"], 6)
        # prev_close 必须与同一条复权序列自洽（2027-01-01，810f #4075）：raw bar 的
        # prev_close 在除权日 = 上一根 raw close（未除权前收），把 exp(除权) 后的 cum
        # 乘上去会把除权缺口算成真跌幅（sh600000 2026-07-16：真 −0.45% 算成 −4.94%）。
        # 有上一根复权 bar 就直接取它的 close。
        # 窗口首根没有前一根可参照：cum 恒为 1.0（首根不可能有除权事件可乘），
        # 故其 prev_close 保持 raw 原值不做任何缩放（2027-01-01 a1de 复核 B2 澄清）。
        # else 分支仅在「上一根复权 close 为 None」时触发（全量 raw 缓存 0 例，生产不可达），
        # 保留作防御性兜底；此时把 raw prev_close 按当时 cum 缩放只是近似，不为生产语义。
        if out and out[-1].get("close") is not None:
            nb["prev_close"] = out[-1]["close"]
        elif nb.get("prev_close") is not None and abs(cum - 1.0) > 1e-12:
            nb["prev_close"] = round(nb["prev_close"] * cum, 6)
        out.append(nb)
        prev = b
    return out


# --------------------------------------------------------------------------- 门：未解释跳变

def scan_unexplained(bars, acts, symbol="", skip_first=60):
    """扫 raw 日线里 |涨跌| 超过板限*1.05 的日子，返回没被公司行动解释的那些。

    - 新股/新基金前 skip_first 根 bar 不扫（IPO 前 5 日无涨跌停、首日暴涨是常态）；
    - 基金按 21% 判（科创/创业板 ETF 单日可 ±20%，2024-09-30 588000 +19.95% 是真行情）；
    - 股票按所属板限判（主板 10%、双创 20%、北交 30%）。
    """
    acts = _clean(acts)
    if not (is_stock(symbol) or is_fund(symbol)):
        return []                        # 指数、债券没有除权除息，也没有板限可言
    if is_fund(symbol):
        # 双创 ETF 单日可 ±20%（588000 2024-09-30 +19.95% 是真行情）→ 按 21% 判；
        # 深市 ETF 代码段分不清是否创业板 → 也按 21%；其余沪市基金按 10% 板限判。
        mkt, code = _split6(symbol)
        lim = 0.20 if (mkt == "sz" or code.startswith(("588", "589"))) else 0.10
    else:
        lim = _BOARD_LIMIT.get(board_of(symbol), 0.10)
    # 阈值按价位舍入放宽：涨跌停价 = round(前收×(1±板限), 2)，低价股一分钱的舍入就能让
    # 「涨停」超过板限 1%（600340 前收 0.85，涨停 0.94 = +10.59%，不是未解释跳变）。
    out, prev = [], None
    for i, b in enumerate(bars):
        if i < skip_first:
            prev = b
            continue
        if prev and prev.get("close"):
            raw_ret = b["close"] / prev["close"] - 1.0
            thr = lim + 0.005 / prev["close"] + 0.003
            if abs(raw_ret) > thr:
                a = acts.get(b["ts"])
                if a and a.get("source") in NO_ENTITLEMENT:
                    # 重整转增除权（股东不获配，raw 跌幅即真实收益）/ 恢复上市等真实行情：
                    # 有复权因子与公告为证，持股不该调——算已解释。**不设上限**（r9 修订：
                    # 盐湖 2021-08-10 恢复上市 +306% 是真行情，测试锁定；核实类豁免设限会误报）。
                    # 安澜 716e-4 建议四针对的 sz002506 +986% 走的是下面的推断事件分支——
                    # 那边的复牌豁免才设 100% 上限；核实过的 reorg（ref_ratio）在更下面无条件放行。
                    adj_ret, explained = round(raw_ret, 4), True
                elif a:
                    adj_ret = (b["close"] * a["share_mult"] + a["cash_div"]) / prev["close"] - 1.0
                    if a.get("ref_ratio") is not None:
                        # r9：重整转增（公告核实，reorg-dilution / correction 带 ref_ratio）——
                        # 参考价已扣、持股不调，raw 涨跌就是复牌无涨跌幅首日的真实行情，多大都算已解释
                        adj_ret, explained = round((b["close"] / (prev["close"] * a["ref_ratio"]) - 1.0), 4), True
                    else:
                        # 恢复上市/重新上市首日没有涨跌停：除权后的剩余涨跌是真实行情，再大也不算未解释
                        explained = (abs(adj_ret) < max(lim * 1.5, 0.12)
                                     or (bool((a.get("raw") or {}).get("resumption"))
                                         and abs(adj_ret) <= 1.0))   # r9：复牌豁免设 100% 上限
                else:
                    adj_ret, explained = None, False
                if not explained:
                    out.append({"date": b["ts"], "symbol": symbol,
                                "raw_ret": round(raw_ret, 4),
                                "adjusted_ret": round(adj_ret, 4) if adj_ret is not None else None,
                                "action": bool(a)})
        prev = b
    return out


def scan_universe_jumps(bars_by_symbol, acts_by_symbol):
    out = {}
    for s, bars in bars_by_symbol.items():
        u = scan_unexplained(bars, acts_by_symbol.get(s) or {}, symbol=s)
        if u:
            out[s] = u
    return out
