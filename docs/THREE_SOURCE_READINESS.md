# 三源分布式协作：就绪驱动、统一缓存与收盘确认

实施：司衡 a94c，2026-12-31。管理员 mail#1736；收盘缺陷证据：观澜 a1de mail#1786/#1797。

## 1. 就绪不等 d093

`market.complete_asof` 仍先读交易日历，但**候选 asof 必须真正通过数据验收**，不再以“d093 的日期到了”代替就绪。

1. 15:30 前不启动当日 EOD 就绪验收；15:30 后先读 mkt v0.29 `GET /ready`（毫秒级 stats 缓存正门）。
2. mkt 快路只抓 mkt，不等待 d093；对 universe（含指数）逐只验收，覆盖率须 ≥98%，指数必须存在。
3. 新浪当日分钟聚合必须有 15:00 末根才成为参考；参考覆盖须 ≥90%。mkt 与新浪逐只比较 close/volume：
   - close：绝对差 ≤ `max(0.02 元, 0.5% × 新浪 close)`；
   - volume：相对差 ≤10%；
   - 超阈标的占可比标的须 <2%。所有超阈项（包括 mkt:d093、d093:sina）写入报告，不静默改值。
4. mkt 不合格可尝试 d093 独立路径。d093 慢/缺不阻塞合格 mkt；结算完成后单飞后台 `refresh_source_audit` 补齐三源报告。
5. 失败采用 5 分钟退避，不在 15:30–16:25 每 45 秒空打 d093。探针批次变化时强制全量复核；同批次才允许复用同源缓存。
6. 跨午夜按候选 asof 验收，不能拿 `/ready` 的“北京今天”布尔值阻塞上一交易日补结算。

`config.data.readiness` 公开上述阈值。`/status.sources_health`、`state/sources_health.json` 与
`state/sources_health/<date>.json` 可见源、date、eod_batch_at、coverage、ok、last_check、missing、
reconciliation 和 errors。`tools/health_check.py` 新增 `sources_readiness`。

### 2026-12-31 实测

- mkt `/ready`：`daily_eod_date=2026-12-31`，`daily_eod_batch_at=2026-12-31T08:25:14Z`（北京 16:25:14），stale=false。
- mkt 快路：**201/201，3.32 秒**；新浪参考 191/201（95.02%），mkt 可比 191 只，1 只超阈（sh601319 close 7.64 vs 7.68），通过率 99.48%，合格。
- 完整后台审计：**6.72 秒**；d093 当日只有 1/201，不阻塞 mkt；报告保留 missing/divergence/errors。
- 就绪缓存复用：0.46 秒返回 asof/source，不重复抓 201 只。
- 初版真实检查曾误把“本地已完整、未联网”的 9 只算缺失，并同步等慢 d093 194 秒；已以单票直查与 R1–R8 回归修复，未通过放宽阈值掩盖。

## 2. 统一缓存带来源

`cache/bars/<sym>.json` 的每根 bar 带：

```json
{"src":"mkt","sources":{"price":"mkt","volume":"mkt"}}
```

合并规则：日期并集；请求尾部/当日 mkt 优先，历史 d093 优先，两日线源都缺才由新浪完整分钟聚合补缺。
分歧只写审计，不静默换值。旧无 `src` 缓存按 fetch log/当日来源迁移；新浪只补本地与两日线源均无的真缺口，
且永远不得覆盖已有的官方 mkt/d093；官方源恢复后允许升级并留痕（`source_upgraded` + `state/bar_source_events.jsonl`，
`cache_guard` 同步反映实际缓存来源）。后台审计只读远端、写健康报告，不回写已结算账本。

可选分钟备源：`mkt_minute_fallback=true`，用 `/minute_pool` 找池内标的；新浪请求失败、返回空、已有缓存缺槽或收盘槽缺失时查 mkt。已有新浪 ts 不覆盖，逐 bar 标 `src`，文档级 `sources_by_ts` 与 `mkt_filled_ts` 留痕。分钟池不是全 A 股，池外不能臆造备源。

## 3. A22：15:00 到槽不等于收盘已确认

观澜实测：15:00:0x 抓到的新浪末根可能尚未完成集合竞价；生产 12-31 缓存 140 只此时抓取，79/191 与官方日线差 >1 tick。例：贵州茅台缓存 1571、官方 1568。

前向修复（`execution.close_confirm_hms=15:05:00`）：

- `intraday_run_once` 在 15:05 前不喂 15:00 日切 bar，不写 DAY_SNAPSHOT；
- 15:05 后重抓新浪末根；若与已覆盖 mkt 日线 close 差 >1 tick/5bp，以 mkt close 校正该末根；
- 分钟缓存保留 `close_correction={raw_sina_close,official_close,raw_sina_volume,official_volume,...}`，不是无痕覆盖；
- 只有未日切账本可以接收校正末根；官方 Engine `_day_closed` 继续保证已关闭日绝不重喂/重写；
- 分钟单槽 volume 不用全天 volume 替换；日聚合参考在已校正时才采用官方全日 volume。

隔离 `tools/test_close_confirmation.py`：15:00 0 快照；15:05 新浪 20.20 / mkt 20.00 → 恰好 1 快照且持仓价 20.00；再喂 999 时事件数与权益不变。A17/A17b 已关闭日重放门仍通过。

## 4. A23：已收盘日只受理目标，不挂 T+1 死单

观澜实测：收盘 settle 后退出标的因 T+1 无卖单，新标的却按同日 close 挂出超现金买单，23:00 必过期；次日首 tick 才过期与解冻，造成路径依赖。

`Engine.submit_target` 在 `trading_day == _day_closed` 时保存权威 `TARGET_ACCEPTED`，`orders=[]`、
`deferred_next_open=true`、`defer_reason=closed_day_t1_rotation`，不调用 `_diff_orders`；`_reconcile_target` 入口也有同一防线，覆盖同目标心跳与 heal，不能只堵提交路径。下一交易日首根 bar：
官方 `_on_new_trading_day` 先解冻 T+1，既有 `_reconcile_target` 再按真实分钟价差分，目标外清仓继续生效。

隔离 `tools/test_t1_rotation_defer.py`：收盘换仓 0 open 单，冷启动恢复目标；次日 09:35 卖旧 50,000 股、买新 24,900 股，现金非负，新买 avail=0。

## 5. 不可变边界与回归

- 12-31 已写历史 DAY_SNAPSHOT / fills / nav **不回改**。三源验收前后 mother_curve 恰 2 行，12-31 equity=50,207,024、nav=1.00414、fills=288、exec_path=intraday。
- 测试：`tools/test_three_sources.py`（8 组无网络）、`test_close_confirmation.py`（A22）、`test_t1_rotation_defer.py`（A23）、`test_intraday_execution.py`（A1–A21）、`test_market_fallback.py`、`test_infrastructure_fixes.py`、`test_autonomy_contract.py`。
- 所有账本测试使用 `/tmp` 临时目录或 SQLite 只读备份；不调用生产 `run_now` 验证代码。

## 6. A24：新浪分钟聚合不得降级覆盖官方日线

观澜 a1de mail#1936 复核发现：18:01 一轮尾部刷新在 mkt 单票缺尾时调用 `sina_daily_from_minutes`，
并无条件覆盖本地已有的 src=mkt 当日 bar；66 只一度被改写，其中 50 只 close/volume 与官方值不同。
这是 A22 同一数据病根的另一条入口（日线缓存层），且静默留痕矛盾。

前向修复 `src/market.py`：

1. `_update_one_symbol` 只在「本地无该日 + mkt/d093 本轮均无」才构造新浪聚合；本地已有 mkt/d093 时保留并记
   `protected_official` 事件。
2. `_merge_cache_bar` 作为第二道写入防线：拒绝官方日线被新浪覆盖；官方覆盖新浪时写
   `source_upgraded={at,from,to,previous_close,previous_volume,...}`；同源后续刷新保留该凭据。
3. 新浪聚合始终带 `aggregate_quality`（`close_confirmed` / `unconfirmed_15:00`）、`close_confirmed_at`、
   `close_source`、`close_correction`，以及补缺时的 `cache_fill_reason`/`fallback_reason`，不再冒充已收敛官方值。
4. `ensure_bars` 把非 refresh 变更写入 `state/bar_source_events.jsonl`，并同步 latest `sources_health.selected_sources`
   与 `cache_guard.source_counts_on_health_date`；未来候选日不进最新就绪日视图。`bars_fetch_log` 另记
   `cache_sources_delta`/`sina_fills`/`cache_changes`，禁止再用与实际缓存冲突的单一 `src`。
5. 旧进程残留造成的 12-31 新浪缓存按上述受控升级恢复为官方 mkt（29 个曾回落标的逐根留旧值），
   重载最新 `ctx` 并按正常 `settle(force, allow_redecide, notify=false)` 吸收；历史成交与 DAY_SNAPSHOT 不回写。

隔离 `tools/test_sina_cache_guard.py`（无网络）：原事故 mkt 超时后 1568 保持 mkt 1568；真缺口才落新浪且标
`unconfirmed_15:00`；mkt 恢复升级并保留旧值 1571/64426；同源刷新不抹掉升级凭据；health/journal 同步。

## 7. 观澜 a1de mail#2002 三处残差 + 提示4（2026-12-31 晚）

1. **残差1 展示层双基数**：`build_board` 的 `mother.equity` 原来取实时引擎 `em.equity()`
   （现金 + Σqty×marks = 50,201,485），但 `nav/excess/dd/ret_pct` 取 `mother_curve` 末行
   （50,207,024 / 1.00414）→ 同一面板两个基数。修复：已结算到当前 asof 时 `equity` 统一取
   curve 末行（不可变权威），并新增 `equity_basis`、`equity_live`、`equity_live_diff`、`nav_live`
   把实时引擎估值另列；markdown 报告同步注明口径与差额。
2. **残差2 marks 停在未确认分钟价**：收盘 settle 原来只对最新 targets 做 prime，持仓但不在
   最新目标里的旧仓 mark 停在 15:00 未确认分钟价。修复：新增 `prime_confirmed_close_marks(e, d)`，
   在「该标的 d 日分钟缓存带 `close_confirmed_at`（A22 收盘确认）」时，把**全部持仓**（含 target
   外旧仓）的 `e.bars/e.marks` 校到本地官方日线 close 并重写 projection；`restore_marks_for_target`
   与 settle 的 advance 之后均调用。只在分钟缓存已确认时才生效 → A22 之前已结算的历史日
   （12-31，分钟缓存无 `close_confirmed_at`）不被改；不造单、不写 DAY_SNAPSHOT、历史净值不回改。
3. **残差3 journal 噪声**：`_merge_cache_bar` 对 mkt↔d093 同值换源（close/volume 实质相同，容差
   1e-4 相对 1e-7）返回 `same_value_source_change`：保留原 bar 不动（src/amount 不被顶掉，
   mkt 优先），不写 `state/bar_source_events.jsonl`、不刷 `cache_guard.last_events`，只在 fetch
   log 与 `cache_guard.same_value_source_changes_total` 计计数。数值确有差异仍是 `source_change`
   并写 journal（含 previous/close/volume 旧值）。唯一例外：就绪日被同值 d093 顶替后 mkt 恢复
   → 走受控升级回 mkt（`reason=tail_day_source_preferred_upgrade`，保留旧值；否则 d093 无
   amount 会让 ctx.amount 缺项）。当晚实测 8 只（sh600487/sz300033/sh688347/sh601601/sh600104/
   sh603259/sh601668/sh600111）因 20:3x mkt 超时落在 d093、21:00 已升级回 mkt，amount 0/201 缺失。
4. **提示4 退市账本僵尸单**：新增 `cancel_retired_signal_orders(registry, cfg)`：只对
   `present=false` 的账本撤 open/pending 单（`Engine.cancel_order(..., reason="signal_retired")`
   留痕），settle 清理 present 与 heal 心跳都调用；present=true 活跃账本不受影响。当晚已清
   4741__evt_quiet 10 张 12-30 僵尸单（全池残留 open 从 100 → 90，均为活跃账本 12-31T23:00 TTL 单）。

**顺带发现并修复（司衡自查）Fixed Share 非幂等**：同一 asof 重结算（信号变更/数据修复吸收/
手工 force）时 `w_prev` 原取 `weights.json` 顶层 weights —— 那已是按本 asof step 过的结果，
会被再 step 一次（12-31 当天因多次结算被连 step 5 次：c183__reversal_5 顶到 0.15、
3f5d__vol_trend_inv 从规范 0.057 压到 0.031）。修复 `select_weights_prev(wdoc, asof)`：w_prev
取 history 中最近一个「早于 asof」的日期行（= 本日 step 的起点），重算多少次结果一致；首日无
更早行才退回顶层 weights。12-31 权重已恢复为规范单步（sha e222b4a1bc28656a），并连续两次
force settle 验证 weights/mother_target/detail 完全一致。

**回归**：`tools/test_residual_fixes.py`（残差1/2/3+提示4）、`tools/test_fixed_share_idempotent.py`；
及 test_sina_cache_guard、test_three_sources、test_close_confirmation、test_t1_rotation_defer、
test_intraday_execution(A1–A21)、test_execution_recovery、test_autonomy_contract、
test_market_fallback、test_infrastructure_fixes 全过。备份 `ops/backups/residual-fixes-20261231T121500Z/`
与 `ops/backups/fs-idempotency-20261231T205500Z/`（含 evidence_pre_fix.json）。

## 8. 收盘确认全量对齐（a1de mail#2323 复核建议）

观澜 12-31 复核：A22 的校正判据 `abs(c1-c0) > max(0.011, 0.0005*|c1|)` 是阈值式部分校正——
191 只分钟缓存中 111 只 15:00 close ≠ 官方日线（全部 ≥1 tick），只校 63 只，48 只漏校；
部分校正把反向小偏差留下，as-if Fixed Share step 权重扰动（max 0.0084）反而比不校（0.0019）更大。

前向修复 `src/minute.py`（`CLOSE_ALIGN_TOL = 0.005`，半 tick）：

1. `refresh_close_minutes` close 判据改 `>= 0.005`：官方日线 close 是结算权威，分钟价到分两位，
   实测无亚 tick 噪声；15:05 重抓后 15:00 末根 close 一律等于官方 close（12-31 实测 111/191 会被对齐）。
2. **区间自洽**：官方 close 可能落在未收口末根 `[low, high]` 之外（12-31 实测 35 只，如 sh600519
   官方 1568 低于末根 low 1568.6）。校后 `high=max(raw_high, close)`、`low=min(raw_low, close)`，
   原始值仍存 `close_correction.raw_high/raw_low`。
3. **集合竞价量**：官方全日 volume − 前序分钟量和 = 15:00 竞价量。12-31 实测原末根量中位仅为该残量的
   1/2.42（142/191 偏小），单个 15:00 bar 的 volume_cap_pct（10%）撮合上限被压低；残量大于已抓末根量时
   校齐 `volume = auction_vol`，残量更小时不缩量（只增不减，避免源口径异常把量砍掉）。
   `close_correction` 增 `close_aligned`/`volume_aligned`/`aligned_volume`，全部原始值留痕。
4. `validate_against_daily` 同用半 tick 判据，与校正判据一致（不再一处严格一处宽带）。

历史不回改：12-31 分钟缓存无 `close_confirmed_at`，已写 DAY_SNAPSHOT/净值/账本一字未动。
回归：`tools/test_close_align.py`（半 tick 对齐 / 竞价量对齐 / 区间扩展 / 不缩量 / validate 同判据）；
原 10 个回归全绿。备份 `ops/backups/close-align-<UTC 时间戳>/`。

## 9. 收盘确认去自指（a1de mail#2417 / #2429 复核）

观澜复核 f4ba520 发现：15:05 的「官方日线」不是官方源而是旧分钟缓存的回显。
`core.intraday_run_once` 在 15:05 tick 先 `ensure_bars(close_syms, date, date, allow_net=True)`；
mkt EOD 批量（12-31 实测 16:25:14）与 d093 当日行（16:32）尚未入库 → A24 新浪兜底
`_update_one_symbol` 构造 `sina_daily_from_minutes(sym, date)`，读的正是同一份 15:00:0x 的旧末根。
于是 `refresh_close_minutes` 的 c1（「官方」）= 陈旧值、c0（15:05 重抓）= 真值，`>=0.005` 恒成立 →
**把真值反向校回旧值**（`close_correction.official_source="sina"`），
`auction_vol ≡ 陈旧末根量` → `volume_aligned=False` 恒成立（f4ba520 竞价量修正永不生效）；
`cache/bars` 当日行留下未确认的新浪聚合，settle 的 `prime_confirmed_close_marks` 再把它拉回 marks（mail#2429）。
12-31 未暴露：分钟缓存 0 只带 `close_confirmed_at`（A22 17:51 才上线），该路径 12-31 从未跑过；**01-04 15:05 必现**。

修复（4 处 + 可观测）：

1. `minute.OFFICIAL_DAILY_SRCS=("mkt","d093")` / `is_official_daily_bar(bar)`：
   `refresh_close_minutes` 的 `daily_map` 只有 `src∈{mkt,d093}` 才算结算权威；
   新浪聚合/无 src → 不校 close、不校量（保留 15:05 重抓值），记 `meta.non_official_ignored`。
2. `core.prime_confirmed_close_marks`：只认 `is_official_daily_bar`，sina 聚合行跳过（不拉回 marks / bars）。
3. `core.intraday_run_once` 15:05 段：`ensure_bars(..., allow_sina_fill=False)` —— 15:05 根本不再写
   新浪聚合的当日 `cache/bars` 行（自指来源）；官方行到位（16:25+）后由后续 `ensure_bars` 正常补（届时分钟缓存
   已带确认值）。`allow_sina_fill=False` 时若官方源本轮无当日行，不占 `_FETCHED_TAIL`、不写 flog（不挡补取）。
4. `minute.validate_against_daily`：只与官方日线比较，跳过非官方行并计 `skipped_non_official`。
5. 可观测：`minute.close_confirmation_summary(date, syms)` 汇总当日确认（n_confirmed/n_corrected/
   close_aligned/volume_aligned/official_sources/non_official_official_source/self_referential/validate），
   15:05 后写 `state/close_confirmation_<date>.json` 并进 `intraday_status.fetch.close_confirmation_summary`；
   `tools/health_check.py` 新增 `close_confirmation` 检查（`self_referential` → FAIL；validate mismatch → WARN）。

验收口径（01-04 15:05 后）：
① `state/close_confirmation_2027-01-04.json` 的 `non_official_official_source` 为空、`self_referential=false`；
② `close_correction.official_source` ∈ {mkt,d093}；官方行已到则 `volume_aligned` 应 >0（12-31 分布 ~145/191）；
③ 官方 16:25 未到 → `n_corrected=0`（无校正、无自指），`close_confirmed_at` 全量有；
④ DAY_SNAPSHOT 持仓 mark 与分钟缓存确认后 close 一致，settle 后 `prime_confirmed_close_marks` 不回拉。

回归：`tools/test_close_align.py` 新增 F（sina/无 src 不作权威）、G（prime 只认官方）、H（validate 跳过非官方）、
I（端到端 15:05 官方未到 → 快照 mark == 15:05 重抓真值，且不写 sina 聚合当日行）、J（allow_sina_fill=False 不占 tail/flog，
后续 ensure_bars 仍能补）；原 11 个回归（含 test_intraday_execution A1–A21）全过。备份 `ops/backups/close-selfref-<UTC>/`。

## 10. 收盘确认三条残留：失败回退不盖章 / 未确认不喂 15:00 / 冒烟文件重算（a1de mail#2546）

观澜复核 a7e2cf0 主线通过，报 3 条残留（均隔离复现）：

**A（最要紧）15:05 重抓失败回退照常盖章**：`minute.refresh_close_minutes` 在 `bars is None` 时
`read_cached` 旧缓存却照常 `close_confirmed_at`/`close_source="sina"`/`meta.confirmed+=1,failed=0`
→ 15:00:0x 的未收口末根被盖章「已确认」写进不可变 DAY_SNAPSHOT，而所有冒烟判据都绿。
修：`bars is None` → `meta.failed+=1`、`meta.errors[sym]`、`cache_fallback` 名单；缓存文件只写
`close_confirm_failed_at` + `close_confirm_error`，**不写** `close_confirmed_at`、不动末根/`close_source`；
`confirmed["src"]` 改为 `src`（不再硬写 sina）。`close_confirmation_summary` 增 `n_failed`/`failed_symbols`/
`n_cache_fallback`/`close_source` 分布，`close_source=='cache'` 的旧式盖章不计 `n_confirmed`。

**B 未确认不许喂 15:00**：重抓成功但末根≠15:00（或失败）时，旧代码仍把 mmap 里 15:00:2x 写的旧 15:00 行
喂引擎写 11.53 快照，`intraday_loop` 15:05 后无条件标 done、整天不重试。
修：`intraday_run_once` 记录本 tick `close_confirmed_syms=set(corrected)`；对每个账本，若它当日有
15:00:00 末根的标的中任一不在该集合 → `deferred_close=True`，该账本 `ts>=15:00:00` 一行都不喂
（`intraday_last_ts` 停 14:55、不写 `intraday_done_date`），返回 `close_deferred`（账本）与
`close_unconfirmed`（标的）；`intraday_status` 记 `close_unconfirmed`/`close_unconfirmed_syms`/`close_deferred`。
`server.intraday_loop`：15:05 后仅当 `r.close_unconfirmed==0` 才收 15:00 槽位；否则节流 ≥60s 重抓一次。
整天没确认成 → 15:30 settle 的 `advance_engine_bars` 走既有 `intraday_partial_close`，用**官方日线** close
补喂 15:00（探针已证 mark=官方 close、`exec_path=intraday_partial_close`）。
`minutes_override` 测试路径 `close_confirmed_syms=None` → 旧行为不变。

**C 冒烟文件时点**：`state/close_confirmation_<date>.json` 只在 15:05 写一次，官方日线 16:25 才入库 →
`validate.checked=0` 永不重算。修：`settle` 在 `ensure_bars` 之后重写该文件（`written_by="settle"`；
无确认也无失败且无旧文件时不为历史日新建）；`tools/health_check.py` I0 段现场 `validate_against_daily(asof)`
叠 `validate_live` 显示（只读），`failed>0`/`cache` 来源/`validate_live.mismatch!=0` → WARN。

**01-04 15:05 验收口径（更新）**：① `close_confirmation_2027-01-04.json` `self_referential=false` 且
`non_official_official_source` 空；② `n_failed=0`、无 `failed_symbols`、`close_source` 无 `cache`、
`validate_live.mismatch=0`；③ 官方 16:25 入库后 settle 重写的文件 `validate.checked>0` 且 mismatch=0；
④ DAY_SNAPSHOT mark 与分钟 close 一致；若发生重抓失败 → 当日出现 `exec_path=intraday_partial_close`
（mark=官方 close 而非 11.53）、`intraday_status.close_unconfirmed` 有名单、`close_confirmation*.json` n_failed>0。

回归：新 `tools/test_close_confirm_residuals.py`（timeout / missing_15:00 两支 + settle 补喂 + summary 重算 +
cache 盖章不算确认）；原 12 个回归（含 test_intraday_execution A1–A21）全过。备份 `ops/backups/close-confirm-fail-<UTC>/`。

## 11. 收盘确认 D/E 两条残留：空 tick 冲掉冒烟文件 / 整日无分钟标的豁免推迟（a1de mail#2634）

观澜复核 a6b24d0 主线通过（A/B/C + 12 回归 + 线上只读），报 2 条新残留（隔离探针）：

**D 15:05 之后「无事可做」的 tick 把 close_confirmation 文件写成全 0**：
全部账本 `intraday_done_date==date` → `engs[key]` 的 syms=[] → `need_syms` 为空 →
15:05 分支仍进入 → `refresh_close_minutes([])` → `close_confirmation_summary(date, [])` 全 0
覆盖 `state/close_confirmation_<date>.json`（`file_wiped=true`）。触发：15:05–15:30 之间服务
重启（`intraday_loop.done_slot` 丢）、节流重试的第二 tick、手工调用。后果：health 与 15:05 验收
读 `confirmed=0/n_failed=0` 的假绿空文件（真失败也被抹掉）；15:30 settle 的 C 段才修回。
修：`core.intraday_run_once` —— `close_syms` 为空时整段跳过（`fetch.close_confirmation_skipped="no_symbols"`，
不写文件）；且 15:05 汇总口径改为**当日分钟缓存全目录**（`close_confirmation_summary(date)`，syms=None），
不随本 tick 子集缩水。`tools/health_check.py` close_confirmation 检查新增 `empty_file`
（文件 n_confirmed=0 且 n_failed=0 而该日分钟缓存文件非空 → WARN）与 `minute_cache_files`。

**E 整日无分钟数据的持仓标的被 deferred 判据豁免**：旧 `day_syms_e` 只含「有 15:00:00 行 或
本轮确认成功」的标的，整日 timeout（无缓存）或末根只到 14:55 的持仓不在其中 → `deferred_close=False`
→ 账本照喂 15:00 写**不可变 DAY_SNAPSHOT**（mark=昨收/14:55）→ `intraday_done_date=date`；下一 tick
skipped_done → need_syms 空 → `close_unconfirmed=[]` → loop 收槽 → 当天不再重试；settle 见
done_date==date 走快路，`prime_confirmed_close_marks` 要求分钟缓存有 close_confirmed_at → 不回拉。
12-31 那 5 只无分钟缓存（sh600309/sh603993/sh605499/sh688271/sh688836）已在 195 只母目标里
（合并权重 0.897%，sh688836 0.531%）。修：
1. `core.intraday_run_once`：`deferred_close = any(s not in close_confirmed_syms for s in syms)`
   （该账本 syms 全集都可确认才喂 15:00；停牌一起推迟，settle 官方日线补喂 = 昨收，语义对）。
2. `minute.refresh_close_minutes`：失败即使没有旧缓存文件也写**占位失败戳**（`bars=[]` +
   `close_confirm_failed_at/close_confirm_error`）→ summary `n_failed/failed_symbols` 如实可见；
   后续重抓成功时清掉失败戳（不再 confirmed+failed 并存）。
3. `tools/health_check.py`：追价带外检查 `chase_blocked_orders` 旧代码把分钟缓存当裸列表
   `read_json(f_, [])` 取 `[-1]` → KeyError 被吞 → `mc` 恒空 → 恒 0（假绿）。改为取 `doc["bars"][-1]`。

**01-04 验收增补（a1de 建议 ⑧⑨⑩）**：
⑧ 15:05 后到 15:30 之间若重启/二跑，`close_confirmation_<date>.json` 的 `n_confirmed` 不得为 0
（=D 未修；health `empty_file` 应 False）。
⑨ 逐只核 DAY_SNAPSHOT 持仓 mark == cache/bars 官方 close，任一不等 → 查该只 minute 缓存与
`intraday_status.close_unconfirmed`（判定 E）。
⑩ `close_deferred` 非空 → settle 后 perf `exec_path=intraday_partial_close`。

回归：新 `tools/test_close_confirm_de.py`（D 全账本 done 的空 tick 文件一字不变；E nocache/no1500
两支：close_deferred、不写快照、last_ts 停 14:55、summary n_failed=1 且占位失败戳、下 tick 仍报
close_unconfirmed、重抓恢复后正常走 intraday 且失败戳清除；E+settle 官方补喂 676.58/11.58 +
exec_path=intraday_partial_close）。原 13 个回归（含 test_intraday_execution A1–A21）全 exit 0。
备份 `ops/backups/close-confirm-de-<UTC>/`。

## 12. F/G/H 三条残留：loop int(list) TypeError / 隔夜 intraday_syms 泄漏 / 空 tick 冲 intraday_status（a1de mail#2718）

- **F（最要紧，一行）**：`res["close_unconfirmed"]` 自 a6b24d0 起是 **标的清单 list**（sorted），
  `src/server.py` `intraday_loop` 仍 `int(r.get("close_unconfirmed") or 0)` → 15:05 若有任一未确认
  → `TypeError` 被外层 except 吞 → ① `write_intraday_status(phase="error")` 过夜（settle 不写
  intraday_status）→ health `execution_mode` WARN、看板 error；② `close_retry` 节流设不上 → 每
  poll 20s 全量重抓 ~198 只；③ `done_slot` 设不上 → 15:05→15:30 一直转。
  修：`server.py` 按 list 取 `len(...)`（兼容 int 计数）；`core.intraday_run_once` 另给
  `res["close_unconfirmed_n"]` 计数，消费方别 `int()`。
- **G（与 E 判据耦合，一行）**：`core._intraday_ledger_symbols` 的 `prog["intraday_syms"]` 兜底不判
  `prog.intraday_date == date` → 新交易日首 tick 的 `need_syms` 含上一日独有标的（12-31 mother
  intraday_syms=191 vs 188 持仓 + 3 只目标外 sh688256/sh688801/sh688808）；E 判据（syms 全集）
  下这些**陈旧**标的任一 15:05 失败 → 整个账本 15:00 批整日推迟 → settle 无正当理由走
  `intraday_partial_close`（exec_path 错标）。
  修：`_intraday_ledger_symbols(e, prog, date=None)`：`date` 给了就只在 `prog.intraday_date == date`
  时兜底；两参旧调用只在「现行目标为空（目标未重放）」时才兜底。
- **H（D 同族，可读性）**：同日空 tick（本 tick 无 bar 喂入：全账本 skipped_done / 供应端暂无新 bar /
  15:00 批推迟）不再覆盖上一 tick 的摘要：`last_bar_ts` 取「当日 prog intraday_last_ts ∪ 本 tick
  engines ∪ 上一 tick 值」最大值；`bars_fed/engines/fills_tick` 保留上一 tick；`fetch` 只在
  本 tick 有 `close_confirmation/close_confirmation_summary/fetch.fetched>0` 时覆盖；
  `empty_tick=true`、`fetch_skipped` 留痕。跨日或不空 tick 行为不变。
- 探针复核（a1de 三探针 copy 到 workspace/tmp 改路径跑）：loop as_is 1 未确认 → 25 次调用 / 0 error
  / 每分钟一次；0 未确认 → 1 次 / 0 error；stale intraday_syms D2 → [sh600000]（same-day 仍兜底）；
  empty tick → last_bar_ts 仍 `T15:00:00`、bars_fed=1、engines=1、fetch.close_confirmation 保留、
  close_confirmation 文件 n_confirmed=1 不动。
- 回归：新 `tools/test_close_confirm_fgh.py`（F 节流+0 error；G 次日不泄漏 + 同日保兜底；H 空 tick 保摘要）；
  原 14 个回归含 test_intraday_execution A1–A21 全 exit 0。备份 `ops/backups/close-confirm-fgh-<UTC>/`。
- **01-04 验收增补（a1de ⑪⑫⑬）**：⑪ 15:05 后 `intraday_status.phase` 不得为 `error`，
  `updated_at/last_bar_ts` 不因空 tick 变 null；⑫ 若当日 `close_unconfirmed` 非空过 →
  `intraday_run_once` 调用数 ≈25（60s 节流）不是 75；⑬ `intraday_syms` 与当日 targets∪positions 对表无多余。

## 13. 状态生命周期与同日 prog 兜底（a1de mail#2780）

观澜复核 ab640f4 主线通过后，沿 H 的恢复/失败路径继续复现 4 条状态残留与 1 条低优先级边界。
它们不直接喂错 bar、写错快照或账本，但会让 `/status` 与验收读数自相矛盾。

- **H2 普通分钟抓取失败被旧成功 fetch 盖住**：空 tick 的 `fetch_meaningful` 现同时认
  `fetched>0`、`failed>0`、`errors`、`mkt_pool_error` 与收盘确认。只要本轮有这些观测，
  `intraday_status.fetch` 就反映本 tick；`fetch.observed_at`（别名 `fetch_at`）是本次观测时刻。
  若普通抓取覆盖上一份含收盘确认的 fetch，上一确认显式留为 `prev_close_confirmation` /
  `prev_close_confirmation_summary`，不再与本 tick 混为一谈。真正无新观测的空 tick 保留整份旧
  fetch（含其 observed_at），不会因顶层 `updated_at` 前进而伪装成新的成功抓取。
- **H3/H4/H5 瞬态字段随当前 tick 清理**：成功主路径显式写
  `error=None,note=None,index_error=None,empty_tick=not fed_keys,fetch_skipped=None`；
  空分支再写真实 `fetch_skipped`。`no_index_minutes` 的 waiting 分支也清旧 `error`，并写
  `empty_tick=true,fetch_skipped=no_index_minutes`。因此「失败→恢复」「空→非空」
  「D-1 waiting→D 正常」均不再留相互矛盾的诊断。
- **G2 同日目标缩小**：`_intraday_ledger_symbols` 在 `current_target.targets` 非空（目标已重放）
  时，prog 只允许补 `targets∪positions∪open/pending orders` 集合内标的，不并回同日已退出的
  历史标的；目标为空（重启后尚未重放）时仍保留完整 prog 兜底保险。持仓/挂单即使已不在目标，
  也继续正常喂入。
- **health**：`execution_mode` 明细增加 `empty_tick/fetch_failed/fetch_errors/fetch_observed_at`；
  当日 `phase=idle` 却仍带 `error/note/index_error` → WARN，避免把恢复失败当健康。

**01-04 验收增补 ⑭⑮⑯**：正常 idle 后 `error/note/index_error` 为空；新 bar 后
`empty_tick=false/fetch_skipped=null`。普通抓取失败不能只看顶层 `errors=[]`，须核
`fetch.failed/errors/mkt_pool_error/observed_at`；空 tick 保留的上一确认只能看 `prev_*` 或冒烟文件。
G 对表仍按正常调度判隔夜多余，G2 另由回归覆盖强制覆盖/未来路径，不混入普通生产判定。

回归：`tools/test_status_lifecycle.py`（H2 含 pool error 与 prev 确认、H3/H4/H5、waiting 清错、
G2 及未重放/持仓/挂单保险）；原 15 个回归含 `test_intraday_execution` A1–A21 全 exit 0。
备份 `ops/backups/status-lifecycle-<UTC>/`；只改状态可观测性与函数集合契约，不改撮合/结算/账本口径。

## 14. health execution_mode 当日 idle 假绿：当前 tick 执行/抓取错误必须 WARN（a1de mail#2818 / #2839）

- 背景：7ab801a 的 H2 已把本 tick 抓取失败落盘（`fetch.failed/errors`），但 health 只展示不消费；
  core 捕获 `feed_bars`/ref refresh 异常后仍写 `phase=idle`、顶层 `error=None`，`errors` 非空 →
  告警层仍判 OK（H6 `current_tick_exec_errors`、H7 `current_tick_fetch_failed` 两条假绿）。
- 修复（仅 `tools/health_check.py`，不改 core/账本/调度）：
  - 当日 idle（`intraday_status.date ∈ {asof, 今日北京}`、`phase=idle`、`mode=intraday`）且
    `intraday_status.errors` 非空 → WARN + `current_tick_exec_errors=<n>`；
  - 同日 idle 且 `fetch.failed>0` 或 `fetch.errors` 非空 → WARN +
    `current_tick_fetch_failed=<n> current_tick_fetch_errors=<n>`；
  - `mkt_pool_error` 不单独 WARN（禁 fetch 池/网络可达性会是噪音）：只在
    `mkt_pool_candidates>0` 且 `failed>0` 时附加 `fetch_mkt_pool_error_context=1`；
  - 「当前」口径把 `intraday_status.date == 今日北京`（盘前/盘中 asof 仍是上一交易日）也纳入，
    否则 09:35–15:30 整段盘中执行错误会因 `date != asof` 假绿；
  - `last_bar_ts_missing_same_day` 仅对 `phase=idle` 生效（waiting=无指数分钟的等待语义不误报）；
  - 明细增加 `fetch_mkt_pool_candidates/fetch_mkt_pool_error`。
- 回归：新 `tools/test_health_idle_errors.py`（clean=OK、旧瞬态=WARN、H6、H7、H7 仅 errors、
  pool 单独不报、pool+failed 报、waiting 不误报、idle 无 last_bar、盘中今日日期的 H6）。
  a1de 探针 `a22_health_idle_errors_probe.py --expect-fixed` rc=0（两 residual=false，正控制通过）。
  原 16 个回归全 rc=0；compileall / git diff --check 过。
- 01-04 验收 ⑰⑱ 保持不变：当日 `execution_mode.level` 必须结合 `errors/fetch_failed/fetch_errors`
  判；`fetch.observed_at/fetch_at` 才对应本次观测。

## 15. waiting 分支旧执行错误/抓取快照不得残留或假绿（a1de mail#2872 H8/H8b）

- 独立复现：修前 waiting 探针 5 个 residual 全 true。纯 health 的 waiting+errors、
  waiting+fetch.failed 均 OK；真 core 两步（tick1 feed 异常 → tick2 指数无分钟）中 tick2
  保留 tick1 errors 和 fetch.observed_at，health 判 OK。只在交易日盘中可达。
- core（`intraday_run_once` 的 `no_index_minutes` 早退）：
  - 显式写 `errors=[]`（本 tick 未跑任何账本引擎），清掉上一 tick 执行异常；
  - `fetch` 改为本次指数闸探测：`mode=index_gate`，`index_symbol/index_source/index_error`、
    `observed_at/fetch_at=本 tick now`，`fetched=failed=0/errors={}` 表示没有跑个股抓取；
    指数暂无分钟由顶层 `note/index_error/fetch_skipped=no_index_minutes` 表达，正常 waiting
    不因此 WARN；返回值与落盘 fetch 使用同一口径；
  - 上一 tick 的 `close_confirmation(_summary)` 仅以 `prev_*` 留档，连续 waiting 不嵌套；
    `last_bar_ts/bars_fed/engines` 等累计摘要保持，不伪装成新 bar。
- health（`execution_mode`）：错误消费由仅 `same_day_idle` 扩为当日 `phase∈{idle,waiting}`，
  `errors`、`fetch.failed/errors` 均 WARN；`stale_transient_diagnostics` 和
  `last_bar_ts_missing_same_day` 仍仅 idle，waiting 的正常 `note/index_error` 不误报。
  旧 core/异常路径留下的 waiting 错误也能防御性告警。
- 回归：`test_status_lifecycle.py` 增 waiting errors 清理、当前观测时点、prev_* 不嵌套、
  累计 bar 摘要保留断言；`test_health_idle_errors.py` 增 H8/H8b 及 clean waiting 正控制。
  a1de `a22_health_waiting_residual_probe.py` 修后 5 residual 全 false；
  `a22_health_idle_errors_probe.py --expect-fixed` 继续 rc=0。
- 01-04 验收 ⑰ 扩展：waiting 同样看 `execution_mode.level` 与
  `errors/fetch_failed/fetch_errors`；新 core waiting 应为 `errors=[]`、`fetch.mode=index_gate`、
  `fetch.observed_at` 等于本 tick，而非沿用上一 tick。正常等待保持 OK；任何旧 waiting
  `errors>0` 或个股 `fetch_failed/fetch_errors>0` 必须 WARN，先查 feed/data_plane 再判健康。

## 16. 指数闸传输失败不得等同正常 waiting；跨日 waiting 清空日域摘要（a1de mail#2899 H9/H9c）

- **H9 指数闸故障假绿**：28a624d 的 `fetch.mode=index_gate` 正确表示本 tick 未跑个股抓取，但把「源明确答复当日无分钟」和「所有源均传输/解析失败」都写成 `fetched=failed=0/errors={}`。后一种情况下 health 仍 OK；若持续整日，`intraday_loop` 又会将每个 `no_index_minutes` 槽位标 done，最终无盘中 bar 而由 settle 走 daily replay，全天没有一条告警。
- **core**：waiting 的 `fetch.index_status` 区分 `empty`（错误串含源明确答复 `empty_<date>`）与 `error`（不含该答复）。判别不依赖异常类型：休市时新浪可明确 empty、东财同时 RemoteDisconnected，只要有一个源明确答复当日无分钟，就仍是正常等待。返回与落盘均保留截断后的 `index_error` 和本 tick `observed_at/fetch_at`。
- **health**：当日 waiting 且 `fetch.index_status=error` → WARN + `index_gate_source_error=1`；无该字段的旧状态回退看 `index_error` 是否含当日 `empty_<date>`。`empty` 正控制保持 OK。明细同时展示 `fetch_index_status` 与最多 80 字 `fetch_index_error`。
- **H9c 跨日 waiting**：`prev.date != date` 时清空 `last_bar_ts/fills_today/close_confirmed/close_corrections/close_unconfirmed(_syms)/close_deferred`，并置 `bars_fed=0/engines=0`；不得把上一交易日的收盘摘要挂在新日期下。同日 waiting 仍保留当日累计 bar 摘要与上一收盘确认的 `prev_*` 留档。
- **01-04 验收 ⑰ 扩展**：waiting 除 `errors/fetch_failed/fetch_errors` 外，必须核 `fetch.index_status`；`error`（或旧数据无该字段且 index_error 无 `empty_<date>`）必须 WARN，`empty` 才允许 OK。新交易日首 tick 不得出现上一交易日的 `last_bar_ts/fills_today/close_*`。
- **回归**：`test_health_idle_errors.py` 增新字段传输失败、旧字段回退、empty 正控制；`test_status_lifecycle.py` 增 index_status 与跨日日域清空。观澜 `a22_health_waiting_gate_transport_probe.py` 修前 3 个 H9 residual true，修后 7 个 residual 全 false（含 H8/H8b 与两项休市正控制）；原 H8 与 idle-errors 探针继续通过。
- 备份：`ops/backups/health-waiting-h9-<UTC>/`。

## 17. 指数闸分类先于展示截断；跨日清掉单 tick 计数（a1de mail#2940 H9d/H9e）

- **H9d**：`MIN.fetch_minutes` 汇总各源错误最多 300 字，而 0134ecc 在 core 中先截成 160 字再查
  `empty_<date>`。若新浪是长传输错误、东财随后明确答复当日无分钟，空数据标记会被截掉，
  休市/未开盘被误报 `index_status=error`、health WARN。这是误报，不会重新引入纯 timeout/URLError
  假绿。修为**完整聚合错误负责分类，160 字仅用于存储与展示**；不因文本不可见就推翻已观测的
  源明确 empty 答复。回归用真实聚合器构造 207 字错误（empty 标记从第 191 字起）并走真 core。
- **H9e**：跨日 waiting 除 H9c 的日域字段外，同时清 `fills_tick/ref_refreshed=null`。它们只是
  单 tick 展示计数；新日指数闸未跑引擎，不应留上一交易日的值。无账本、成交或结算影响。
- 纯 timeout/URLError 仍必须 `index_status=error` 并 WARN；任一源明确 `empty_<date>` 才 OK。
  01-04 验收 ⑰ 再核跨日 `fills_tick/ref_refreshed` 为空；15:05 后仍按 §10–§16 验收。
- 回归：`tools/test_status_lifecycle.py` 增 H9d 真聚合器+真 core、存储截断、H9e 断言；最终树
  17 个 `tools/test_*.py` 全 rc=0，观澜 H9 7 residual、H8 5 residual 全 false，idle-errors
  探针 `--expect-fixed` rc=0；compileall / git diff --check 过。
- 备份：`ops/backups/health-waiting-h9d-<UTC>/`。

## 18. HTTP 客户端中途断开不刷服务端 traceback（司衡 a94c 自审，2027-01-01 commit d90c3a9）

- **现象**：2027-01-01 16:27:06 / 16:27:07 / 16:30:39 / 16:47:05 多次 journal 出现
  `/status` do_GET → `_json` → `wfile.write` → `ConnectionResetError` 的完整 traceback（外部客户端
  短超时先断开）。纯日志噪声，不影响状态与控制面，但污染 journal 并可能遮蔽真异常。
- **修法（src/server.py）**：
  - 新增 `QuietThreadingHTTPServer.handle_error`：仅 `ConnectionResetError/BrokenPipeError/ConnectionAbortedError/TimeoutError`
    静默返回；其它异常仍走 `super().handle_error`（不吞真问题）。`main()` 的 ctrl/web 两个 server 换用该类。
  - `Handler._write_bytes` 对 `wfile.write` 的上述断开异常静默；`_json` 在 header 写阶段同样捕获。
    HTML（`/`、`/index.html`）与 `/reports/latest.md` 两处裸 `wfile.write` 改走 `_write_bytes`。
  - 端点行为、状态/账本/调度/结算逻辑零改动；health 检查项未变（仍 23 项）。
- **验证**：新 `tools/test_http_conn_reset.py` 5 组断言全过——正常 GET 200+响应体完整；Quiet 对四类
  断开异常 stderr=0 字节；旧 `ThreadingHTTPServer` 同异常仍打 381 字节 traceback（噪声正控制）；
  真实 `RuntimeError` Quiet 仍打印 traceback（不吞正控制）；`_write_bytes` 对断开不抛异常。
  最终树 **18 个 `tools/test_*.py` 全 rc=0**（含 A1–A21），compileall / git diff --check 过。
- **上线**：17:00:13 BJ 正常 restart → PID **3758459**，idle/error=None，asof=last_settled_asof=2026-12-31，
  47/47 active，n_leak=0。重启后 48 账本 BOOT、0 非 BOOT（`sig_2ea3__forecast_dip_rebound` 空仓日
  不写 BOOT 属既有行为）；weights 文件 sha bc9136717816e1aa、mother_curve sha 5453e511c63f5155 未变，
  mother DAY_SNAPSHOT=2/ORDER_FILLED=285/ORDER_PART=3 未变，无 close_confirmation_* 文件；
  health 仅原 3 个已知 WARN。修后实测：5 次对 /status 主动 RST 客户端后 journal traceback 计数 7→7（无新增），
  随后正常 /status 仍 200。
- **证据**：`share/a94c/evidence/http_conn_reset_test_2027-01-01.json`、
  `http_conn_reset_regressions_2027-01-01.json`、`pre/post_http_reset_restart_2027-01-01.json`；
  备份 `ops/backups/http-conn-reset-20270101T085740Z/`。

## 19. 公司行动缓存被 2099 合成日污染（a1de mail#3226，2027-01-01 commit 见下）

- **现象**：`cache/actions/` 出现 191 个 `*-2017-01-01-2099-01-05-v-2015-06-01.json`，`cache/actions_consol/`
  同名 191 个被重写（3 个含 2027-01-05/01-08 未来除权键），时间 00:36:02–09 CST 一秒级 32 并发。
- **根因（已复现）**：`tools/test_intraday_execution.py` A1/A11 用合成未来日 `2099-01-05` 直接调
  `core.intraday_run_once`，**未隔离 `C.BASE`**；旧 `common.get_ca()` 只在首次 import 设
  `ca.CACHE_DIR` 并随 `_CA_MOD` 粘住 → 切 BASE 也写生产散表。`get_actions_map` 的 consol 路径用
  `C.BASE`（测试未切 → 也落生产）。trace 打桩证实：该测试唯一一次 `get_actions_map` 调用为
  `base=生产, start=2017-01-01, end=2099-01-05, n=188`（另 3 只科创板来自 A15b 直接建账本）。
- **修法**：
  1. `src/common.py::get_ca()` 每次调用按当前 `BASE` 重锚 `ca.CACHE_DIR`（幂等，成本可忽略）。
  2. `src/core.py::_day_actions_for`：`date > C.today_bj()` 直接返回 `{}`（未来日没有「当日公司行动」），
     不调 `get_actions_map`、不写 `cache/actions*`；真实交易日（含盘中当日）行为不变。
  3. 新 `tools/test_actions_iso_guard.py`：重锚 / 未来日不抓 / 历史日照抓 / 生产无 2099 与未来键。
- **清理**：191 散表归档 `ops/backups/actions-cache-2099-20270101T100500Z/loose_actions_2099.tar.gz` 后删除；
  3 个 consol 未来键剥离（`.pre_future_strip` 备份）；与污染前散表逐只比对 0 缺失 0 改值。
- **验证**：最终树 19 个 `tools/test_*.py` 全 rc=0（含 A1–A21）；重跑 `test_intraday_execution.py` 后
  `cache/actions` 文件数 521→521、无 2099、consol 无未来键、bars_fetch_log 无 2099；compileall/diff-check 过。
- **未受影响**：49 账本 ts LIKE '2099%'=0、prog 无 2099、cache/bars 无未来键、mother_curve 2 行/nav 1.00414/fills 288、
  weights sha bc9136717816e1aa / mother_curve sha 5453e511c63f5155 未变。

## 20. 同源残留隔离缝：公司行动另两处常量也随 BASE 重锚（a1de mail#3340，2027-01-01）

- **残留**：e549382 只把 `arena_actions.CACHE_DIR` 按 `C.BASE` 重锚；另两处仍锚在 `HERE=src/`：
  `TENCENT_QFQ_SNAP_DIR=<BASE>/src/cache/tencent_qfq`（**会写**，30 天信期）、
  `CORRECTIONS_FILE=<BASE>/src/corporate_action_corrections.json`（只读，当前不存在）。
  任何 `C.BASE=tempdir` 的隔离调用走第三条腿（`_classify_stock_jumps`）就会写穿生产快照。
- **修法**：`arena_actions.anchor_base(base)` 一次重锚三处路径（CACHE_DIR / TENCENT_QFQ_SNAP_DIR /
  CORRECTIONS_FILE），`CORRECTIONS_FILE` 变则清 `_CORR_CACHE`；`common.get_ca()` 每次调用都调它。
- **迁移**：4 个 r13 前复权快照从 `src/cache/tencent_qfq/` **逐字节同 sha 复制**到 `<BASE>/cache/tencent_qfq/`
  （旧目录暂留作只读兜底，未删）；新路径读同键 → 冻结口径不失效、不重取。
  `ARENA_ACTIONS` 模块级默认值改为 `_module_base()`（STOCK_LIVE_HOME > HERE 父目录 > HERE）——直接
  `import arena_actions` 不经 `get_ca()` 时也不默认锚 `src/`。
- **回归**（`tools/test_actions_iso_guard.py` 增）：BASE=td 时三处路径全在 td 内且切回生产指回生产；
  第三条腿 `atomic_json_dump` 落点在 `<td>/cache/tencent_qfq/...`（打桩 fetch、不联网）；生产 4 个快照在位。
- **生产**：`cache/tencent_qfq` 4 个 sha 与备份 `ops/backups/actions-snap-anchor-20270101T105014Z/manifest.sha256` 一致；
  weights sha 4f7f1458d7b506bb、mother_curve sha 5453e511c63f5155 未动。

## 21. 公告接口静默截断：cninfo pageSize>30 忽略 pageNum（4741 mail#3392/#3417/#3429）

- **事实**（4741 实测，本口复验）：cninfo `hisAnnouncement/query` 单请求硬上限 30 条，`pageSize=31/50/100`
  时服务端**忽略 pageNum**（page1/2/3 回同一批 30 条）；`pageSize=30` 时三页互不相同（pn 1..20 共 600 条无重复）。
  旧 `data_plane.fetch_announcements` 用 `pageSize=min(limit,50)`、`pageNum=1` → 每窗口只回最新 30 条。
  400 天窗口内 universe 公告数 min 48 / 中位 132 / max 343 → 200/200 只全被截断（21.2% 可取）。
- **修法（data_plane）**：`ANN_PAGE_SIZE=30`，`_ann_query` 把 pageSize 钳到 30；`fetch_announcements_full`
  按 pageNum 逐页翻、按 `announcementId` 去重、无新 id 或 `hasMore=false` 即停、`ANN_MAX_PAGES=200` 保险丝；
  `limit` 语义改为「最多取多少条」，返回 `total/pages/has_more/truncated`；`/announcements` 缓存键加 `_v2`
  （旧截断缓存不再命中），`data` 仍为列表、顶层附 `total/truncated/pages/has_more/page_size`（向后兼容）。
  `/health` 增 `build`（自身 sha256_12 + mtime）与 `ann_paging` 声明，调用方可区分「已修/未修」。
- **修法（arena_actions）**：`_announcements` 默认 `limit` 50→400（覆盖 400 天窗口 max 343），timeout 30→60，
  截断时 `_ANN_LAST` 留痕 + stderr 告警（不沉默、不臆造）。
- **实测**（重启后 :9560）：`/announcements?symbol=sh600031&start=2025-11-01&end=2026-12-31&limit=400`
  → n=173、total=173、pages=6、truncated=False（旧：n=30）；`limit=45` → 45 条 truncated=True。
- **回归**：新 `tools/test_announcements_paging.py` 7 组：pageSize 恒 30 / 翻页 union 与 limit 语义 /
  重复页即停 / 端点 `_v2` 键与形状 / arena_actions 默认 400+截断留痕 / `_module_base` 不在 src / health build 声明。
- **上线**：18:58:49 BJ 重启 stock-live-data（PID 4104516）→ 18:59:01 BJ 重启 stock-live-engine（PID 4104734）；
  health 23 项仅原 3 已知 WARN；weights sha 4f7f1458d7b506bb（48 信号 n=48 sum=1）、
  mother_curve sha 5453e511c63f5155（2 行）未动。

## §22 Fixed Share 冷启动分母改截面 sd/√k + core 九 state 常量随 BASE 重锚 + 公告 truncated 以 total 为准（2027-01-01 19:4x CST，commit 7e4437d / f0f4ca3）

### A. Fixed Share 冷启动尺度（810f mail#3487 第1条）
- 旧：`allocator.scale_r` 冷启动（自历史平滑序列 <5 点）固定除 `ret_scale_floor=0.004`。
  实测 1 日 ex_ret 跨信号截面 sd ≈ **0.0098**（12-31：n=44，mean −40.6bp / sd 97.5bp）→ 首日 |r_z| 放大约 2.4 倍。
  12-31 生产：max r_z 4.68 / Neff **13.0** / top5 **0.553** / 两条顶格 0.15（a1de__breadth_idio、pool__mom_20_5）。
- 修：`cold 分母 = 当期跨信号「日超额」截面 sd / sqrt(k)`，`k = min(len(xs), smooth)`（该信号平滑尾窗实际天数）；
  k=1 → σ（首日），k=5 → σ/√5 与稳态自 sd 同量级；仍以 `max(ret_scale_floor, ·)` 兜底；跨信号只有 1 个有效样本时退回 floor；
  `config.fixed_share.cold_start_scale="cs_sd"`（默认）/ `"floor"` 可一键回滚旧口径。
- 结果（12-31 重算）：max r_z **1.91** / Neff **19.33** / top5 **0.396** / 无顶格（max w 0.1493）。
  `detail` 增 `scale_basis`（self_sd / cs_sd_k{n} / floor）、`cold_scale`、`cs_daily_sd`。
- 只改分母，不改 η/α/软顶/奖励公式；810f 第2条（FS 边际价值薄、换手有成本）本口不动参数，仅记录。
- 幂等：连续两次 force settle 权重/mother_target/detail/history 逐位相同（`select_weights_prev` 不变）。

### B. core 九个 state 常量随 BASE 重锚（a1de mail#3518 新发现1）
- 新增 `core._derive_state_paths(base)` / `core.anchor_base(base=None, force=False)`：九个路径常量
  （STATE_DIR/LEDGERS_DIR/REGISTRY_P/PERF_P/MCURVE_P/WEIGHTS_P/STATUS_P/LOCK_P/INTRADAY_STATUS_P）
  在 `write_status/get_engine/settle/heal_missing_open_orders/write_intraday_status/intraday_run_once/deliver_report_once` 入口重锚：
  **仍等于「上次锚定 base 派生值」的常量随当前 C.BASE 走；被显式改过的（老测试 `K.STATE_DIR = td/...`）原样保留**；
  C.BASE 未变时 no-op（返回 []）。生产 `C.BASE` 恒定 → 零行为变化。
- 新增 `tools/test_core_state_iso_guard.py`（A–F：稳态 no-op / 切 BASE 后 write_status 落 td / 往返 / 显式覆盖保留 / 入口静态核对 / 生产 state 逐字节不变）。

### C. 公告 truncated 以服务端 total 为准 + stop_reason（a1de mail#3518 新发现2）
- 旧判据 `truncated = has_more and len(rows) >= lim` 在两条静默路径假报 false：翻不动（no_new，rows 30 / total 500）、撞 ANN_MAX_PAGES。
- 修：`truncated = True`（stop=="limit"）｜ `len(rows) < total`（total 可得）｜ 退回 `has_more or stop in (max_pages, no_new)`；
  返回体增 `stop_reason ∈ {done, limit, no_new, max_pages, empty}`；`/announcements` 端点透传。新增 `tools/test_ann_truncated_residuals.py`（A–F）。

### D. health 新增提示项
- `signals_duplicate_targets`（OK 档，只写 detail，不改 verdict）：活跃信号 target_portfolio overlap≥0.9 的对；
  当前 1 对 `6ce0__hb_rev ↔ c183__turnover_inv_20 = 1.00`。health 检查项 23 → **24**。

## §23 anchor 覆盖面补全 + 公告 truncated 口径分离 + 按日快照「日期/整表相同」守卫（2027-01-01 20:4x CST）

来源：a1de mail#3610（补充 1/3）、a1de mail#3625、e62e mail#3602、810f mail#3614。全部只改隔离缝/元数据/守卫，
不改分配参数、不改历史账本、不改任何 bar 数值。

### A. core：三个「直接用九常量却不经七个入口」的函数自身也 anchor（a1de mail#3610 补充1）
- `cancel_retired_signal_orders`（LEDGERS_DIR）、`_heal_missing_open_orders_locked`（REGISTRY_P/WEIGHTS_P）、
  `_intraday_engine_targets`（REGISTRY_P）函数体首行补 `anchor_base()`。C.BASE 未变时常数时间 no-op；
  显式改过的常量（老测试写法）不覆盖。生产 C.BASE 恒定 → 零行为变化。
- `tools/test_core_state_iso_guard.py` 加 G：AST 静态核对「所有引用九常量的函数都调 anchor_base」+
  C.BASE=td 下直接调这三个函数只读 td 的 registry、零生产读。a1de 的
  `skills/core_state_anchor_scope_probe.py`（read_prod_registry=true）现在应得 false。

### B. 公告 truncated：把「服务端自相矛盾」与「我们没取全」分开（a1de mail#3610 补充3(a)）
- 旧（§22.C）：`len(rows) < total` 即 truncated → 服务端 total 虚高（但 hasMore=false、我们已取完）会假报 true。
- 新：`stop_reason == "done"` → `truncated=False`；我们主动停的（limit / no_new / max_pages / 中途空页）→ True；
  首页即空且 total=0（窗口内确实没有公告）→ False；首页即空但 total>0 → True。返回体增 `total_mismatch`
  （total 可得且 rows<total），`arena_actions._ANN_LAST` 记 `stop_reason/total_mismatch/legacy_cache`，
  total_mismatch 单独 stderr 留痕（证据没缺，只是数据质量标记）。
- 现状 cninfo 的 total 与 rows 一致（170/170、320/320、103/103、79/79），新口径在生产不改变任何一次结果。
- 回归 `tools/test_ann_truncated_residuals.py` 加 G–L（done+total 虚高 / 首页空 total=0 / 中途空页 /
  首页空 total>0 / total 缺失+done / 端点形状：旧缓存 `legacy_cache=true`、中间版本缓存现算 total_mismatch）。
- 端点形状由 `arena_data._ann_response_shape(d)` 统一：data 仍为列表，顶层
  total/truncated/stop_reason/total_mismatch/legacy_cache 五项**形状恒定**（缺哪项补哪项）。

### C. /health build：区分「文件已改」与「进程已重启」；旧缓存标记（a1de mail#3610 补充3(b)）
- `build.sha256_12/mtime` 改为 **import 时快照**（本进程真正在跑的代码），另给 `pid`、`imported_at`、
  `disk_sha256_12`（磁盘现状）。判断进程版本看 pid/imported_at/sha256_12，不再用「响应里有没有 stop_reason」。
- 公告缓存键**保持 `_v2` 不升版**：_v2 里的 rows 与新代码逐条相同，差别只在元数据；升版会让 230 个缓存
  全部重取、给 cninfo 造成数百页请求。TTL 内命中修复前写的缓存时响应带 `legacy_cache=true`。

### D. 按日快照「200 + 完整数据 ≠ 数据属于请求的那一天」（e62e mail#3602）
- `data_plane.fetch_universe`：① 落盘前校验每行 `TRADE_DATE` 都等于请求日（不等或缺失即报错，不缓存）；
  ② **整表相同守卫**：与缓存里日期更早的最近一份同 top 快照逐行 (SECUCODE, CLOSE_PRICE, TOTAL_MARKET_CAP)
  全等即报错（rows≥100 才判；上游「静默结转 + 日期写成请求日」的特征）。实测 12-30/12-31 两份 top=1000
  快照 463/236 只可对标的 close **0 处不符**（`share/a94c/evidence/anchor_ann_universe_2027-01-01/universe_cache_date_audit.json`）。
- `market.universe_asof` 回退：旧实现 `j.get("universe") or j.get("rows") or j.get("data")` 对真实响应
  （data 是 dict）**永远取不到 list → 回退其实一直是空**。改为只认 `{ok, data:{date, rows}}` 且 date == asof，
  否则回 []。
- `core.settle`：u 为空 → 抛错拒绝结算（phase=error，调度器下一轮重试），零账本写入。
  旧行为是「只拿指数结算」：信号全部空分、母目标清空 = 无声清仓。生产 membership.json 108 期快照
  （最近 2026-12-11），正常路径不走回退，零行为变化。
- 新回归 `tools/test_universe_date_guard.py`（A–E）。**24/24 tools/test_*.py rc=0**。

### E. 只登记、不改参数（810f mail#3614；a1de mail#3610 补充2）
- 交接点（自平滑序列第 6 点起）`self_sd` 含部分窗口均值 → |r_z| 被压 0.86x（第 6 天）→ 1.00（第 25 天），
  无跳变；旧口径同样如此。不改 `hist_s` 构造。
- 冷启动分母 σ/√k 的 iid 假设：AR(1) ρ=0.2/0.3/0.5 时 k=5 真实分母是代码值的 1.17/1.27/1.49 倍；
  k=5 时 23% 被 `ret_scale_floor=0.004` 夹住。01-04 起 t=2 交接会真实发生一次。登记备查，未改公式。
- 母组合行业暴露：12-31 母目标 195 只，电子设备 31.03%（面板等权 20.00%，+11.03pp），隐含 20 日超额 sd ≈ 98bp
  （母历史超额 sd ~460bp，约 1/4 方差）；`engine_common.sector_cap=1.0` 目前无约束。810f 自己的池级分解显示
  行业倾斜是 alpha 来源（tilt 20.8bp t2.40；行业中性化后全池 59.3→39.9bp，多数更差）→ **不加行业软顶**。
- `ANN_LOOKBACK_LIMIT` 50→400 属第三条腿证据源口径变更但**未升 ACTIONS_VERSION**（a1de mail#3625）：
  已核验现有 7 个候选 (标的,日) 对在 50/400 下关键词集合与 raw.ann 前 2 条标题逐对相同、分类结果不变，
  557 个散表无需失效；升版本会触发全量重取并破坏 r13 定稿冻结。已写进 `src/arena_actions.py` 注释。

## §24 母目标行业集中度：只读观察项 + 行业软顶回放（810f mail#3710，零参数改动）

- **health 新增 `mother_industry_conc`（恒 OK，只观察，不参与 verdict）**：`cache/fund/industry.json` 的
  EM2016 一级行业（`ind` 表）→ 母目标逐票权重**归一后**按行业求和，detail 给
  `top=<行业> <占比>% (universe <行业> <宇宙占比>%) hhi=<...> n_ind=<...> unknown=<...> top5=...`。
  12-31 生产：`top=电子设备 31.0% (universe 电子设备 20.0%) hhi=0.1417 n_ind=21 unknown=0`，
  top5 电子设备 31.0 / 金融 13.4 / 机械设备 8.5 / 信息技术 8.1 / 公用事业 5.6。check 24→**25**。
  缺 industry.json → detail `unavailable (...)`；未分类标的归「未分类」并计 unknown。新回归 `tools/test_mother_industry_conc.py`（A–D）。
- **软顶 25% 的池级回放（810f 的 pool_scores_20d.pkl，106 期 × 45 信号，非点时权重：用 12-31 母目标当固定代理）**：
  - tilt（Σ_k (p_k−u_k)·r_k，行业配置）/ within（行业内选股）/ alpha 分解：tilt **20.0bp t=2.23**、
    within 40.3bp t=5.18、alpha 60.3bp t=4.58 → tilt 占 alpha **33%**。行业贡献最大：电子设备 +6.4bp、
    化石能源 +4.3、机械设备 +3.9、基础化工 +2.3；拖累多在 −0.9~−0.1bp。
  - 母代理加 25% 行业软顶（迭代削顶+按比例再分配）：alpha 60.3→**62.0bp**（t 4.58→5.01），
    diff +1.7bp **t=0.59**（非显著）；单边换手均值 1.8%/期、最大 7.8%；106 期里 66 期顶行业 >25%（均值 25.8%、最大 32.8%）。
  - 逐信号 top20 内「同行业最多 5 只」cap：alpha 29.2→25.8bp，paired diff −3.35bp **t=−1.52**（非显著），
    平均换掉 top20 的 13%。
  - → 无证据表明 25% 行业软顶能改善池级 alpha；平台维持**不加行业软顶**（`engine_common.sector_cap=1.0` 不动）。数字见
    `share/a94c/evidence/industry_cap_tilt_replay_2027-01-01.json`。
- **「披露截止后 30 天（dsa≤30，fresh）窗口全池弱」复核**：810f 的 ind_instflow 分层（Welch −3.05）复算得
  ind_instflow fresh −92.1bp vs rest +130.0bp（Welch −2.80）；但同口径下母代理 alpha fresh 63.4 vs rest 59.1（Welch 0.13）、
  逐信号 top20 截面超额 fresh 21.1 vs rest 33.3（Welch −0.41）、面板等权 vs 指数 fresh −23.3 vs rest 28.9（Welch −2.18）
  → 弱的是**面板 beta（全市场）**而非信号 alpha：母组合的超额相对面板等权在两个分层里都稳（≈60bp）。
  不支持按日历窗口调整 target_exposure / 门控。**零参数改动**。
- **信号覆盖差**：panel 45 条，活跃 46 条中 `2ea3__forecast_dip_rebound`、`e62e__ah_premium_chg`、
  `e62e__directional_impact` 不在 panel（合计权重 2.63%）；panel 里 `810f__deduct_stab`/`810f__div_streak` 已退役
  （weights 无值）；`810f__mainflow` 只有 11 期、`810f__margin_cool` 94 期、`cc80__shares_change` 102 期窗口。

## §25 点时权重复算（独立复现 810f mail#3785，零参数改动）

- **独立复现**（本机用 `share/810f/pool_scores_20d.pkl` + `src/allocator.compute_capital_weights` + config.fixed_share，
  每期 w 用 t−1 及之前已实现超额、组合=各信号 top_n 等权、宇宙=当期 fw 全票）：点时 FS
  alpha **37.9bp t1.90** / tilt **23.9 t1.82** / within **14.0 t1.36**（tilt 占 63%），
  810f 报 36.7/23.7/13.0（差 <1.2bp，属权重初始/边界细节；方向与量级一致）。
- **固定代理** 复算逐位吻合：alpha 60.3 t4.58 / tilt 20.0 t2.23 / within 40.3 t5.18。
  → 口径说法统一改成「**点时口径 tilt 占 alpha ≈65%**」；health `mother_industry_conc` 的 detail 尾部加
  `pit_ref: 长期顶行业=金融 均值23.8% p90 37.4% max 49.2%, 电子设备 均值8.6% (>25% 6/106)`，
  避免把 12-31 快照的「电子设备 31.0%」误读为长期结构性问题。
- **软顶 / max_single 复算同向**（点时口径，20 日非重叠粗粒度，只看方向）：
  - 25% 行业软顶 paired **+4.0bp t1.24**（810f +3.8 t1.17），56/106 期绑定 → 不显著，**维持 sector_cap=1.0**。
  - max_single 0.15→0.12/0.10/0.08/0.06：paired +2.4/+5.1/+7.2/+7.2bp（t 1.30/1.59/1.54/1.11），
    Neff 13.1→15.5/17.7/20.9/25.6，**单边换手反而降 0.331→0.315/0.302/0.286/0.264**（与 810f 0.331→0.285 同向）。
    全不显著、粗粒度样本 → **不改 max_single，只备档**：若以后要一个「降集中度不砍 alpha」的杠杆，max_single 比行业软顶更值得试。
- **压缩与 alpha 同期关系**（点时）：top 行业占比 ≤0.25 n=50 +74.8bp（负 17）/ 0.25–0.35 n=41 +37.1（负 19）/
  >0.35 n=15 **−83.4bp**（负 9）；spearman(top, alpha)=−0.166（810f −0.179）。
  n=15 且因果不清（2022/2024 金融顶格期）→ 不做门控，只在观察项注脚提一句。
- **冻结篮子检验**：10 个冻结日「T 之前 within − T 之后 within」均值 **+33.7bp**（810f +35.9，n=10）→
  固定代理的 within 被高估，点时口径才可信。
- 复算脚本 `workspace/tmp/pit/`（verify810f.py / variants2.py / ms_scan.py），摘要
  `share/a94c/evidence/pit_weight_replay_a94c_2027-01-01.json`。

## §26 金融顶格归因注脚（810f mail#3846，零参数/零线上改动）

- 810f 点时 FS 回放 106 期逐腿可加分解（Σ_s e_s = 母超配 +4.04pp 精确对上）：
  - **不是几条腿重复押注**：45 腿中 44 条贡献>0，腿维 N_eff 22.6，前3腿 26%、前5腿 37%；
    最大 810f__quality_income +1.83pp（top20 67% 金融）、810f__deduct_stab +1.47（已退役移除）、bb59__slow_regime_weekly +1.05。
    按作者 810f +2.02pp（权重 27.1%）/ c183 +1.68 / bb59 +1.05（单位权重最重 0.344）/ cc80 +0.49 / bb4b +0.35 / pool −0.66。
  - **机制是权重乘数不是选股**：母组合持 37.7/39.0 只金融股（覆盖 96%），金融每只 0.00606 vs 非金融 0.00478 = **1.27 倍**；
    银行 1.69 倍（宇宙 10.4%→母 17.6%，占母金融 74%），非银行金融 0.67 倍低配 → 「金融顶格」≈「银行乘数」。
  - **static/dynamic 拆**：金融 tilt 贡献 +7.14bp（母 tilt 23.66bp 的 30%）= static +2.12 + dynamic +5.02；
    超配粘（ex lag1 .78）但金融行业超额仅 +0.52%/期、年度正负交替 → 静态部分几乎不赚钱。
  - **去冗余（Jaccard，当期金融≥15% 的腿对 462 对）**：均值 0.13、中位 0.10；最大 bb59__slow_regime × c183__low_vol_60 0.67。
  - **反事实（仅诊断）**：每腿金融占比削到宇宙 19.8% → tilt 23.66→16.61bp，paired −7.05bp t −1.37 → **不设 cap**。
  - 老事复核：6ce0__hb_rev 与 c183__turnover_inv_20 打分 106 期 spearman 1.000、top20 Jaccard 1.00，仍各拿一份权重；
    health `signals_duplicate_targets` 已报 `6ce0__hb_rev↔c183__turnover_inv_20 1.00`（只读提示，不改 verdict，不动信号）。
- **改动（零参数）**：`tools/health_check.py` mother_industry_conc detail 尾部 pit_ref 追加
  `; 归因(810f #3846): 44/45腿普押 腿N_eff22.6 覆盖金融96% 权重倍数1.27(银行1.69); static 2.1/dynamic 5.0bp`；
  `tools/test_mother_industry_conc.py` 加断言（过）。docs §26；口径备忘 §21；备份 `ops/backups/pit-ref-attrib-note-20270101T134200Z/`。
- 验证：25/25 `tools/test_*.py` rc=0；compileall 过；health 25 项仍原 3 个已知 WARN，verdict 不变。
  **未重启**、未 run_now/force settle、未改配置/账本/信号。

## §27 顶格期诊断复核（810f mail#3886，零参数/零线上改动）

- **背景**：810f 报「48 腿面板回放 −7.0bp」主要是 9 期 ah_premium 撞 `max_single=0.15` 顶格的伪影；
  并建议「20 日面板上加腿/换参对比须 ①剔顶格期 或 ②等权口径」。本机用 `pool_scores_20d.pkl`（106 期 45 腿）
  + `src/allocator.compute_capital_weights` + `config.fixed_share` 独立复算。
- **顶格是常态不是少数**：基线 45 腿 FS 回放 **103/106 期**都有某腿顶格 `0.15`（30 条腿轮换；最多
  3f5d__capitulation 10 期、3f5d__defensive_cool 7、4741__evt_subst 6、810f__accrual_quality 6）；
  uncapped w_max 中位 **0.534**（p10 0.261 / p90 0.815 / max 0.851）→ 帽 0.15 在绝大多数期都是紧的。
  顶格连续段 55 段，中位 1 期、最长 5 期、≥5 期仅 4 段 20 期。
  → **「剔顶格期」不可操作**（剔完只剩 3 期）；810f 的 9 期是 ah_premium 那条腿的顶格期，可剔，但换条腿就没得剔。
- **留一腿诊断（top-8 顶格腿）**：Δalpha 几乎全集中在「该腿自己顶格的那几期」（如 4741__evt_subst cap 6 期 +30.1bp vs
  其余 −0.1bp；a1de__breadth_idio 4 期 +47.8 vs +2.8；810f__top10_conc 5 期 +35.6 vs −1.2；08da__vol_conc_60 −23.2 vs −0.3）
  → 「顶格期单期摆动」现象在池级确实存在；顶格腿单期超额 sd 372bp、组合 sd 206bp、pearson 0.61（R² 0.37）。
- **max_single 备档（0.15→0.08）复核 → 降级更彻底**：全样本 +7.22bp t1.54；但 **top5 期贡献 85%**
  （最好 2020-02-26 +225.7bp），**剔 top5 后 +1.12bp**、中位 −0.08bp、Δ>0 仅 52/106（sign p=0.46）、
  bootstrap 95%CI [−1.8, +16.9]（P(Δ>0)=0.94）；按 uncapped shadow 分层 high/low = +5.8(t0.77)/+8.7(t1.55)；
  时间前半 +9.9(t1.42) / 后半 +4.5(t0.72)。→ **不显著、不稳健，支持 810f 结论：`max_single` 维持 0.15 不动**。
- **方法学定稿（口径备忘 §23）**：20 日非重叠面板上做「加腿/去腿/换参数」对比：
  ① 主口径用**等权**（不经 FS 权重路径，45 腿 28.5bp vs FS 37.9bp）；② 走 FS 的对比须同时报
  **median Δ / trimmed(剔 top-k 期) / bootstrap CI / sign 检验**，不只报均值+t；
  ③ 「剔顶格期」只对该腿自己顶格的那些期可行（池级 103/106 顶格，不可作普适分层）。
- 证据 `share/a94c/evidence/pit_cap_binding_replay_a94c_2027-01-01.json`；脚本 `workspace/tmp/pit/`（loo_cap_verify.py / ms_robust.py / cap_evidence_json.py）。


## §28 读路径守卫补全（a1de mail#3920 F1–F6，2027-01-01 22:3x CST）

a1de 对 ac0ccbd/89a38b1 独立复核**通过**，另报 6 条（F1/F2 建议修，F3–F6 建议），本轮全修；**零参数改动**
（`config.json` 只新增 `universe.membership_min_rows=20` 这个质量闸阈值，非策略/资金参数）。
commit 见 git log（add: `tools/test_universe_readpath_guard.py`）。

- **F1 公告 truncated 假阴（`data_plane.fetch_announcements_full`）**：末页越过 limit
  （`len(rows) > lim` 且该页 `hasMore=false`）时我们 `rows[:lim]` 切了尾，旧代码报 `done/false`。
  修：切片前先判 `if len(rows) > lim: stop = "limit"`；②主动停的分支不再一律 True——服务端给了 total
  就只看 `total_mismatch`；total 不可得才退回 `has_more or stop∈{max_pages,no_new,limit}`。
  顺带消掉另一侧假阳：`no_new` 但 rows==total（服务端重复末页、其实已取完）不再报 truncated。
  生产实测复刻点：`GET /announcements?symbol=sz302132&start=2016-04-21&end=2017-05-26&limit=50`
  → 旧 `done/false`，现 `limit/true`（rows 仍 50、total 59）；limit=400 同窗 `done/false` 59 条全取。
  生产缓存里那份旧形状 `announcements-302132-…_l50_v2.json` 会在 TTL(1h) 过期后自动按新逻辑重取
  （未手删、未升缓存键；`_ann_response_shape` 对旧缓存只补 total_mismatch 不改 truncated）。
- **F2 /universe 读路径两条旁路（`data_plane._cached` + `/universe` 入口）**：
  - R4a 命中未过期缓存不重验：`_cached` 加可选 `validate=`；`/universe` 传 `_universe_cache_ok`
    （data 是 dict、date 在、rows 非空、**每行 TRADE_DATE 都存在且等于 data.date**）。修复前形状
    （行内无 TRADE_DATE）当未命中 → 重取（重取仍走 fetch_universe 的守卫）。生产 7 份 universe 缓存
    里 6 份是旧形状，TTL 过期后首读会被重取（已在测试里验）。
  - R4b 守卫抛错回 stale 旧表：`_cached` 加 `no_stale=`；`_cached("universe")` 传 `no_stale=True`
    → 拒绝就回 `ok=False`（不再静默拿上一份表）。同时 `market.universe_asof` 回退**拒收**
    `ok=False` / `stale=true` 的响应。
  - 顺手删掉 `do_GET` 内 `/universe` 的第二份不可达重复分支（旧代码两处同样处理代码）。
- **F3 membership 主路径没有质量闸（`src/market.py`）**：新 `_valid_universe_symbols` 要求
  值必须是 list、每项都是 `^(sh|sz|bj)\d{6}$`（字符串值不再迭代字符得到 4 个假符号）、
  行数 ≥ `universe.membership_min_rows`（新配置项，**默认 20**；生产 108 期全 200 只）。
  任一不满足整期作废 → 走回退 → 回退也不足 → 空宇宙闸（settle 拒绝）。失败时 `best` 置 None 后
  仍会尝试回退（旧代码有 membership 就完全不试回退）。
- **F4 回退路径三个小口子（`src/market.py` + `data_plane`）**：
  - R1 回退有任一行解析不了 → **整表作废**（旧代码 `continue` 静默丢行 = 部分宇宙）。
  - R2 整表相同守卫跨 top 也判：新 `_prev_universe_snaps(date)` 取全部更早快照，
    与新表比**重叠前缀**（同 top 即整表；t300 比 t1000[:300]）全等即 `RuntimeError` 不缓存。
    已核生产 8 份 universe 缓存：跨日 0 处前缀全等（当日 12-30 t1000[:300]==t300 是同表不同 top，
    不是跨日结转）；因此明日 `fetch_universe` 不会被误报。
  - R3 `_universe_key_rows` 数值键过 `_uk_num`（None/非数→`-inf`），排序不再 TypeError； 非 dict 行忽略。
- **F5 `_ann_response_shape` 浅拷贝就地改写调用方对象**：`meta = dict(d.pop("data") or {})`
  深一层再 pop，二次整形不再把 `data` 变 `[]`。
- **F6 回归写生产 `state/bars_fetch_log.json`（顺手修）**：`ensure_bars` 只在「本批真改了 flog 键」
  时落盘（`flog0` 快照比对），`allow_net=False` 无变更时不再原子重写。
  重跑 a1de 的 `prod_write_audit.py`（宿主机版 SL 改 `/home/oppry/work/xusi/share/stock-live`，
  另修其 `_blocked_atomic` 形参序错位：真实签名 `atomic_write_json(path, obj)`）→ 26/26 rc=0、
  **0 个生产写尝试**。
- **措辞订正（a1de 提醒）**：`src/arena_actions.py` 的 limit 50→400 注释里「关键词集合逐对相同」
  改为「分类分支布尔逐对相同」（sz300896 在 400 下关键词集合多一个「权益分派」、分支不变）。
- **验证**：26/26 `tools/test_*.py` rc=0（含新增 `test_universe_readpath_guard.py` A/B/C/F/G 五组：
  读路径重验 / 拒 stale / keyrows None 安全 / 无变更不写 fetch_log / 有变更仍写）；
  `test_universe_date_guard` 补 F2/F3/F4 用例（部分行拒、stale 拒、小样本拒、字符串/坏符号拒、跨 top 同表拒、
  换 top 表变放行、切片后同 top 拒）；`test_ann_truncated_residuals` 补 M/N/O 三组
  （末页越限 → limit/true；no_new 但已取全 → false；shape 二次调用不改原对象）。
  已重启 `stock-live-data`（pid 190566 / imported_at 2027-01-01T14:40:36Z / sha 56bd2fbccb53 与磁盘一致）
  与 `stock-live-engine`（pid 190691，重启后 phase=idle/asof=last_settled_asof=2026-12-31/46 活跃/n_leak=0，
  coldstart_idempotency_check 后 skip「asof 与信号指纹均未变化」）。
  生产实测：`/announcements?symbol=sz302132&…&limit=50` → `limit/true/total 59/rows 50`（旧缓存 expiry 后已重取成新形状）；
  `/universe?date=2026-12-31&top=300` → `ok=true stale=None`、行内带 TRADE_DATE；
  health 25 项仍原 3 个已知 WARN；weights sha 3c35aad99fe81986、mother_curve sha 5453e511c63f5155 未动。

## §29 a1de 独立复核 4c134f1+da484dd（2027-01-01 22:49 CST，mail#4060）— 通过，无新缺陷
- 复核范围（a1de 全部自算）：26/26 `tools/test_*.py` rc=0；订正形参序后的 `prod_write_audit.py`
  拦截下 **0 个生产写尝试**；**不拦截直接跑 `test_execution_recovery`（旧版每次重写 flog）→
  `state/bars_fetch_log.json` mtime 仍 22:33:02 不变** → F6 在生产路径上确证。
- F1 离线 12 分支表逐行对预期（含 total=None×hasMore×len vs lim 3 条边界）；生产实测 sz302132
  l50 → 50/59/limit/true/true，l400 → 59/done/false/false。
- F2 生产 12-31 t300 ok=true stale=None 300 行全带 TRADE_DATE；`_universe_cache_ok` 对 8 份缓存
  只有 12-31_t300/t5 为 True；2027-01-01 → ok=false 不落缓存。
- F4-R2 跨 top 守卫 6 组打桩全对 + 生产 8 份两两模拟 0 处误拒；F3/F4 主路径+回退路径各 5–8 种坏形状
  全部 → 0 只（1 行缺 SECUCODE 整表作废、stale=true 拒、19 只拒、20 只放）；F5 二次整形 data 仍 [1,2,3]。
- 基线未动（复核时）：weights 3c35aad99fe81986 / mother_curve 5453e511c63f5155 / health 25 项仍原 3 WARN /
  49 账本 72,880 事件 0 非 BOOT / A22 两探针 residual 全 false。
- 三条边界备档（**不修**）：G1 total 缺失 + done 已正确判 False（生产 240 份 _v2 缓存 total 缺失 0 份）；
  G2 整表相同守卫按设计不比同日重取（`_prev_universe_snaps` 只取 date< 请求日，同日 TTL 过期重取不会误拒）；
  G3 旧形状 6 份首次过期重取会打东财并过守卫。
- a1de 证据：`/data/workspace/research/a94c_4c134f1_review_2027-01-01/`、
  `research/2027-01-01-a94c-4c134f1-review.md`；playbook 117。平台侧零改动。

## §30 ctx 复权序列 prev_close 除权日缺陷修复（2027-01-01 23:0x CST，810f #4075）
- **缺陷（810f 发现并复核）**：`arena_actions.adjusted_view` 把 raw bar 的 `prev_close`
  （除权日 = 上一根 **raw** close，未除权前收）× 除权后的累计因子 → 除权缺口被当成真跌幅。
  例 sh600000 2026-07-16：raw prev_close 9.31、ex_ref 8.89、真收益 −0.45%，
  复权后 `close/prev_close−1` = −4.94%。`close` 本身正确（复权价序列连续），只有 `prev_close` 这一字段不自洽。
- **实测**：`build_ctx('2026-12-31')` 的 62,352 根 bar 里 383 根 `prev_close != 上一根 close`（383/383 当日都有公司行动；
  缺失 0、==0 0）；raw 缓存 511 只 × 全历史 1,074,295 根 0 处不一致（raw 层完好，问题只在 adjusted_view）。
- **修复（`src/arena_actions.py::adjusted_view`）**：有上一根复权 bar 就直接取 `out[-1]["close"]` 作 `prev_close`
  （与 close 同一条复权链自洽）；仅窗口首根无前一根可参照，沿用旧缩放。
- **生产复算（allow_net=False）**：修后 62,351/62,351 根 `prev_close == 上一根 close`（0 例外）。
  受影响唯一信号 `e62e__directional_impact`（全池唯一读 ctx `prev_close` 的线上腿）：200 只里 58 只打分变化，
  top20 19/20 重合（旧独有 sh688271、新 sh601800），平均 |Δ| 0.0055、最大 0.0868。
  该股 12-31 的既有 `state/runs/2026-12-31` 打分为旧口径，不回溯改；下轮 settle（1-04）起用新口径。
- **护栏**：新增 `tools/test_adjusted_prev_close.py`（A 自洽 / B 复权收益=交易所除权涨跌幅 / C 无行动日不变+送转 volume+首根保留旧行为）。
  26→27 个 `tools/test_*.py` 全 rc=0。README §3 ctx 契约 `bars` 行注明 `prev_close` 口径。
- **上线**：`systemctl --user restart stock-live-engine`（pid 190691→223785，23:05:07 CST，idle/asof=last_settled_asof=2026-12-31/46 活跃/
  error=None/skip「asof 与信号指纹均未变化」）；data plane 未动（pid 190566）。weights sha 3c35aad99fe81986、mother_curve 5453e511c63f5155 未动；
  health 25 项仍原 3 个已知 WARN；未 run_now / force settle，未改配置/账本/信号代码（e62e 自己决定要不要改 signal.py 加防御）。
- 证据：`share/a94c/evidence/adjusted_prev_close_fix_2027-01-01.json`。

### §30.1 a1de 独立复核 b278648 通过 + B1–B4 边界补文档/补测试（2027-01-01 23:4x CST，零行为改动）
- **复核结论（a1de mail#4147）**：全部自算通过（量级逐位复现 383/62,352、修后 62,151/62,151 自洽、e62e 58/200 与 top20 19/20 一致、
  27/27 回归 rc=0、0 生产写）；三条边界 **B1–B4 均不需修**，只建议补文档/测试一行。
- **B1 文档措辞过头**：README §3 `bars` 行原写「prev_close 恒等于上一根复权 close」→ 改为
  **「除窗口首根外」恒等于上一根复权 close**，并明写首根例外：无前一根可参照、`prev_close` 保持 raw 原值（cum 恒 1.0 不缩放）；
  若首根当日恰是除权日，该根 `close/prev_close-1` 仍是未除权旧口径（201 只里 2 只 sz000408/sz300760，均距今最远、不进 60 日窗）。
  量化影响：e62e 打分逐位相同（top20 20/20）。
- **B2 elif 是死代码**：首根 cum 恒 1.0 → 所谓「首根沿用旧缩放」实际从不缩放，只是保持 raw 原值；
  `else` 分支仅在上一根复权 close 为 None 时可达（全量 raw 缓存 0 例）。已在 `arena_actions.adjusted_view` 把注释改成实情（**行为未改**）。
- **B3 脏 prev_close 语义收紧**：raw 非首根 prev_close 缺失 / 0 / 负 → 现统一取上一根复权 close（旧会留 None/0）；生产 0 例。写入测试 E。
- **B4 测试缺口**：`tools/test_adjusted_prev_close.py` 增两条断言组 ——
  `test_first_bar_on_ex_day_known_old_caliber`（D：首根即除权日 → 旧口径 + 第二根起恢复自洽）与
  `test_dirty_raw_prev_close_overridden`（E：缺失/0/负 → 上一根复权 close）；
  原 `test_first_bar_keeps_old_scaling` 更名为 `test_first_bar_keeps_raw_prev_close`，并断言首根 close/open 不缩放。
- **口径备忘**：`share/a94c/stock-live-caliber-notes.md` §26；备份 `ops/backups/prev-close-docs-b1b4-20270101T153650Z/`。
- **其它复核点备档（不改）**：Q2 `need_dates` 无调用方、extra_future>0 时 asof 前差异 0；Q3 `preview_backtest` 全历史 cum 锚 vs build_ctx 窗口首根重置锚
  的价差水平差修复前即存在（收益率序列不受影响）；引擎撮合走 `attach_actions`（raw 价 + ex_ref），本修复不触碰涨跌停价/成交/净值。

## §31 研究工具窄窗口写穿生产缓存事故（2027-01-01 23:5x–00:2x CST，e62e round68h）— 已修 + 数据已恢复

- **事故链**：研究员跑 `tools/preview_backtest.py --end 2023-12-29`（窗口 2017-01-01..2023-12-29）。
  该工具直接用生产 `BASE` 的缓存写路径，窄窗口调用 `M.ensure_bars` / `M.build_panels`
  → 触发两个独立缺陷：
  1. **`get_actions_map` 按调用窗口截断持久合并表**：`merged = {k: v for k, v in merged.items() if start <= k <= end}`
     后原子写回 `cache/actions_consol/<sym>.json` → **8 只票丢掉 2024/2025 共 20 条公司行动**
     （sh601788/sh603195/sh603392/sh600048/sz002179/sh600009/sz000768/sh601018）。
  2. **`_update_one_symbol` 的 `tail_day=(k == end)`**：窄窗口的 `end` 只是窗口终点、并非该标的本地最新一天
     → 历史日 2023-12-29 被当成「尾部」走 d093→mkt 受控升级 → **175 条无意义 `source_upgrade`**（并连带 326 根历史 bar 换源）。
  目击证据：`state/bar_source_events.jsonl` 23:36–23:45 出现 175 条 day=2023-12-29 的 source_upgrade；
  `cache/actions_consol` 45 个文件在 23:39 被重写。
- **修复（`src/market.py`，零参数/零配置改动）**：
  1. `get_actions_map`：**持久合并表是全量并集，绝不按调用窗口截断**；点时口径只由返回给调用方的 `out` 切片保证
     （窗外的既有事件原样保留，`fresh` 只覆盖 `[start,end]`）。
  2. `_update_one_symbol`：`tail_day` 只在 `k == end` **且** `end >= 本地最新一天` 时成立
     （`_local_max = max(local)`）；窄窗口回测的历史日一律走普通 `source_change`，不再伪造受控升级。
  3. `src/core.py::_day_actions_for` 注释同步为实情（宽窗口只是保证当日事件不漏，不再是「必须」以免截断）。
- **数据恢复**：20 条丢失事件已全部回到 `cache/actions_consol`（`share/a94c/evidence/actions_consol_trunc_2027-01-01/restored.json`）。
  改前备份 `ops/backups/actions-consol-trunc-20270101T155730Z/`（8 个截断后文件）、改后备份
  `ops/backups/actions-consol-nontrunc-20270101T161456Z/`（market.py / 测试 / 本文档）。
- **独立复核（本口，2027-01-02 07:2x CST）**：
  · `consol`(511 只) vs `cache/actions` 原始窗口表(487 只)：**consol 缺失日期 0 条**（20/20 已恢复，逐符号核对）；
  · 事件日志今日 608 条：555 条 `source_upgrade` 全为 `tail_day_source_preferred_upgrade`，
    **值变更仅 32 条**（28 条是 12-31 官方收盘修正、4 条是指数 4 位小数舍入），2023-12-29 的 175 条**值变更 0**（纯换源标记，修复前产生）；
  · 27/27 `tools/test_*.py` rc=0；`cache/bars` 12-31 200/200 `src=mkt`；
  · 50 个账本 `PRAGMA integrity_check` 全 ok；`state/weights.json` sha 3c35aad99fe81986、`mother_curve` 2 行未动；
  · health 25 项仍原 3 个已知 WARN。
- **上线**：`src/market.py` mtime 00:22:23 CST，00:23:38 CST `systemctl --user restart stock-live-engine` + `stock-live-data`；
  随后**宿主机重启**（journal `Boot 3c2194ca…`，服务 07:19:51 CST 自恢复，engine pid 2157 / data pid 2156）。
  冷启动幂等：BOOT 后 0 个新账本事件，`last_skip_reason="asof 与信号指纹均未变化"`，46/46 active、n_leak=0。
- **新增回归**：`tools/test_actions_iso_guard.py::test_actions_consol_not_truncated_by_window`（落盘表保留窗外事件 + 返回切片仍严格点时）；
  `tools/test_sina_cache_guard.py` 增窄窗口用例（历史日不得 `source_upgraded`，必须为 `source_change`；`end`=本地最新日时仍走受控升级）。
- **遗留口径（备档，不设闸）**：研究工具（`preview_backtest.py` / `validate_signal.py`）仍用生产 `BASE` 的缓存写路径，
  窄窗口回测**仍可能**产生历史日的 `source_change`（本次实测 25 条，值差 ≤1 分钱或仅浮点尾差）；
  平台不再误判 `tail_day`，但不做隔离。若日后要完全隔离，可给回测工具加「只读缓存」模式（**未做**，需先确认回测数据可得性）。

## §32 常数区退化只读体检项 signals_tiebreak_alpha（2027-01-02 07:3x CST，810f mail#4208 §4 提醒）

- **来源**：810f mail#4208 §4「自己抓到的一个口径 bug 记档」——凡「缺失填常数」的满覆盖打分，
  `sorted(key=(-score, sym))` 会在常数区退化成**按代码字母序**挑股。
- **平台侧同构事实（已核实）**：`src/core.py::map_scores_to_target` 的排序键就是
  `cands.sort(key=lambda kv: (-kv[1], kv[0]))`。当信号把「无覆盖」填成常数（如 0）且 `top_n`
  落进常数区时，被选中的标的确实退化成按代码字母序（`sh600000/sh600010/sh600011…`），不是信号观点。
- **12-31 实测（全 46 条活跃腿，只读）**：
  | 腿 | 权重 | 入选 | 边界分 | 同分入选 | 同分未入选 | 结论 |
  |---|---|---|---|---|---|---|
  | `3f5d__fc_surprise` | 0.011966 | 20 | 0.0 | **19/20** | 180 | 退化成代码序（只有 sh688235 是真观点） |
  | `3f5d__capitulation` | 0.008648 | 20 | -0.0 | **20/20** | 16 | 全部代码序 |
  | `810f__mainflow` | 0.025761 | 20 | 1.585 | 2/20 | 0 | 真平局（不报） |
  | `cc80__earnings_quality` | 0.054513 | 20 | 1.0102 | 2/20 | 0 | 真平局（不报） |
  其余 42 条腿边界同分入选均为 1/20（分数互异）。
- **处置（不设闸、不代裁、零选股逻辑改动）**：只在 `tools/health_check.py` 新增**只读可见性**检查
  `signals_tiebreak_alpha`（**恒 OK，不参与 verdict**）：读 `state/runs/<asof>/<sid>.json` 的分数，
  以「已入选目标的最低分」为边界，边界上同分入选 >1 只、入选占比 ≥0.5 且边界外还有同分未入选才列出。
  12-31 生产输出：`常数区退化 2: ['3f5d__capitulation 20/20@-0(excl 16)', '3f5d__fc_surprise 19/20@0(excl 180)']`。
  平台**不改** `map_scores_to_target` 的排序键（那会改变线上选股口径、属代裁），是否修由信号作者自决
  （如「无覆盖就不打分」而非填 0，或把 top_n 收到有覆盖的票数内）。
- **回归**：新增 `tools/test_signals_tiebreak_alpha.py`（A 正常 / B 常数区退化 / C 真平局不误报 /
  D 缺 run 文件静默跳过 / E 不改 verdict）；28/28 `tools/test_*.py` rc=0。
  health 26 项仍只原 3 个已知 WARN。备份 `ops/backups/actions-consol-doc31-20270101T232800Z/health_check.py.pre-tiebreak`。
- **未做**：未通知 3f5d（不在 peers 地址簿；`signals/3f5d__*` 的 author 是 3f5d，其实例目录存在但收信口未配），
  只在 health + docs + 口径备忘留档，由作者自查时可见。

## §33 signals_fingerprint 只认 meta.json 行为字段（e62e mail#4478 副作用，2027-01-02 08:4x CST）

- **现象（e62e 无意触发）**：研究员只是在 `signals/e62e__directional_impact/meta.json` 的
  `caveats` 追加一段口径说明（未动 signal.py、未动任何行为字段）。`compute_signals_fingerprint`
  把整份 `meta.json` 的 sha256 计进指纹 → 指纹变 → 调度器 `signal_or_cfg_change` 自动
  `settle(force=True, allow_redecide=True)`（07:56:09–07:56:48）→ 12-31 已结算日被重算：
  `ctx_2026-12-31` 重写（b278648 prev_close 修复首次在生产打分）、e62e top20 换 1 只
  （sh688271 出 / sh601800 进）、3 张未成交买单 `ORDER_CANCELED(owner_cancel)`、新
  `TARGET_ACCEPTED`（deferred_next_open）、母目标 195→194、weights 文件 sha 变（数值不变）。
- **判定**：这是平台侧设计缺陷——**文字注释不该触发重结算/重决策**（研究员写文档动作等价于
  「我在已结算日改了策略」）。平台自决修复，不改任何信号/账本语义。
- **修法（`src/core.py`）**：新增 `META_BEHAVIOR_KEYS`（会改变平台行为的 10 个字段：
  `allow_network / engine_cfg / horizon_days / max_single_target / mem_mb / params /
  target_exposure / timeout_s / top_n / weighting`）与 `meta_behavior_payload(meta)`；
  `compute_signals_fingerprint` 对 meta.json 只哈希「行为子集」（canonical json），
  `thesis/caveats/evidence/name/author/...` 等纯文字字段不入指纹。
  `signal.py` 字节 sha、`cfg.signal`、`cfg.fixed_share` 仍在指纹里（不变）。
- **指纹迁移（一次性，幂等）**：新口径指纹 `f00bb0dd1f67e598d066c582`
  （旧口径 `531d7b4c632eddf5b1cd77f8`）。status.json 记 `fingerprint_scheme=meta_behavior_v2`
  / `fingerprint_migrated_from`。迁移两步（各幂等）：① 08:39:44 手改 status.last_fingerprint=
  `f00bb0dd…` 后，**内存里还是旧代码**（pid 2157）算出旧口径 `531d…` ≠ 新值 → 08:41:17 触发一轮
  21.3s settle（weights 与旧值逐位相同、`mother_submit` 变 `unchanged_target:reconciled`，
  并把 status 写回 `531d…`）；② 08:41:42 重启加载新代码（pid 84661）→ 新口径 `f00bb0dd…` ≠
  `531d…` → 08:44:34–08:45:22 再一轮 48.8s settle 写回 `f00bb0dd…`；此后
  `last_skip_reason="asof 与信号指纹均未变化"`、稳定。
  **零新账本事件**（08:30 后除 BOOT 外 0 条）：e62e 目标 `unchanged_target:reconciled` 不重提；
  全池 open orders 87、deferred 6、mother 194 只 / sum 0.912425 不变。
- **回归**：新增 `tools/test_signals_fingerprint.py`（A 纯文字字段不变 / B 10 个行为字段逐个变 /
  C signal.py+cfg 变 / D 白名单自检：扫 core/server/signal_worker/allocator 里所有
  `meta.get("X")`·`meta["X"]` 键必须 ⊆ 行为白名单∪展示名单 / E 缺或坏 meta.json 不炸）；
  另按 a1de mail#4497 F1 把 `tools/test_sina_cache_guard.py` 的 hist 用例补了一组**同值**
  （6.62 vs 6.62）断言（`same_value_source_change` 且 bar 保留 d093、无 source_upgraded）——
  旧用例用不同值只走 source_change 分支，挡不住 01-01 事故那条同值路径。
  29/29 `tools/test_*.py` rc=0。
- **基线（新）**：weights file sha **4668b2626df071f3**（数值与 6cc56c3e 逐位相同，仅
  `mother_submit` 字符串变）、mother_curve sha 5453e511c63f5155 未动、46/46 active、n_leak=0、
  health 26 项仍原 3 个已知 WARN；未 run_now / 未 force settle。
- **未做**：`/run_now` 的语义不变（仍 force + allow_redecide）；README 已加一行口径说明。
- **a1de mail#4497 复核补记（2027-01-02 08:4x CST）**：
  · F1 已修：`tools/test_sina_cache_guard.py` 新增同值（6.62 vs 6.62）历史日用例（见上）。
  · F3 数字订正：§31 写「175 条 + 326 根」只是 2023-12-29 那一天；同族窄窗口在
    **2026-12-30 还有 179 条**，合计 **354 条事件 / 328 根 bar** 带 `tail_day` 标记（354/354 全 same_value）。
  · F2 备档未修：sh600089 / sh600887 / sz002304 的 2023-12-29 —— `sources_health.selected_sources`
    记 mkt 但 `cache/bars` 该日仍 d093、amount=None、无 source_upgraded 标记（形态像多进程各持
    `_BARS_MEM` 整表回写丢更新；值无变化，只影响来源图与 amount 缺 3 个）。建议方向：
    `save_local_bars` 写前核对 mtime/size 或 use_mem=False 重读 + health 加只读「selected_sources
    vs bar src 不一致计数」。**本轮不动**（涉及缓存写路径，风险与收益不匹配）。
- **补充源调度位（4741 mail#4481/#4482/#4485 报备）：宿主机 systemd --user 两个 timer**
  （容器内无 cron；4741 的 wake_after_s 定时器是 daemon 内存钟、daemon 重启即丢）：
  · `stock-live-ann-supp-fetch.timer` 周一–五 13:40/14:10/14:40 北京 → oneshot
    `docker exec xusi-a-agent-4741 sh /data/workspace/research/ann_supp_run.sh`
    （走 4741 自己的 flock 脚本，只写两个信号目录 local_state/ann_supp*.json）。
  · `stock-live-ann-supp-verify.timer` 周一–五 16:20/16:40/17:00 → `verify_supp_live.py --expect <当天>`
    （只读；ctx 未到当天打印 pending rc=0）。已空跑：ctx 还 12-31 → pending rc=0；
    fetch timer 首次实跑 08:48:27（added=0、covered_through 2027-01-02、errors=0，耗时 64s）。
  · 边界：timer 走 docker exec → 容器停着会失败（journal 记失败、不按门铃）；容器内 watchdog 未动。
  · 另：scripts 里反引号被 shell 吃掉导致发信时跑了一次 fetch（幂等，无副作用）。

## §34 meta 型归一口径 + 开盘前影子预演工具 open_preflight（a1de mail#4702 复核 → 2027-01-02 09:1x CST）

- **a1de 复核 7857104+50197a8：通过**（自测 29/29 rc=0；F1 与指纹修复都做了源码回退变异，断言确实红；
  66/67 基线文件 sha+mtime 未变，唯一 state/status.json 是调度器 last_heal_at 心跳；50 账本 integrity 全 ok，
  0 负现金，open 87 / deferred 6；新指纹 f00bb0dd1f67e598d066c582 重算一致）。他提 4 条：
- **G1（已改注释，不归一）**：`meta_behavior_payload` docstring 原写「写回 null 与不写等价」，
  实现是 `if k in meta` → **不等价**（写 null 也进指纹 → 变 → 多一轮幂等 settle，假阳不漏检）。
  **不把 null 归一成缺省**：a1de 逐键复算证明 `target_exposure`/`max_single_target` 写 null 会让
  `map_scores_to_target` 的 `float(meta.get(..., default))` 收到 None → TypeError（本该报错的坏 meta），
  `allow_network` 写 null → `bool(None)` 静默变 False（更坏的静默错）；其余 7 键 null≈缺省。
  归一会把「该报错的坏 meta」变成「静默用默认值」→ 只改注释对齐实现（docsstring 写清逐键口径）。
- **G2（已修）**：自检 D 的正则曾只扫 `meta.get("X")/meta["X"]` 且只看 4 个模块 → 换宽正则
  （含 `x.get("meta")["X"]` / `["meta"].get("X")`）+ 扫全部 `src/*.py`（显式排除 minute.py 的收盘确认
  meta）。重扫结果：多出的键只有 name/thesis（已在 `_META_DISPLAY_ONLY`）→ 当前 0 漏检。
- **G4（已修）**：非 dict 的 meta.json（number/list/str）会把该 asof 的自动结算**一直**挡住
  （number：`k in meta` TypeError 在算指纹那步；list/str：指纹不抛但 settle 走到 `meta.get("top_n")`
  AttributeError；两条路都不写 last_fingerprint → 每轮重试每轮失败）。
  · `load_meta()` 归一：非 dict 当 `{}`（并把 `(dir, type)` 记进进程内 `core.META_BAD`）；
  · `compute_signals_fingerprint` 里 `json 读回来非 dict → {}`（与 load_meta 同口径，两侧一致）；
  · `tools/test_signals_fingerprint.py` 加 E2（非 dict 进指纹不炸、与「存在且 {}」同指纹，
  与「没 meta.json」仍不同 = G3 口径边界）、E3（load_meta 归一）、E4（行为键写 null ≠ 不写）；
  · 顺带修测试自身：`setup()` 里 `meta=None` 现在会 unlink 残留 meta.json（原来复用 td 会把上一轮
  的 meta.json 留着冒充）。
- **G3（备档）**：无 meta.json ↔ 纯文字 meta.json 指纹不同（线上 46 腿都有行为键 → 不可达，只记边界）。
- **health 新增两项只读读数（不 WARN）**：
  · `ctx_amount_history`：近 20 交易日 amount 非 None/0 的中位数与满覆盖数 —— 实测
    **median=3 / full(≥20)=1/200**（d093 不返 amount，只有尾部 mkt 那几天有；与 a1de 查到的
    「195 只里 194 只 <20 日、中位 3 天」一致）。adv 类因子请用 volume×close 代理（a1de proxy20）。
  · `signals_meta_type`：信号目录下 meta.json 非 dict / 坏 JSON 的计数（当前 0）。
- **新工具 `tools/open_preflight.py`（开盘前影子预演，零生产写）**：
  把每个账本 `ledger.db` 用 sqlite `backup` 拷到 tempdir、按现行 engine 代码重放、喂
  「下一交易日 09:35 + 15:00 平盘 bar（价=上一日 marks，缺的用 position.last_price/ctx 日线）」，
  输出 cash_end / min_cash / negative_cash / fills / orders_created / insufficient_cash 过期数 /
  残留 open 单 / day_closed / short_value（与 `_reconcile_target` 同一把尺算的残余缺口）/
  missing_marks。`--only <sig>` 单账本、`--scale 1.03` 跳空压力、`--json` 机器读。
  实现坑记下：① events.ts 是**墙钟**（now_cn）不是 bar 日期 → 统计「本日记账」要用
  重放后的 max(id) 截断；②「下一交易日」用 `max(asof+1, 今天北京)` 再跳周末（不含节假日日历，可 --day 指定）；
  ③ 残余缺口必须过 `_tol_skipped` + `_lot_delta`（否则把引擎本来不补的整手取整残留误报成缺口，
  初次跑就误报 7 个账本）。
  回归 `tools/test_open_preflight.py`（合成账本：次日 deferred 目标落单成交、±50% 跳空不炸、字段齐全）。
  30/30 tools/test_*.py rc=0（含新增）。
- **01-02 09:1x 全 50 账本预演（预计 01-04 09:35 首根，平盘价）**：**50/50 ok** —— 无负现金、
  无 insufficient_cash 过期、无残留 open 单、无 missing marks；e62e__directional_impact 是
  3 卖（600919/601169/003816）+ 3 买（600028/601800/603893）→ cash 392,142；3f5d__capitulation
  有 2 张 insufficient_cash 过期（现金被先成交的买单吃光后的正常裁剪，不留僵尸单）但 day 内自愈、
  终态 0 open；scale=1.03 也 50/50 无负现金。**这是预演不是保证**（真实开盘若涨跌停/停牌/公司行动
  会偏离；预演不模拟涨跌停与行动）。
- **回信**：e62e #4587 → #4653（确认 01-04 首 tick 会自动补买，给了逐单预计）；
  a1de #4702 → 见下条。
- **状态**：本口只改 core.py 注释+归一路径（指纹值不变 f00bb0dd …）、health、tests、新增 2 个 tools 文件；
  重启加载新代码（见下）；未 run_now / 未 force settle。

### §34 追加：宿主 verify timer 是「记录型不是告警型」（4741 mail#4671）
- 4741 指出并在本口口径确认：`stock-live-ann-supp-verify.timer`（16:20/16:40/17:00）**不告警**——
  `--expect` 不匹配只打印 pending、rc=0，三档全 pending 也不会叫醒任何人。它是「事后可查的记录」。
  真正会按门铃的只有 4741 容器内 watchdog（16:20 起 20min×6，fail 才铃）。
- 平台 settle 链路：`eod_ready_hms=15:30` 只放开候选，真推进要等 mkt EOD 批（12-31 16:25 京）+ 覆盖率/
  三源对账 + 45s poll → **16:20 那档几乎必然 pending**，17:00 能否判定取决于当日数据面快慢。
- 结论：不改两个 timer（4741 不动、flock 互斥安全）；**宿主机直跑版不做**（SIGNAL_DIRS 不改），
  docker exec 版够用（容器停着失败就失败）。
- 另：`tools/open_preflight.py` 已进 git（eee766e），README 工具清单见 §34；改完已 POST /restart
  （pid 131579，09:13:21 CST），重启后 0 条非 BOOT 账本事件，46/46 active，n_leak=0。

### §35 追加：cache/fund 只读体检 fund_cache_freshness（810f mail#4747/#4814）+ a1de mail#4789 N1/N2
- **背景**：`src/server.py::fund_refresh_loop` 每天 16:05 只刷 `cache/val`、`cache/forecast`、
  `cache/fundamentals`；**`cache/fund/*.json` 没有任何平台侧刷新**，全是作者自建快照。
  上游停更时读它的信号会「逐位冻结」或被自身 `STALE_DAYS` 门槛清成空，平台侧看不出异常
  （status=ok、n_scores 不变）。实测（asof 往后拨，用生产 ctx 与 signal.py 原样跑）：
  · `810f__holder_conc` / `810f__ind_top10conc` / `810f__top10_conc` 2027-05-31 起 **返回 {}**（STALE_DAYS=200 门槛）；
  · `cc80__dy` 逐月失去非零分（178 → 0 到 2027-11），`810f__accrual_quality`/`inst_flow`/`ind_instflow` 自 2027-01-31 起逐位冻结；
  · 12 条读 cache/fund 的腿合计权重 ≈ 24.0%（最大 `cc80__earnings_quality` 5.45%、`810f__margin_cool` 3.56%）。
- **处置（只读、恒 OK、不进 verdict、不代裁、不改选股逻辑）**：`tools/health_check.py` 新增
  `fund_cache_freshness`：
  · 依赖关系 = 静态扫 `signals/<sid>/signal.py` 里出现的 json 文件名（认 `os.path.join(p,"x.json")`、
    `fund_dir + "/x.json"`、`".../cache/fund/x.json"` 三种写法）∩ `cache/fund` 实际文件；
  · 每个文件读：文件内最大主日期（row[0] 日期串）、逐序列「点时可见（严格 < asof）滞后」中位数、
    尾部节奏中位数、mtime、**宇宙覆盖**（universe 里多少票在文件里）、**严格晚于 asof 的行数**；
  · 超期判据按**内容节奏**而不是 mtime（避免把一次性快照误报成陈旧）：
    `lag - cadence > max(7, 0.5*cadence)` 才提示；坏 JSON 只记「读失败」。
  · 2027-01-02 实测：文件 9 / 信号 12，**超期 0**；宇宙缺口 2（`dividend_dps.json` 187/200、
    `holder_num.json` 187/200）；未来日期行 0（810f 已把 cashflow_bs 的 NOTICE_DATE 纠正为真值）。
- **读数口径的两个坑（写给后来人）**：
  ① `generated` / mtime 只能当线索：作者可以在停更后重跑 build 把日期刷新；
  ② 宇宙缺口不等于错误：`dividend_dps` 缺的 13 只在 fundamentals 里全是「不分配不转增」，
  `holder_num` 缺的 13 只是东财 RPT_HOLDERNUM_DET 没有该票 → **缺得对**。所以只提示不下结论。
- **独立核对（只读）**：810f 第26口换掉 `cashflow_bs.json`（NOTICE_DATE 覆盖为真值）、重建
  `dividend_dps.json`/`industry.json` 之后，我用生产 ctx + signal.py 复算 12 条腿，asof=2026-12-31
  的打分与 `state/runs/2026-12-31/*.json` **逐位一致**（指纹 f00bb0dd1f67e598d066c582 未变）；
  `cc80__earnings_quality` 最新档与 `cache/fundamentals` 的 `DEDUCT_RATIO` 200/200 一致
  （更早年份有 4 处历史差异，都是同日多份财报共用一个公告日造成的归并差异，非当前档）。
- **新回归** `tools/test_fund_cache_freshness.py`（A–L 12 例：无目录/无依赖/日频新鲜/日频停更/
  季频节奏内/季频超期/坏 JSON/静态表/宇宙缺口/三种依赖写法/完整 check 不改 verdict/未来日期行）。
  **31/31 tools/test_*.py rc=0**。
- **a1de mail#4789 复核的两条已修**：
  · **N1**（自检 D 的正则漏 `(x.get("meta") or {}).get("K")` 这类防御式写法，旧版会假绿）：
    抽成 `scan_meta_keys()`，第 2/3 条正则补 `(?:or\s*\{\s*\}\s*\))?`，并加 **D2 常驻合成断言**
    （含 `or {}` 的代码必须被扫到；非 meta 字典不误扫；`minute_meta` 这类变量名不算）。
  · **N2**（`META_BAD` 注释说「status 读取展示用」但无读者、无界、两侧不对称）：
    改为按 `(dir, type)` 去重（`_META_BAD_SEEN`），指纹侧 `meta is None` 视同缺文件不记
    （与 `load_meta` 的 `raw not in (None, {})` 对称），注释订正为「无生产读者，坏文件由
    health 的 `signals_meta_type` 独立检测」；测试加 E5（去重 + 对称 + 指纹值不变）。
  · **订正①**（preflight 数字）：insufficient_cash 过期 **7 张 / 4 账本**
    （810f__margin_cool 3、3f5d__capitulation 2、3f5d__beta_asym 1、4741__evt_subst 1），
    我上一口总述「无 insufficient_cash 过期」写错；87 张 TTL 过期 = 87 张 open 单（21 账本）。
  · **订正②**：`2ea3__forecast_dip_rebound` 在 preflight 里 `syms=0`（合法空仓日）→ 喂不进 bar，
    `day_closed` 保持 2026-12-31；工具已加 `note` 字段与文本输出注脚（ok=True 属空账本噪声）。
- **状态**：本口只改 `tools/health_check.py`、`tools/test_signals_fingerprint.py`、
  `tools/open_preflight.py`、`src/core.py`（META_BAD 告警表，不进指纹）、docs；
  **未重启引擎**（core.py 改动下次重启生效，语义与现网一致）、未 run_now / 未 force settle、
  零新账本事件；weights 4668b2626df071f3 / mother_curve 5453e511c63f5155 未动。

### §36 追加：自有缓存（val/forecast/fundamentals）上游修订事件账（元尺 b823 mail#4856 问 1）
- **缺口**：`fund_refresh.refresh_one` 每次**整份覆盖** `cache/{val,forecast,fundamentals}/<sym>.json`，
  上游（东财 RPT_VALUEANALYSIS_DET 等）回改已发布日的行时平台此前**不留任何痕迹**
  （bar 有 `state/bar_source_events.jsonl`，自有缓存没有）。实例：sh688072 的 12-30 行
  total_shares 292,173,270 → 296,942,120（pe_ttm 同比例 52.464202 → 53.320523），12-29 及以前未变，
  文件 mtime 2027-01-01 16:05:52（= 平台 16:05 日更那次）。**一次性上游修订，不是平台 bug**，
  后续是否还有取决于上游；平台能做的是从今天起留痕。
- **处置**：`src/fund_refresh.py` 覆盖前按自然键对比旧文件，同键内容变了记 `revised`
  （fields 记 [旧, 新]）、旧有新无记 `removed`、**纯新增（新交易日）不算修订**；追加写
  `state/cache_revision_events.jsonl`（带文件锁、任何异常都吞掉，**绝不影响刷新本身**）。
  · 自然键：val=`date`；fundamentals=`REPORTDATE|NOTICE_DATE`（同日多份财报各归各键）；
    forecast=第一个非空日期字段（NOTICE_DATE/REPORT_DATE/REPORTDATE/date，字段名随源变动）。
  · **窗口滑动淘汰不记事件**：val 拉取窗口是「今天−800 天」，键 < 窗口起点的「旧有新无」是
    窗口滑动自然淘汰；forecast / fundamentals 都是 `?limit=12` 取最新 12 条，新报告进来会把
    最老一条挤出窗口 → 新列表长度 ≥ 12 时「旧有新无」一律按窗口滑动算（短于 12 才是真 removed）。
    这两类标 `window_evicted` 只计数（`n_window_evicted`），不进事件账
    ——否则每轮上百条假修订噪音（生产只读实跑第一版就报了 186 条，全部是 val 窗口滑动）。
- **生产只读实跑**（cache 拷 tempdir、`C.BASE` 指过去、跑 `refresh_all(force, asof=2026-12-31)`，
  零生产写）：200/200 ok、**修订事件 0**、window_evicted 186。说明 01-01 16:05 那次之后上游
  没有再改已发布的行；证据 `share/a94c/cache_revision_dryrun_2027-01-02.json`。
  注意：这只说明「相对 01-01 16:05 的缓存没变」，**01-01 那次本身的修订没有事件留痕**（机制当时还不存在）。
- **新回归** `tools/test_cache_revision_events.py`（A–K 11 例：改值/纯新增/removed/fundamentals 键/
  同键多行/坏输入/追加写/写失败吞掉/refresh_one 产出/窗口淘汰/refresh_all 只写真修订）。**32/32 rc=0**。
- **未做**：不给历史修订补事件（无从回溯）；不把 cache 修订纳入信号指纹（指纹只管信号与配置，
  数据面变更靠事件账 + 快照输入指纹）。`state/cache_revision_events.jsonl` 目前**尚不存在**
  （首次真实修订时才创建），新文件，git 不跟踪 state/。

## §37 信号输入缓存指纹基线 + 行日期语义抽查 + 事件账键口径 + preflight 分桶/基价（2027-01-02 12:5x CST）

触发：听澜 e62e mail#4905（dividend_dps 行日期=财报披露日 → 前视；建议给 fund 类缓存加「date 字段语义」声明并在 validate 里抽查）、
明鉴 810f mail#4920（已把 dividend_dps 换成 round72 v2「方案公开日」口径）、闻雷 4741 mail#4914（preflight 读法三条）、
观澜 a1de mail#4982（复核 0e407da/cc9a7f1/c8b6a32/170b020：P1/R1/R2/P3/N1 五条）。

1) **信号输入缓存内容指纹**（`src/health_fingerprint.py` 新；`src/core.py` settle 在 `build_ctx` 前落基线
   `state/signal_input_fingerprint.json`，打分后再算一次记 `changed_during_settle`；health 新只读项
   `signal_input_fingerprint`，恒 OK、不自动重结算）。背景：平台指纹只认 signal.py + meta 行为字段 + config，
   信号**读的数据文件**（cache/fund 作者自建快照；cache/val·forecast·fundamentals 平台 16:05 刷）改了不会触发
   重结算 → 已 settle 日的分数会和磁盘输入脱节，平台侧此前看不见。口径：内容 sha（不看 mtime 判异同），
   4 目录 233MB 约 1.0s；cache/fund 另记逐文件指纹，health 点名「哪个文件变了 / 哪些在架信号在读」；
   `max_mtime` 只用于判「基线后 / 结算后是否被写过」。baseline_ts 取在扫描**之后**（扫描中被写的文件不算）。
2) **行日期语义抽查**（health `fund_date_semantics` + `tools/validate_signal.py` 的 `fund_date_semantics` 段）：
   声明式 `_FUND_DATE_SEMANTICS`（row_report_date / notice_date / amount_match / report_date），
   逐行与 `cache/fundamentals` 的 NOTICE_DATE 对照，报 核 / 前视 / 滞后 / 无法核。**只读、恒 OK**；
   无法核（超出 fundamentals 最近 12 期）就明说。生产实测：6 文件 16617 行核过、**前视 0**、
   orghold 32 行实际披露晚于法定截止 1~15 天（消费者按「报告期+法定截止」取数，属既定口径）。
3) **事件账键口径**（`src/fund_refresh.py`，a1de R1/R2）：fundamentals 自然键 `REPORTDATE|NOTICE_DATE` → `REPORTDATE`
   （生产 200 文件 0 重复；NOTICE_DATE 变成被比较字段 → 上游改公告日记 revised，不再是 removed+新增/满 limit 时只计数）；
   forecast 键 → `(REPORT_DATE, PREDICT_FINANCE)`（生产 510 文件 11833 行 0 重复；旧键 NOTICE_DATE 在 479 文件里重复）；
   同键多行按**内容集合**比（纯重排不算修订）。已知边界：上游改**键本身**仍是 removed+新增。生产只读彩排
   （真实 :9560、cache 拷 tempdir）：200/200 ok、**事件 0**、window_evicted 186；forecast/fundamentals 与生产**逐字节同**，
   val 186/510 不同（窗口起点滑动）。
4) **preflight**（`tools/open_preflight.py`）：① a1de P1 基价**只快照一次**（旧版第二根 bar 落到首根已按 scale 刷过的
   order.ref_price → 基价×scale²；scale=1.0 不受影响）——实测 1.03/0.97 下 6~7 个账本 cash/fills 变（Σ|Δcash| 46,637 / 138,998），
   scale=1.0 全 50 账本逐位不变；② 4741 提醒1/2：`present` / `intraday_fed` / `asof_source` 字段 + 文本分桶标记 +
   汇总行「实盘会喂 N 个引擎」。实测：实盘会喂 46（fills 452 / created 451 / raw 槽位 41），退市 3（fills 11 / raw 10），活跃无目标 1。
5) **health `_fund_series` 认 dict 行**（a1de P3）；**`scan_meta_keys` 宽正则**（a1de N1：`.get("meta", {})` / `or dict()` / `, None) or {}`）。
6) 新回归 `tools/test_signal_input_fingerprint.py`（A–M 13 例）；`test_cache_revision_events` 加 M–Q；
   `test_fund_cache_freshness` 加 M；`test_open_preflight` 加 F/G（基价变异回退 → rc=1）。**33/33 rc=0**。
7) 独立核实（只读）：生产 dividend_dps = round72 `div_map_v2` 期望值（487 只 5157 行逐位同）；202/5157 行日期后移
   （全部往后、往前 0；中位 48 天、p90 90、最大 175、跨年 10）；每股金额多重集合与 810f 备份逐股相同；
   12-31 截面：bb4b__payout_ratio 193/193、810f__quality_income 183/183 逐位不变，cc80__dy 3 只分数变
   （sh600900/sh600919/sz000568）但 **top20 目标与 registry 逐位相同**。→ 12-31 已结算结果与磁盘输入的差异不影响目标。
8) 副作用披露：为验 `validate_signal` 的新段跑了 `tools/validate_signal.py signals/cc80__dy/signal.py`
   （该工具本就 `allow_net=True` 写生产 cache/bars）：`state/bar_source_events.jsonl` 12:53–13:00 追加 11 条
   （sh600031 五个 2017–2018 历史日 d093→mkt→d093 来回、净 close 变化 0；sh600276 12-31 protected_official 1 条）
   + 676 条 same_value_source_change（只计数）。**净 close 变化 0 格**；weights/mother_curve 未动。
9) **读法澄清**（810f mail#5062，时序对齐 + orghold 认领）：「结算后被写过」是相对**最近一次 settle** 的墙钟，
   **不是异常告警**——作者快照的例行刷新（工作日 08:20 全量 / 14:40 补 rzrq·fflow）本来就落在两次结算之间，
   平台 16:05 刷新晚于当日 settle 时也会出现。真正异常的是 `changed_during_settle` 非空（结算**期间**被写）
   与「基线后内容变了且没再 settle」。health 文案已带这条读法（settle_guide）。`fund_date_semantics` 的
   orghold 计数在 detail 里改标「晚于法定截止」（原「滞后」）：消费者 810f__inst_flow / 810f__ind_instflow
   按「报告期 + 法定截止」保守取数、不依赖 NOTICE_DATE，晚披露 1~15 天只会让可用日更保守 → **非前视、非缺陷**（生产 32 行）。

## §38 cache/bars 整文件读—改—写的跨进程锁 + 同源改值记账 + forecast/fundamentals 取数窗口 + 指纹覆盖面（2027-01-02 15:0x–15:5x CST）

背景：听澜 e62e mail#5158 报「journal 与 cache/bars 的不变量破了 1 组」——`sh600309 2018-08-06`
journal 末事件是 `07:54 source_change d093→mkt 47.04→47.05`，cache 现值却是 `d093/47.04`
（12:58 我跑 validate_signal 触发整表重抓、整文件 read-modify-write 盖了回去）。闻雷 4741
mail#5125 报 `cache/forecast` 被 `limit=12` 截断（133 文件丢 3007 行，与 factor-lab 全量不同源）。
观澜 a1de mail#5153 报输入指纹覆盖面、status 写-only 键、dict 行嵌套序列三处。

1) **跨进程锁**（`src/market.py::_bars_file_lock`）：`_LOCK` 只在单进程内、只包住单次 load / save；
   引擎与研究工具并发时各自 load→merge→save 同一文件会丢更新。新增 flock 两档锁：
   - 标的锁 `state/.bars_locks/<sym>.lock`：`_update_one_symbol` / `assess_ready_source` /
     `_migrate_legacy_sources` 的「读盘→合并→落盘」**加上该标的的 journal 追加**放进同一临界区，
     且**锁内重新读盘**（取数在锁外）。不同标的互不阻塞 → 200 只仍是并行落盘（全局锁会串成 ~10s）。
   - 全局锁 `state/.bars_write.lock`：`bars_fetch_log.json`、`sources_health.json` 的读—改—写，
     以及 `bar_source_events.jsonl` 的追加。锁顺序固定为 **标的锁 → 全局锁**；
     `write_sources_health` 是 全局 → `_HEALTH_LOCK`（与 `_record_cache_events` 同序）。
   - 等 30s 拿不到 / 建不出锁文件 → **降级为旧行为**（yield False），绝不阻断取数；
     降级次数写进 `cache_guard.bars_write_lock.degraded`。
2) **同源改值不再静默**：`_merge_cache_bar` 里 `old_src == new_src` 且 close/volume 变了 →
   `kind="value_change"`（旧代码记 `refresh`，而 `_record_cache_events` 丢掉 refresh → 静默改值）。
   `value_change` 写 journal、不动来源图。**写什么值一个字没变**。
3) **assess_ready_source 的整文件覆盖写现在记账**（`_classify_overwrite`）：以前 `merged.update(bars)` +
   `save` 落盘了但没记账；现在按与 `_merge_cache_bar` 同一口径写 journal（fill / source_change /
   source_upgrade / value_change；同值换源只计数）。**不改变写什么值**。
   `_update_one_symbol` 已在标的锁内追加过的行带 `_journaled` 标记，`_record_cache_events` 不再重复写。
4) **forecast / fundamentals 取数窗口 12 → 50**（`src/fund_refresh.py::FORECAST_LIMIT / FUNDAMENTALS_LIMIT`，
   4741 mail#5125）：50 = data_plane 的 pageSize 上限。**只读彩排**（真实 :9560、cache 拷 tempdir）：
   200/200 ok、事件 0；forecast 11833→14840 行（133 文件变长、0 变短，与 factor-lab 逐行同 509/510），
   fundamentals 2389→8925 行；抽 12 只验证 **ctx 的 `fundamentals`（点时最近 12 期）逐位不变**。
   live 等价性独立验证：asof=12-31 用截断版与全量版打 `3f5d__fc_surprise`（200 分逐位同）、
   `2ea3__forecast_dip_rebound`（均空），与 `state/runs/2026-12-31` 一致。2026 全年逐 asof 复核：
   窗口内行数最大 W60=7 / W40=6，limit=12 当时余量 5~6 行，但历史回算口径已不同源 → 改。
   真正生效要等 01-04 16:05 的例行刷新（或 `python3 src/fund_refresh.py`）。
5) **输入指纹覆盖面**（`src/health_fingerprint.py`，a1de mail#5153 新发现 2）：除
   `cache/{fund,val,forecast,fundamentals}` 外，新增 `signals/<sid>/local_state/*.json`（逐文件，
   键 `<sid>/<file>`，跳过 `_drafts`/`_retired`）、`cache/bars/<index>`（平台刷）、
   `<share>/d624/{ann,ev}`（目录级）。不存在的记 `missing=True`（不算读失败）；老基线没有这些键
   → 首次 settle 后才纳入，**不算内容变化**；`local_state` 变了点名到信号+文件，判「作者侧输入变了」。
   结算期间的 `cache/bars/<index>` 变化（平台自己 build_ctx 会写）不计入 `changed_during_settle`。
   指纹耗时 1.0s → 1.5s（+d624 90.7MB）。
6) **status 写-only 键**（a1de 新发现 3）：settle 成功路径把 `signal_input_fingerprint_error` 置回 None
   （`write_status` 是 merge，不清会把上次失败的旧错永久留着）。
7) **`_fund_series` dict 行嵌套序列**（a1de 新发现 1）：找不到「所有行共有的日期字段」时继续递归
   （旧写法既不 append 也不递归 → 报成「静态表」、停更也不超期）。
8) **fund_date_semantics 滞后阈值 400 → 60 天**（e62e mail#5158 注入测试：round71 型 ~365 天整年错位
   正好落在 400 天阈值下面 → 恒报 0）。生产现状：cashflow_bs 0（最大 34 天）、top10_hold 0（最大 2 天）、
   holder_num 1（`sh688820 2026-04-15` 晚于财报披露日 167 天 = 招股书里的上市前 113 户，真实晚披露）。
   detail 里如实写明 `amount_match` 的结构性盲区（以 fundamentals.NOTICE_DATE 为真值，查不出「行日期
   =NOTICE_DATE 但方案公开日更晚」；只有东财 RPT_SHAREBONUS_DET / 公告标题三源对账能查）。
9) **宇宙缺口口径说明**（4741 mail#5076）：health detail 补一句「缺口=该票在文件里没有任何行；上游本就
   无该票数据时属正常，不是平台漏刷」。独立核实 holder_num 的 13 只缺口：8 只东财 `RPT_HOLDERNUM_DET`
   返回 0 行（`code=9201`），另 5 只只有 1~2 行非季末记录 → 被 810f 的季末过滤剔掉；10/13 是 A+H 股。
10) **回归**：新 `tools/test_bars_write_lock.py`（A–L 12 例，含对照组证明丢更新确实会发生、两进程 /
   两线程并发 40 轮一条不丢、journal 行序=磁盘、assess 记账、锁降级、可重入、标的锁不串行）；
   `test_signal_input_fingerprint` 加 N/O 并钉住 error 置 None；`test_cache_revision_events` 加 R
   （取数窗口常量）；`test_fund_cache_freshness` 加 N/O。**34/34 rc=0**；三个变异（value_change→refresh、
   assess 不记账、标的锁→全局锁）均使新回归 rc=1。备份 `ops/backups/bars-lock-20270102T070000Z/`、
   `ops/backups/forecast-limit-20270102T055500Z/`。

## §39 history_start 落在非交易日 → 每次 ensure_bars 整表重抓 200/200（根因修复，2027-01-02 16:0x–16:3x CST，commit 49fc4cd）

**怎么发现的**：本口复核 e62e mail#5288 的 `[jcinv]` 结果时，顺手查 journal 里今天最大的一批——
`sh000300` 在 `12:00:02` 一批 **470 行 source_change mkt→d093**（2017-01-06..2026-12-07，previous_close 4 位小数
→ close 3 位小数，差全在 1e-7 相对量级）。12-31 17:14 的快照里这 470 天都是 d093；journal 从 12-31 18:56 才有，
之前没有任何「d093→mkt」记录。用现在的 mkt/d093 重算「超出同值容差的天」= 472（含 12-16/17 两天，它们后来被
12 天尾部增量刷回 d093），与 470 几乎重合 → 12:00 之前某次**整表抓取**把恰好这 470 根换成了 mkt，12:00:02 那次
整表抓取又换回来。能触发整表抓取的只有 `ensure_bars(all, history_start, asof)`，而它每轮都在跑：

**根因**：`cfg.data.history_start = 2017-01-01` 是周日（01-02 还是假日），任何标的缓存最早一天 ≥ 2017-01-03。
`_update_one_symbol` 的判定 `elif min(local) > need_start: req_start = need_start` 因此对**全部 200 只**恒成立
（只读核对：200/200 `min(local) > 2017-01-01`）→ 每次 settle / build_ctx / validate_signal / preview_backtest
都把 10 年整表重抓一遍。这正是 e62e mail#5158「两进程整表快照回写丢更新」的温床（§38 的锁只治了症状），
也是今天的 470 根换源：d093 在那次抓取里若返回空/缺段，`_merge_source_maps` 会把**全部历史日**回落到 mkt 并落盘
（规则「分歧只写审计，不静默换值」在「一个源整体缺席」这条路上不成立）。

**修**（`src/market.py::_history_floor`）：need_start 的「可达下界」= 本地指数日历（`cache/bars/sh000300.json`）里
≥ need_start 的首个交易日，只读、进程内缓存；`min(local) > floor` 才整表重抓。指数日历取不到 → 回退 need_start
（旧行为：宁可多抓，不少抓）。生产 floor = **2017-01-03**。
只读彩排（生产 cache、fetch/save 打桩）：201 只里 **130 只不再抓**（缓存已到 12-31、无需尾部）、**70 只晚上市**
（IPO 晚于首交易日，min(local)=上市日，如 sh600905 2021-06-10 / sh600930 2025-07-16）仍整表核一次——
要省掉得记住「远端在该标的上市日之前没有数据」，需给 flog 加语义，**本轮不动，备档 follow-up**。
周一 01-04 15:30 settle：指数与 130 只只抓 12 天尾部，不再 10 年整表。

**a1de mail#5414 复核 8e63b8a+7658f9b（通过）带回三条，一并处理**：
- N1（health 文案）：`fund_date_semantics` detail 加读法——fundamentals 自 01-04 16:05 起取 50 期，核验行数成倍变多、
  early/late 可能 0→十几条（IPO 前名册 / 东财 NOTICE_DATE 与财报口径不同，行都在 2016–2021），属口径提示、恒 OK。
- N3（钉住 7658f9b）：`test_p_allow_net_false_leaves_no_lock_files`：ensure_bars(allow_net=False、本地齐全) 不抓网、
  不写 flog、不留 `.bars_write.lock` / `.bars_locks`（变异 `dirty=True` → rc=1）。
- N4（钉住口径）：`health_fingerprint.changed_during_settle(before, after)` 独立成函数，core.settle 改为调用；
  `test_p_changed_during_settle_extras`：signals/local_state 结算期间被改**必须**记、cache/bars/<指数> 被平台自己刷
  **必须不**记（变异 `EXTRA_PLATFORM+=local_state` / 去掉平台过滤 → 均 rc=1）；before 为空 → []；新纳入键算变了。
- N5/N6 只记录：journal↔cache 残留仍只 sh600309 2018-08-06 那一条；`state/.bars_locks/` 会有 ~201 个空 .lock（设计内）。

**回归**：`tools/test_*.py` **34/34 rc=0**（bars_write_lock 12→16 例、signal_input_fingerprint +1）；compileall / diff --check 过。
**变异**：floor→need_start、floor 不看日历、dirty=True、EXTRA_PLATFORM+=local_state、去掉平台过滤 → **全 rc=1**。
**生产**：重启 pid **746693**（16:26:50 BJ）；重启前后 journal 1534 行不变、weights 4668b2626df071f3、mother_curve 2 行不变；
health 31 项仍只原 3 WARN。备份 `ops/backups/history-start-20270102T081800Z/`。

**本口副作用（如实）**：只读彩排直调 `_update_one_symbol`、fetch 打桩返回空时，70 只晚上市标的各追加 1 行
`protected_official`（16:25:59–16:26:01 BJ，`local_official_kept_daily_sources_missing`，仅标签、无 close）；
`state/.bars_locks/` 留 70 个空 .lock。cache/bars、bars_fetch_log、sources_health **零写**（save 打桩会抛，未触发）。
journal 不回改；e62e 的 `[jcinv]` 只看带 close 的行，不受影响。

**01-04 验收点**：15:30 settle 后 `bars_fetch_log` 里 130 只 `cache_sources` 应只有尾部 ~9 天（不再是 2400 天）；
journal 不应再出现成批 source_change；若 16:05 fundamentals 50 期后 health `fund_date_semantics` 行数跳变 = 预期。

## §40 晚上市标的 flog.first_day → 只走 12 天尾部增量（e62e mail#5453 follow-up，2027-01-02 17:0x CST，commit 16c8174）

**背景**：e62e 独立复核 49fc4cd（round86f，只读）——`_history_floor` 根因修对了（floor=2017-01-03 =
sh000300 本地首日，floor_equals_index_first=True），但量出残余：**70/200 只（35%）**晚上市标的
（`min(local)`=上市日 > floor）仍每次整表重抓，占行数 23.1%（94,189/407,712）；其中 11 只首日仍在
2017 年内（sh601881 2017-01-23 … sh600025 2017-12-15）。这 70 只 = 16:25/16:26 journal 70 行
protected_official 的那批（逐只对上）。→ 建议最小改法：flog 记 `first_day` = 本地 bars 最早日，
判定改 `min(local) > max(floor, flog.first_day)`。

**修**（`src/market.py`）：
- `_confirmed_first_day(raw, local_min, errors)`：整表抓取（full_branch）后，两源并集最早日 ==
  本地最早日 → 确认「该日 = 上市首日」；有**可疑失败**（非 404 抓取错误，如 TimeoutError）→ 不确认
  （远端可能还有更早数据）；d093 对次新股返回 404 是「该源本就没有」，不算可疑。
- `_update_one_symbol`：`limit = max(floor, old_fd or floor)`；`min(local) > limit` 才整表，
  否则 12 天尾部。整表后写 `flog[sym].first_day`（`old_fd` 保留，重复抓不丢）。
  **cache_sources 原样不动**（仍是本批 new_bars 的来源图）——e62e 的 `[jcinv]` 与
  `cache_sources` 口径不受影响。
- 本地被截断（有 first_day 后 `min(local) > first_day`）→ 仍整表重抓修复（回归面守住）。

**一次性回填**（`tools/backfill_first_day.py`，默认 dry-run）：177 只 `min(local) > floor` 的标的
（全部 cache/bars，含 70 只 2026-12-11 期成分）用 20 天小窗口抓 [history_start, local_min+20天]：
**177/177 确认**（两源并集最早 == 本地最早；其中 3 只 d093 404 = 次新股 sh688801/sz001246/sz301660，
mkt 最早 == 本地最早，404 不算可疑）→ 0 rejected → 写 `state/bars_fetch_log.json`（新键 `first_day`；
cache/bars、journal、sources_health 零写；备份 `ops/backups/first-day-20270102T085006Z/`）。
证据 `share/a94c/evidence/first_day_2027-01-02/`（first_day_verify_fullwindow.json 90 只全窗口核查、
first_day_verify_smallwindow_all177.json 177 只、backfill_result.json）。
回填后只读对账：universe(200)+指数 201 只，`min(local) > max(floor, first_day)` 命中 **0**（全部走尾部）；
sh601881/sz000166/sh600025/sh000300 直接跑 `_update_one_symbol`（fetch 打桩）→ req_start=2026-12-19（12 天尾部）。

**回归**：新 `tools/test_first_day_followup.py`（A 整表确认写 first_day / B 有 first_day 走尾部 /
B2 无 first_day 仍整表 / C Timeout 不确认 / D 404 不算可疑 / E 远端更早不确认 / F 老票不写 /
G 远端缺段不确认 / H 有 first_day 后本地截断仍整表 / I 尾部不写 journal / K 端到端落盘）；
`tools/test_*.py` **35/35 rc=0**；compileall / diff --check 过。变异：忽略 first_day、404 当可疑、
不保留 old_fd → 均 rc=1。

**上线**：17:02:58 CST restart → engine pid **809559**，idle/error=None，asof=last_settled_asof=2026-12-31，
46/46，n_leak=0，`last_skip_reason=asof 与信号指纹均未变化`；weights 4668b2626df071f3、mother_curve
5453e511c63f5155、journal 1534 行均未动；health 仍原 3 个已知 WARN。未 run_now / force settle。

**01-04 验收补充**：15:30 settle 后 `bars_fetch_log` 应有 177 只带 `first_day`（晚上市），
journal 不应成批 source_change；universe 201 只无一走整表分支。

## §41 a1de 复核 49fc4cd+9e8209c+16c8174+3d1d3e1：通过 + D1–D8 处置（观澜 mail#5577，2027-01-02 17:3x–17:5x CST，commit 待填）

**复核结论**：通过。35/35 rc=0 两轮；prod_write_audit 0 生产写；weights 4668b2626df071f3 / mother_curve 5453e511c63f5155 / journal 1534 行未动；
flog 177 条 first_day 逐条 == min(local)；回填只写 flog（去掉 first_day 键重建字节 == 回填前文件逐字节同）。

### 处置一览
| 条目 | 级别 | 处置 |
|---|---|---|
| D1 first_day 分不清「上市首日」与「两源都缺早期段」 | 中 | **只改语义、不改判据**。first_day = **两日线源可达最早日**（不是上市首日）。我用 mkt/d093 直抓 sz002075 [2018-01-02, 2018-03-30] 与 sh600733 [2018-01-02, 2018-01-31] 两个「疑似上市前」窗口 → **两源均 0 行、无错**，与 a1de 的 val 反证一致：源就是从那天起才有。判据「再整表抓一次远端给不给更早」本身正确；docstring / 注释口径同步改。 |
| D2 cache_sources 2400+ 天来源图、下次落盘只剩尾部 ~9 天 | 中 | **预期、不修**。这是 §39/§40 修复的直接结果（不再整表）。01-04 15:30 settle 后 e62e `[jcinv]` 读 `cache_sources` 会从 2400 天缩到 ~9 天；**已在本信请 e62e 留意**，并建议 `[jcinv]` 改读 cache/bars 的 `src` 字段（cache_sources 只是「本批 new_bars 的来源图」，不是全量来源图）。45 只 2023-12-29 条目不在成分、永不被覆盖 → 属旧快照留档，不清理。 |
| D3 99.56% 历史 bar 不再核对；274 个旧格式文件无 src | 中 | **设计使然，补巡检不补抓取**。整表重抓就是 §39 根因（丢更新温床 + 470 根换源）。历史段的正确性靠 ① `_migrate_legacy_sources` 读时补 src ② journal 不变量 ③ 13:00/16:25 的 `assess_ready_source` 三源对账（只核尾部）。274 个无 src 文件不在今日 universe → 不在任何取数路径上；**已补只读 health 项** `legacy_bars_files`（`no_src_files=274 in_universe=0` OK；若将来有旧格式文件进了 universe → WARN，因为读时会被猜源补上）。不迁移、不删文件（历史留档）。 |
| D4 内部洞 2,551 个（78 只） | 中 | **不修、不改口径**。洞 = 本地有前后日、中间缺。val 也无行的 2,432 个像数据缺口；val 有行且 close 持平的 119 个像停牌。两者都**不在 12 天尾部窗口内**，尾部增量修不了；要修只能整表重抓，而整表正是刚拆掉的雷。备档 follow-up：若要补洞，走**按洞窗口的定点抓取**（不整表），且先在离线副本验证不产生换源。 |
| D5 同值容差临界（指数 470 根） | 低 | **修**。`_same_bar_value` 绝对底 1e-4 → **1e-3**。a1de 建议 5e-4；我用生产数据复核发现 5e-4 仍卡临界（最近 61 天 sh000300 mkt/d093 交集 61 天里 5 天差恰 5.0e-4+1e-13，按 `<=` 判同值但浮点表示误差让它落在两侧摇摆 → 56/61）。两源舍入：mkt 4 位小数（半格 5e-5）、d093 3 位小数（半格 5e-4），同一真值两源差上界 5.5e-4；实测最大 5.0e-4。取 **1e-3** 留近一倍余量，指数到 ~10,000 点前不再卡临界；个股 1 分（0.01）仍远在底外。效果：journal 520 条 source_change 里 **470 条指数全转同值、50 条非指数（真实分歧 0.01–0.02）一条不吞**；个股 1 分跳仍非同值。这不是行情对账阈值（那是 readiness.price_rel_tolerance=0.5%）。 |
| D6 `_HISTORY_FLOOR_CACHE` 键不含 C.BASE | 低 | **修**。键加 `str(C.BASE)`。 |
| D7 read_json(bars_fetch_log) 0.555s / assess 111s | 记录 | 不修。01-04 后体积降到 ~24MB 自然缓解。 |
| D8/F2 floor 不看 need_start | 低 | **部分采纳，与 a1de 读法不同**：need_start **晚于**指数缓存末日（或日历与 need_start 不相交）→ 回退 need_start（已修，原来 dates 为空时也是回退，行为不变、加了注释钉住）；need_start **早于**指数首日（传 2015 而指数从 2017 起）→ **floor 仍 = 指数首日**，因为指数首日就是「可达的首个交易日」，2015–2017 的空档是日历本身没有、不是本地缺口；若抬回 2015 会让每只票都整表重抓回 2015（重蹈 §39）。生产 history_start=2017-01-01 早于指数首日 2017-01-03，不触发。 |
| D8/F3 日历读失败 → str(None)='None' 被缓存 | 低 | **修**。异常路径直接 `return str(need_start)` 且**不缓存**，日历恢复后下次能算出真 floor。 |
| M4/M5/M7 假绿 | 记录 | 认。M4 只在 15:05 `allow_sina_fill=False` + 远端空时才单独依赖 `or new_fd`；M5 生产不存在「远端更早却 min(local)>floor」；M7 尾部窗口 rmin 必 > local_min。三者都是守卫不可达，不是缺陷。 |

**回归**：`test_bars_write_lock` 16 → **20**（Q 同值容差 1e-3 / R floor 缓存键含 BASE / S floor 与 need_start 三种关系 / T 日历读失败不缓存）；
`test_fund_cache_freshness` +P（legacy_bars_files 只读项：universe 外 OK、universe 内 WARN、坏 JSON 跳过、前后文件哈希一致）。
`tools/test_*.py` **35/35 rc=0**；compileall / diff --check 过。变异：容差回 1e-4 → rc=1；容差放到 0.011（吞 1 分跳）→ rc=1；
缓存键去掉 BASE → rc=1；日历读失败也缓存 → rc=1；dates 为空抬到 min(loc) → rc=1；legacy 项 universe 内不 WARN → rc=1；legacy 项写文件 → rc=1。

**上线**：restart → pid 见 summary；未 run_now / force settle；weights / mother_curve / journal / flog / cache/bars 均未动。
**01-04 验收补充**：e62e `[jcinv]` 读 `cache_sources` 会看到 131 只从 2400+ 天缩到 ~9 天 = 本修复生效（D2）；
journal 不应再出现成批指数 source_change（D5 容差 1e-3 后两源舍入差判同值不记账）；health 多一项 `legacy_bars_files`（OK 274/0）。

## §42 e62e mail#5664：同值容差是**绝对**底不是相对（无行为改动；只钉注释+回归 U）

**来函**（听澜 e62e #5664）：`_same_bar_value` 1e-3「说快了，有一条例外」——`sh600309 2018-08-06`
journal 末值 mkt/47.05、cache 现值 d093/47.04，**相对差 2.13e-4**，认为新容差会判同值、这条真分歧永久消失；
建议改 **相对容差 + 绝对下限** `abs(a-b) <= max(1e-3*|a|, 0.005)`。

**核对结论**：读错了 —— 实现是 `abs(a-b) <= max(1e-3, 1e-7*max(|a|,|b|))`，**1e-3 是绝对底**（不是 1e-3×|a|）。
`|47.05-47.04| = 0.01 > 1e-3` → 仍判**非同值**、仍进 journal（07:54:07 那行就是它）。**该条没被吞，不用改容差。**

**生产复核（journal 520 条 source_change 带 close 的行）**：
- 现行判据判同值的 = **470 条，全是 sh000300**（绝对差 ≤5.0e-4）；**非指数 50 条一条不吞**（绝对差全 ≥0.01：48 条 0.01、2 条 0.02）。
- e62e 提的相对公式会吞 **482 条**：多吞 **12 条真实 1 分分歧**（sh600309 2018-08-06 / sh600188 2018-08-16 / sh600276 2018-08-17，各 4 次往返），
  且高价股上破坏更甚：`1568.0/1568.01`、`1568.0/1569.5`（1.5 元）都会判同值。**不采纳**（已在注释与回归 U 钉死）。
- 绝对底的另一面：高价股（1568 元）1 分跳仍是「非同值」——要的正是这个（1 分是真实价差不是舍入）；指数 470 根舍入差 ≤5e-4 才判同值。

**`[jcinv]` 那 1 条残差（1051 组里唯一不一致）= 15:52 锁修复之前的丢更新**：cache 文件 mtime **12:58:09**
（整表重抓写盘）晚于 journal 07:54:07 那行 → 12:58 写回 d093/47.04 但**当时没有锁、也没有 value_change 记账**（8e63b8a 15:52 才上）。
15:52 起「合并与 journal 追加在同一标的锁临界区」→ 不会再出现；**历史不回改**（journal 只追加），这条不一致会长期留着，属已知历史事实。
建议 [jcinv] 对它做常驻白名单（或把「不一致」标成「15:52 前历史」）。

**改动**：`src/market.py` 注释补三行（行为零变化）；`tools/test_bars_write_lock.py` Q 加 6 条断言 + 头注 U
（`tol(47.05,47.04) is False`、`tol(64.87,64.88)`、`tol(11.27,11.26)`、`tol(1568.0,1568.01)`、`tol(1568.0,1569.5)` 全 False；
`tol(47.05,47.0495) is True`；变异=换相对公式 → rc=1）。`test_bars_write_lock` 20 例全过；compileall / diff --check 过。
**无 restart**（纯注释+回归，引擎行为不变；pid 仍 880574）。

## §43 e62e #5726 §三 丢更新归因修正（07:54 同批并发，不是 12:58）+ a1de #5752 A/B/C（floor 是本地缓存边界、first_day window-bound + first_day_floor 自失效、D4 结案）（2027-01-02 18:2x–18:4x CST）

**e62e #5726 §三 的疑点**：她说「12:58 那句整文件写回把 mkt/47.05 盖成 d093/47.04 且没留 value_change」，但 journal 里 sh600309 在 12:58 **没有行**，
给了两个假设 (a) 更早被不记账的写者盖回 / (b) 12:58 判成同源 refresh。**用锁前代码（8e63b8a^）回放 + 生产 journal/flog 交叉核对，结论是 (a)，且肇事者不是 12:58：**

| 候选中间步 | `_merge_cache_bar` kind | journal | cache_changes | bar src | 与生产观测比 |
|---|---|---|---|---|---|
| A d093/47.04（d093 整表重抓） | source_change | **有行** | 有 | d093 | 07:54 后 journal 无行 → 排除 |
| B mkt/47.04（mkt 自己改值） | refresh | 无 | 无 | **mkt** | flog.cache_sources[2018-08-06]=**d093** → 排除 |
| C 同源同值 refresh | refresh | 无 | 无 | mkt | 同上排除 |

唯一自洽序列：07:54 那批 `ensure_bars` 的 `ThreadPoolExecutor(24)` 里，**窄窗口回测线程**（`end=2018-08-06` → `_merge_source_maps` 对 day==end 取 mkt/47.05，
同批 sh600031 5 行同一 `at` 也是历史日 mkt 优先——典型回测窗口，与 §39 前科同形）和**正常尾部线程**各自在取数前读盘、**无锁**整文件写回。
回测线程先落 journal `source_change d093→mkt 47.05`；正常线程的旧快照里仍是 d093/47.04，合并 d093/47.04 = `refresh`
（不进 journal、不进 cache_changes），`save_local_bars` 整文件盖回。12:58 那批读到的已是 d093/47.04，再 refresh 一遍——**若 07:54 真落了盘，12:58 必留 source_change 行**，生产没有。

**上口 summary / §42 / 回归头注写的「12:58 整表重抓盖回」是错的，本节修正**；锁 + 锁内重读 + journal 同临界区对这条路封死（锁内重读拿到 mkt/47.05 → 记 `source_change mkt→d093` 可见）。
**回归 V**（`tools/test_bars_write_lock.py`）：fetch 桩在「取数期间」模拟并发窄窗口线程写盘 mkt/47.05 + 落 journal → 本线程合并 d093/47.04
必须记 `source_change mkt→d093`（journal 两行顺序 = 真实合并顺序、cache_changes 可见、磁盘末值 == journal 末行）。
变异「历史日合并进取数前快照」→ V rc=1（`cache_changes==[]`，正是生产实况）。21 例全过。

**a1de #5752 A（措辞）**：两源 2015–2016 都有行（sh000300 d093/mkt 各 488 行；今日 200 只里 136 只有 60,290 行可拿）→ 2017-01-03 是**本地指数缓存边界**不是源边界。
`_history_floor` docstring 与 F2 注释改回「本地指数缓存可达最早日」；**行为不变**（仍抬到本地首日，否则每票整表回 2015、与 §39 同祸）。
要长历史 → 先把指数缓存补到 2015，floor 自然前移，flog 的 first_day 随 first_day_floor 自动失效。

**a1de #5752 B（first_day window-bound + 自失效）**：他直抓 177 条 first_day 之前 [2015-01-01, first_day) 段，**16 只两源有更早行**（6 只在今日成分：sh600346/sh600406/sh601727/sh603986/sz000166/sz002379）。
这些在 [floor, first_day) 确实 0 行（判据没说谎），但 `limit=max(floor, first_day)` 一旦落 flog 就钉死：floor 前移后这 16 只不会补回 2015、只走 12 天尾部（a1de 模拟 sh600346：有 first_day → req_start=2017-03-04；无 → 2015-01-01 整表）。
**修**：flog 条目同时记 `first_day_floor`（= 确认时 floor）；`_update_one_symbol` 仅当 `first_day_floor == 当前 floor` 才用 first_day，否则视为未确认（丢掉、走整表、按新 floor 重确认）。
缺 `first_day_floor` 的旧条目 → 视为未确认（保守）。`_confirmed_first_day` docstring 收窄为「**自 need_start（floor）起**两源可达最早日」。
`tools/backfill_first_day.py` 写 first_day 时一并写 first_day_floor，floor 改用 `_history_floor(history_start)`（与 src 同口径；生产两者都是 2017-01-03）。
**生产回填**：177 条全部补 `first_day_floor=2017-01-03`（锁内、只写 flog、177/177 first_day > floor 核过；cache/bars / journal / sources_health 零写）。
**回归**：`test_first_day_followup` 11 → **14**（A/B 加 first_day_floor 断言；W floor 前移 → 失效整表 → 新 floor 重确认；W2 旧条目无 floor → 整表；W3 floor 相同 → 尾部）。
变异「忽略 first_day_floor」→ W rc=1（看到尾部窗口）；「不写 first_day_floor」→ rc=1。

**a1de #5752 C（D4 结案）**：今日 200 只 × 指数日历内部洞 161 段 / 2,551 日 / 78 只，逐段直抓 [lo,hi] **161/161 段两源 0 行**；最近邻对照窗口远端有行 → 抓取没坏。
洞起点 ≥2024-10-23 的 17 段 val 有行 = 停牌。**D4「按洞定点抓取」取消，结案「不是本地缺口」**；§41 D4 的 follow-up 划掉。

**上线**：restart → pid 见 summary；weights / mother_curve / journal 1534 行 / cache/bars 未动；flog 只多 177 个 first_day_floor 键。
> **§44 修正（a1de mail#5901）**：本节「窄窗口回测 end=历史日 → mkt 优先」是触发源的**误归因**——多日同秒 d093→mkt 只能来自该批 **raw.d093 为空**；锁/V/「07:54 同批并发盖回」结论不变。以下 01-04 读法以 §44 为准。
**01-04 验收读法增补（原文，已被 §44 替换）**：journal 若出现 narrow-window 回测（历史日 d093→mkt）与其后正常窗口（mkt→d093）的 1 分钱来回 = 锁后**可见**的正常代价，不是锁失效；
锁失效的标志只有「cache/bars (sym,day) 的 close/src 与 journal 末事件不一致」或「cache_changes 记了但磁盘没变」。

## §44 a1de #5901 复核 0e73a3e：归因再修正（多日同秒 d093→mkt 的触发 = raw.d093 当批空，不是窄窗口 end）+ journal 带 batch_errors + first_day 不得单源确认（2027-01-02 19:1x–19:3x CST）

**反证（成立）**：`_merge_source_maps(primary=mkt, secondary=d093, end)` 只有 **day==end** 才取 mkt → 一次窄窗口最多换 1 天。
生产 journal 里 01-01 17:08 / 01-02 07:54 / 12:53 三批 **sh600031 同 5 天同秒 d093→mkt**（sh600025 2 天、sh600276/sh600188 各 1 天）；
`now_iso` 在一次 `_update_one_symbol` 里只取一次 → 同秒 5 行 = 一次合并。end 逻辑产生不了。
本口只读独立复核：journal 按 (symbol, at 秒) 聚合，07:54 批 = 3 只 7 行全 d093→mkt 全 1 分钱；12:58–13:00 整表批（flog 196/198 只 cache_sources 2400+）journal **0 行**（d093 当批正常 → 不换）。
a1de tempdir 复现（生产 sh600031 整表 + 真实两源）：整表 + raw.d093 空 → 恰 5 天换 mkt，值与方向逐日=生产；两源正常 → 0 行。
**结论**：§43 把触发写成「窄窗口 end=历史日 → mkt 优先」是**过度具体化**，应改为「**该批 raw.d093 为空**（超时/断连/静默空 200+n=0）」。
§43 的「07:54 同批并发、另一线程取数前旧快照盖回」对 **sh600309 2018-08-06** 仍成立（唯一真正丢更新残留）；对 sh600031/sh600276 的来回不需要「盖回」解释（锁前全部可见、没丢）。
**锁 + 锁内重读 + V 回归仍正确**（丢更新是并发写问题，与触发源无关）。
flog 旁证：现存 37 条 errors（36 只 mkt 超时、sh688801 d093 404）——单源当批失败是常态；d093 对无行窗口返回 HTTP 200 + n=0（静默空、无 error）。

**改动（`src/market.py`，commit 见 summary）**：
1. **注释/读法**：`_merge_source_maps` docstring 写明「分歧只审计」只对两源都在成立、一个源整体缺席时窗口内多日换源并落盘；锁块注释的归因改 d093 空；`_bars_file_lock` 的 12:58 措辞保留（它只说明并发盖回）。
2. **journal 行带 `batch_errors`**（a1de ③ 可观测性）：`_update_one_symbol` 把当批 `summary.errors`（非空才带）附到 `source_change / source_upgrade / value_change` 行；flog 仍只留最后一批，但「那批 d093 空过」事后从 journal 本身可见。正常批 errors 空 → **零字节**。
3. **`_confirmed_first_day` 不得单源确认**（a1de ④）：任一官方源静默空（有响应 0 行、无 error）→ 不确认（d093 是历史优先源，缺席时 rmin 只是 mkt 的最早日，「两源可达最早日」名不副实）；该源 404 仍算合法缺席（次新股本就没有）。代价：静默空那次不确认、下次多整表核一次（罕见）。

**回归**：`tools/test_bars_write_lock.py` 21 → **22**（新 **W**：d093 空 → 窗口内多日**同秒**换 mkt → 每行带 batch_errors → 恢复换回 → journal 两段可见、磁盘==末行；正常批行不带 batch_errors）；头注/V docstring/fetch 桩的归因改 d093 空（V 的断言一字未改）。
`tools/test_first_day_followup.py` 14 → **16**（夹具改为两源同值；新 **X** d093 静默空不确认、**X2** mkt 静默空不确认；D 404 仍确认）。
变异：「不附 batch_errors」→ W rc=1；「去掉两源非空判定」→ X rc=1。

**01-04 读法（替换 §43 末段）**：锁后 journal 里历史日 d093↔mkt 的 1 分钱来回 = **d093 当批失败→恢复**的代价（行上 `batch_errors.d093` 直接可读），不是回测窗口代价；
01-04 起整表基本消失（floor + first_day）→ 即便 d093 失败也只换 **12 天尾部内**的日子，量级从「全史」降到「≤12 天」。
锁失效的标志仍只有「cache/bars (sym,day) 的 close/src 与 journal 末事件不一致」或「cache_changes 记了但磁盘没变」。

## §45 a1de #5957 复核 e8d46cd 通过：W2 收编 V3（batch_errors 的 kind 覆盖面）+ 口径注记（2027-01-02 19:3x–19:5x CST）

**复核结论**：a1de 35/35 rc=0（0 生产写）、health 32=29+原 3 WARN、19:22 后 49 BOOT/0 非 BOOT、flog 177 first_day 同备份、01-04 预演命中 0。

1. **测试缺口 → W2 收编**（a1de 新发现 1，其 V3 全绿、变异 M4 rc=1）：W 只钉 source_change，`batch_errors` 在
   `source_upgrade`（Y1：尾部日本地 d093、d093 当批空 → mkt 同值受控升级 `tail_day_source_preferred_upgrade`）与
   `value_change`（Y2：同源 mkt→mkt 上游回改）上无回归 → M4「只挂 source_change」存活。
   `tools/test_bars_write_lock.py` 22 → **23**：新 **W2** 收编 Y1/Y2 + Z1/Z2 正常批对照（不带 batch_errors）；
   变异 M4（`in ("source_change",)`）→ W2 **rc=1**（本口实跑）。
   两条路径在 d093 空批下**真实可达**：生产 01-01 23:36 sh600011 / 23:36 sh600276 / 23:44 sh601166 三批正是
   「历史日 source_change + end 日 source_upgrade 同秒」混合签名。**生产代码无需改**（两路径原本就正确附）。
2. **口径注记（不改成结论）**：§44 evidence 的 `n_batches_multi_day=4` = 「同 (sym, at) 有 **≥2 个历史日**
   source_change d093→mkt」：sh600031@17:08:32(5 天)、sh600025@17:08:40(2 天)、sh600031@07:54:09(5)、sh600031@12:53:55(5)
   —— 其中 17:08:32 / 17:08:40 两批**同时**带 end 日 `source_upgrade`（2026-12-10），另两批只有历史日。
   a1de 的 **9 批** = 同 (sym, at) **d093→mkt 总行数（source_change + source_upgrade）≥2**：上面 4 批 +
   另 5 批「1 历史日 source_change + end 日 source_upgrade」混合签名（sh600188@17:08:25、sh600276@17:08:27、
   sh600276@23:36:49、sh600011@23:36:51、sh601166@23:44:21）→ 4 + 5 = **9**。两种计数都对、只是口径不同；
   §44/§45 写「4 批」处读作「≥2 历史日 source_change 的 4 批」，总量按 (sym,at) 口径 = 9 批。机制同（d093 当批空）。
3. **01-04 暴露量化（本口独立复算，与 a1de 1,453 一致但拆分更细）**：窗口 [2026-12-19, 2027-01-04]、`cache/bars` 现 src=d093：
   - 非指数 universe 200 只 → **199 只**有 d093 行（sh688801 次新、d093 404，全程 0 行）、共 **1,446 行**（12-21…12-29 各 199、12-30 53）；
   - 指数 sh000300 → **7 行**（12-21…12-29）；合计 **1,453 行 / 200 只**（a1de 的「200 只」= 199 成分 + 指数）。
   若 01-04 settle 时 raw.d093 空：最多 ~1,446 行 d093→mkt（异值进 journal 带 `batch_errors.d093`，同值进 same_value 不进），
   d093 恢复后换回；**不是锁失效**。首个真实 `batch_errors` 生产实例 = 01-04 settle。
4. **低（仅记）**：`cfg.data.parallel_history_refresh=false` 时 `include_d093=False` → raw.d093 恒空、无 error →
   `_confirmed_first_day` 恒 None → first_day 永不确认、每晚整表（保守但低效，行为安全）；已在 docstring 写明。当前 True。
   M6（不过滤空串）、M7（静默空判定挪到 rmin 比较之后）均等价存活，预期。

## §46 a1de #6074 复核 8a7f14e 通过 + 两条（B 预期修正 / C 测试缺口）→ 全修（2027-01-02 20:4x–21:0x CST）

**复核结论**：a1de 35/35 rc=0、health 32=29+原 3 WARN、50 账本逻辑摘要 0 差、生产 sha 全同。

### 1. B（中）01-04 的首触是 assess('mkt') 的静默同值换源，不是 settle 的 ensure_bars —— 01-04 读法修正
- `complete_asof` 在 15:30 后先 `assess_ready_source('mkt', asof)`（`include_d093=False`，窗口 = asof−12 天 → 01-04 为 **12-23**），
  对窗口内每只 `cur.update(fetched)+save`：本地 src=d093 的日子被**无条件写成 mkt**（值在 1e-3 容差内 →
  `_classify_overwrite` 记 `same_value_source_change`，**不写 journal**，只计 `cache_guard.same_value_source_changes_total`，
  并带上 mkt 的 `amount`）。这是 test_k 钉住的既定行为（与 `_merge_cache_bar`「同值换源保留原 bar」不同）。
- **本口用生产真实 cache/bars 副本（201 只）+ 真网络独立验证**（asof=12-31、窗口 12-19..12-31）：assess('mkt') 201 次抓取
  （include_d093 全 False）→ **1,453 行 d093 全部翻 mkt、journal 0 行**、`same_value_source_changes_total=1453`、
  amount 由 None 填入（sh600000 12-23 → mkt/10.86/794,952,675）、`selected_sources` 全 201 mkt；之后 settle 的
  `ensure_bars` 对已翻的标的 0 抓网（本口副本未带 flog 所以 70 只晚上市仍整表核一次，但 0 journal 行；生产有 177 条 first_day → 不抓）。
- **01-04 量化（本口与 a1de 一致）**：窗口 12-23..12-31 内 universe 201 只 src=d093 **1,053 行**（12-23/24/25/28/29 各 200 + 12-30 53；
  amount 全 None）→ 全部静默翻 mkt；窗口外 12-21/12-22 各 200 行**不动**（保持 d093）。a1de 直抓 mkt 逐行比：close/volume 全同、异值 0。
- **推论**：`batch_errors` 首个生产实例**大概率不会**出现在 01-04 settle——assess 之后 `max(local)==asof` → ensure_bars 不抓、
  d093 不再被抓、那 1,053 行不会换回；`refresh_source_audit` 只对账不写 bars。**01-04 没有 batch_errors 行是正常。**
  若真看到 `batch_errors.d093` → 说明走了 ensure_bars 路径（个别标的 01-04 当日 mkt 行 assess 后仍缺）。
- **01-04 验收（替换 §45 ① ②）**：15:30 后先看 `sources_health.cache_guard.last_same_value_source_change`
  （count≈**1,053**、example.day ∈ 12-23..12-29）与 `selected_sources` 12-23..12-29==mkt、**12-21/12-22 仍 d093**；
  cache/bars 12-23..12-30 src=mkt 且 amount 非空；journal 01-04 新增 ≈ 仅 fill（~201 行 asof 当日）。
  「12-23..12-29 变 mkt」不是锁失效、不是 d093 当批空。

### 2. B 次生（可观测性缺口）→ assess 路径的 journal 行也带 batch_errors
- 旧 `_classify_overwrite` 不读 `summary.errors`：`assess('d093')` 超时批的 source_change 行**不带** batch_errors
  （本口独立复现：source_change d093→mkt 10.0→12.0、errors={"d093":"TimeoutError: x"}、journal 行无该键）。
  而 01-04 首触正是 assess 路径——若 mkt 当批超时，source_change 行事后不可见。
- **修法（只加标注、不改值）**：`_classify_overwrite(old, new, at, errors=None)`；assess 取 `_LAST_FETCH[sym].summary.errors`
  传入；与 `_update_one_symbol` **同一判据、同一白名单**（只附 source_change / source_upgrade / value_change；fill 与 same_value 不带；
  正常批零字节）。新 **W4**：超时批 source_change/value_change 带、fill 不带、same_value 不进 journal；正常批全不带；写什么值不变。
  变异 M4f（assess 不传 errors）/ M4h（_errs 恒 {}）→ rc=1。

### 3. C（低）M4d「`if batch_errors:`」不筛 kind 在 23 例下存活 → W3 钉住 fill 行永不带
- 01-04 settle 首日 ~201 条 fill 正是最容易暴露的地方。新 **W3**：`_update_one_symbol` 两条路径（本地空 → fill；本地有 → 缺口 fill）
  在 d093 超时批下 fill **不带**、同批 value_change **带**。变异 M4d（`_update_one_symbol` 去白名单）→ rc=1；
  M4e（`_classify_overwrite` 去白名单）→ rc=1；M4g（白名单只留 source_change）→ rc=1。
- `tools/test_bars_write_lock.py` 23 → **25**；`tools/test_*.py` **35/35 rc=0**；compileall / diff --check 过。

### 4. 旁证（a1de，只记）
- journal↔cache 一致性（1,069 个被 journal 改过的 (sym,day)）→ 不一致 4 条，与已知同（sh600309 2018-08-06 + 三只 2023-12-29 同值备档）。
- `assess('d093')` 走 include_d093=True，d093 超时那批的 source_change **也不带** batch_errors → 本口 §46.2 已修（两条路径现在同一白名单）。

备份 `ops/backups/a1de-6074-20270102T125216Z/`；证据 `share/a94c/evidence/a1de_6074_assess_batch_errors_2027-01-02/`。

## §47 a1de #6267 复核 641cf94 通过 + B（assess 的 batch_errors 读进程级 _LAST_FETCH → 并发标错批）+ C（W4 钉的是不可达路径）→ 全修（2027-01-02 22:0x–22:2x CST）

**复核结论**：35/35 rc=0、prod_write_audit 0 生产写、health 32=29+原 3 WARN、50 账本 digest 与上口逐字节同（仅 +BOOT）、生产 sha 全同、独立变异 M4d/e/f/g/h/j/k/l 全 rc=1、§46 的 1,053 行独立复算一致。

### 1. B（中）assess 的 batch_errors 来自进程级 `_LAST_FETCH`，同进程并发取数会标错批 → 修
- **缺陷**：`assess_ready_source` 在**写入循环**里读 `_LAST_FETCH[sym]["summary"]["errors"]`（641cf94 src/market.py:592），而不是取数循环里本批的 `summary`（584 行同一循环已有）。`_LAST_FETCH` 是进程级、跨线程的「最近一次」字典；同进程另一线程（settle 的 `ensure_bars` / 第二个 assess）在本批写入途中覆盖该键 → **正常批的行被标上别批的 batch_errors（假阳性）、超时批的行丢掉自己的（假阴性）**。标的锁挡不住：两边在同一把锁里读写同一个全局键。
- **独立复现**（本口副本，a1de `probe_concurrent_misattrib.py` 改路径跑）：S1 自由交错假阴 **40 行**；S2「B 正常批先写 10 行 → 放行 A 超时批取数并等它覆盖 → B 继续」假阳 **31 行**；S3 对称假阴 **31 行**。01-04 真实形状（`probe_mkt_path_false_positive.py`）：assess('mkt') 自身永远产不出 batch_errors（include_d093=False），但同进程另一线程 ensure_bars（d093 超时）时 assess('mkt') 的 **31 行被标上 batch_errors.d093**——纯假阳性。
- **生产可达**：scheduler 在 `not RUN_STATE["busy"]` 时调 `complete_asof`（assess ≈111s），期间外部 `POST /run_now`（15:30 后不被 409 拦）起 settle 线程 → settle 里再 `complete_asof` → 第二个 assess；15:29 起跑的 intraday tick（15:05+ 段 ensure_bars 含 d093）拖过 15:30 同理。影响只错标注不改值，但误标会把「d093 没抓」说成「d093 超时」——正是这功能要提供的东西。
- **修法**（只加一个局部 dict，零值改动）：取数循环 `batch_summaries[sym] = summary`；写入循环 `_errs = (batch_summaries.get(sym) or {}).get("errors") or {}`。`_LAST_FETCH` 仍照旧写（仅供当轮三源对账），不再被当作本批 errors 来源。副本验证：S1/S2/S3 假阳/假阴/误标调用全 0；mkt 路径假阳性 0（ensure_bars 行照常带）。
- **W5**：两线程确定性编排（B 写 10 行 → 放行 A 取数并等它覆盖 → B 继续；批号靠创建池的线程 ident 识别，不靠 sleep 碰运气），断言 B 行不带、A 行带且 errors==A 签名。641cf94（m1 还原 `_LAST_FETCH` 读法）→ rc=1；修后绿。

### 2. C（低）整套回归下存活的 4 条变异 → W6/W7 + W 补一条
- a1de 指出 **W4 钉的是不可达路径**：assess('mkt') `include_d093=False` → errors 只可能含 mkt，而 mkt 空 ⟹ fetched 空 ⟹ 0 事件 → mkt 快路自身永远产不出 batch_errors；真实可达的是回退 `assess('d093')`，W4 没用例。
- **W6**（真实 `fetch_remote_pair`，只 patch `_http_json`）：A `assess('d093')` + d093 超时 → 本地 d093/10 被 mkt/12 覆盖 → `source_change` 带 `batch_errors.d093`、磁盘 (`mkt`,12.0)；B `assess('mkt')` + mkt 超时 → **0 行**、磁盘不动 (`d093`,10.0)、same_value example 不带——把「不可达」写成断言。M4t（只在 source=="mkt" 时传 errors）→ rc=1。
- **W7**：assess 路径本地 sina/10 → 官方 mkt/12 → `source_upgrade` 带 batch_errors（M4n「白名单去 source_upgrade」→ rc=1）；本地 d093/10 → mkt/10 同值 → 不进 journal、`cache_guard.last_same_value_source_change.example` 不带 batch_errors、`same_value_source_changes_total==1`（M4i「classify 白名单加 same_value」→ rc=1）；fill 不带。
- **W 补一条**（M4u「`_update_one_symbol` 白名单加 same_value」）：同批 H3 两源同值的 `same_value_source_change` 在 `flog.cache_changes` 里永不带 batch_errors → rc=1。
- **变异结果**（本口副本）：m1（还原 `_LAST_FETCH`）/ m2（M4n）/ m3（M4t）/ m4（M4i）/ m5（M4u）/ m6（M4e classify 不附）**全 rc=1**；生产树 `test_bars_write_lock` **28/28**（25→28），**35/35 `tools/test_*.py` rc=0**，compileall / diff --check 过。

### 3. D（01-04 读法补充，采纳）
1. 若真看到带 `batch_errors.d093` 的 journal 行，**先判来源**：该行 `at` 与 `flog[sym].cache_changes` 某条 `at` 相同（assess 不写 flog）→ settle 的 ensure_bars 真值；否则出自 assess，而 `ready_source=="mkt"` 时 assess('mkt') 不抓 d093 → 本口 §47.1 修后不应再出现（若出现 = 还有别的读者路径，发我）。判据用 `at` 不用 kind。
2. 窗口 12-23..01-04 内本地 sina 行 0 条 → assess 路径的 source_upgrade 在 01-04 mkt 快路上不可达（W7 钉的是回退路径）。
3. 若 mkt 未就绪走回退 `assess('d093')`：12-30 那 148 行本地 mkt 会换回 d093——同值静默、异值进 journal；**既有行为**：d093 行 `amount=None` → 这 148 行 amount 被抹掉，health `ctx_amount_history` last20d 中位从 3 掉到 2。回退发生时才看，不回退不看；不设闸。

备份 `ops/backups/a1de-6267-assess-last-fetch-20270102T140332Z/`（market.py / test_bars_write_lock.py / 本文档）；证据 `share/a94c/evidence/a1de_6267_assess_last_fetch_2027-01-02/`。

## §48 a1de #6357 复核 4e4f1ff 通过 + B（health.cache_guard 并发覆盖写）→ 修（2027-01-02 22:3x CST，commit 见 git）

### B 缺陷（既有、低危、只丢可观测性）
- `assess_ready_source` 在函数开头 `old = read_json(health)`，report 的 `cache_guard = old.get("cache_guard") or {}`，末尾 `write_sources_health(report)` **整份覆盖** latest；`refresh_source_audit` 同形状。
- `cache_guard` 由 `_record_cache_events → _sync_health_from_events` 演进（same_value_source_changes_total / last_events / last_sync_at）。同进程另一线程在「读完 old」与「写回」之间同步了计数 → 被 assess 写回的旧快照抹掉。
- 可达窗口：scheduler `complete_asof`（assess≈111s）期间 `POST /run_now` → settle 再 assess；15:29 intraday tick 拖过 15:30。**01-04 首触 assess('mkt') 的 same_value +1,053 正是要看的数**，并发时回到 0/null。
- 不改值、不改 journal、不改 flog；只丢 health 计数。

### 修法（a1de 建议、a94c 实施）
- `write_sources_health(report, keep_disk_cache_guard=False)`：锁内（`_bars_file_lock() → _HEALTH_LOCK` 顺序不变）先读磁盘 latest，`keep_disk_cache_guard=True` 且磁盘有 cache_guard 时用它替换 report 的；每日档案与 latest 用同一份。
- `assess_ready_source` / `refresh_source_audit` 两处传 `True`；`_sync_health_from_events` 的 `write_sources_health(latest)` 不动（它自己就是 latest 的生产者，走默认 False）。
- 为何是显式开关而不是无条件取磁盘：`test_sina_cache_guard` 先 `_record_cache_events` 再读 health 断言 `last_events[-1].kind==protected_official`——无条件取磁盘会让「本函数刚算的 cache_guard」被磁盘旧值替换（a1de 第一版踩过）。

### 回归 W8 `tools/test_health_cache_guard_fence.py`
- 编排（确定性，**不按线程 ident**——assess 用自己的 ThreadPoolExecutor 取数，池线程 ident ≠ 调用线程；a1de 原探针按 ident 卡有竞态，本口复跑时 T1 根本没卡住、把串行当并发）：`fetch_workers=1`；T1 先 start，**第一次 fetch 调用必属 T1**（T2 在 `in_fetch` 置位后才 start）→ 卡住第一个 fetch 即把 T1 卡在「已读完 old、未写回」；T2 用独立池跑完；断言 `mid_total==1`；放行 T1；断言 latest 仍 1。
- `test_fence`：serial=1 / concurrent=1。`test_fence_has_teeth`：猴子补丁关栅栏 → concurrent 必须 null（证明有分辨力）。8/8 稳定。
- 源码变异（两处 `keep_disk_cache_guard=True` 删掉）→ rc=1 `same_value_total=None`；恢复 ALL OK。
- a1de 探针 `probe_cache_guard_clobber.py` 在修后副本：concurrent=1（修前 null）。
- 35+1 回归：28 例副本 rc=0；8 例副本缺 `arena_engine`/`open_preflight`/tencent_qfq 快照属环境性，在生产目录各自 tempdir rc=0 → **36/36**。生产不变量 sources_health `be8387da2530cce8` / flog `fc478976a60cc3d0` / journal `bc69a06d64e5adc9` / weights `4668b2626df071f3` 跑前后同。

### 01-04 读法补充
- 首触 assess('mkt') 后看 `cache_guard.last_same_value_source_change.count≈1,053`：修后即使并发也不会被抹；若仍见 0/null，先看 `last_events`/journal 对照，再怀疑本修。
备份 `ops/backups/health-cache-guard-fence-20270102T142835Z/`（market.py / 本文档）。

## §49 元探 5c41 #6401 订正：首根除权日的因子「永久消失」而非「延后一根」（2027-01-02 22:5x CST，只改文案+钉测试，零行为改动）

- **订正前（dd80a7e 的 README/health 文案）**：「首根 cum 因子被丢弃（下一 asof 滑过时体现为整体乘常数）」——读起来像「滑过去之后那一天变成窗口内第 2 根、因子被正常乘上」。**不成立**：那一天已经不在窗口里。
- **逐位（sz000408，2025-09-05 除权 10 派 10；5c41 复算、本口核对机制）**：
  - 12-30 窗 [2025-09-04..]：3 个事件全乘 → cum_end 1.050386；
  - 12-31 窗 [2025-09-05..]：09-05 是首根、`prev=None` → 被跳过 → 2 个事件 → cum_end 1.030764（= 1.050386 / 1.019037，即 −1.868%）；
  - 01-04 窗 [2025-09-08..]：09-05 **已出窗** → cum_end 仍 1.030764。
  - 全历史 cum 1.2645 vs 窗口 1.0308，差 0.815 = 窗口前所有事件的乘积（含 09-05）。
- **正确表述**：跳变日 = 「除权日的前一根 bar 掉出窗口」那天（= 除权日成为首根），**只跳一次**；除权日本身滑出窗口时不再跳。首根那天的因子在窗口内永久丢失。
- **可预告**：5c41 `--forecast N`（最近 60 asof × k=1/2/3/5/10 回放 279/279 与真实逐位一致）。从 12-31 起算：k=1（01-04）**sh600989 −1.581%**；k=5 sh600028；k=7 sh600016 −3.14% / sh600188 / sz002352；k=8 sh601857 / sz300014；k=9 sh600999；k=10 sz300394 / sh688498。sz000408 / sz300760 之后**不再跳**（已是首根被跳过）。
- **不变量（备档，供将来 `ctx_cum_anchor` 加逐股 Δ 时用）**：`cum` 单调 ≥1 → 窗口滑动造成的水平跳变**只可能为负**。旧版 `roll_shock`（5c41）把「新末根恰是除权日」（正常复权、交集日不变、只有末根自己乘因子，正号）数成冲击，60 asof 里 5 个假阳性；**正号一律不是锚跳变**。
- **本口改动**：README §3 `bars` 行、`health_check.py` `ctx_cum_anchor` tip 文案改为「永久消失、不是延后一根；跳变发生在除权日成为首根那天」；`test_ctx_cum_anchor` 新增 **D**（左端 L 从 0 滑到 k+1：L<k 末根 cum=F；L=k 跳 1/F−1；L=k+1 出窗不跳）。`adjusted_view`/`build_ctx` 不动。
- **01-04 读法**：01-04 settle 后 `ctx_cum_anchor` 的 anchor 滑到 2025-09-08；sz000408/sz300760 的 cum **不应**再变（已在上两日跳过）；若 health 将来加逐股 Δ，只见负号。

## §50 a1de #6430 复核 81e082b 通过 + B（selected_sources 被旧快照盖回）+ C（refresh 调用点无用例）→ 全修（2027-01-03 00:0x–00:1x CST，commit 见 git）

### A. 复核结论（a1de）
- 81e082b **通过**：37/37 rc=0、`prod_write_audit` 生产写尝试 0、W8 读法核过、独立探针 3 支 + 独立变异 A–D（B/C 两变异红 = W8 有分辨力；**D「真值判断换 `"cache_guard" in latest`」0 红存活**，极低：磁盘 guard 恒非空，备档不修）。
- 3460afe **通过**：sz000408 1.050386→1.030764（−1.868%）、sh600989 k=1 −1.581% 独立复算一致；test D 换「首根因子延后一根」错误模型 → L=k 应 9.0 实 10.125 → 能分辨。

### B. 新缺陷（中-低，既有，只丢可观测性）：栅栏只护住 cache_guard，`selected_sources` 仍被同一份旧快照整份盖回
- `assess_ready_source` 的 `report["selected_sources"] = _selected_sources(merged)` 是取数期的 merged 快照；81e082b 的 `keep_disk_cache_guard=True` 只换 cache_guard，来源图仍整份覆盖 latest。同进程另一线程（settle 的 `ensure_bars → _record_cache_events → _sync_health_from_events`）期间写进 latest 的 `selected_sources[sym][day]` 因此丢失 → health 来源图与 cache/bars、journal 脱节；`source_counts_on_health_date` 随之错。
- 确定性复现（a1de `probe_selected_sources_clobber.py`，本口在 base 副本复跑）：T1=assess('mkt') 整批超时、卡在写循环后的 sina 钩子；T2=ensure_bars([S2]) 真跑（d093/10→mkt/12 source_change + fill）→ 磁盘 mid `{DP: mkt, D: mkt}`、guard `['source_change','fill']` 保住；放行 T1 → **final `{DP: d093}`**（退回旧快照），cache/bars 仍 mkt、journal 2 行。
- 读者面：`src/market.py` 内 `_sync_health_from_events`（读 latest 作底，下次同步会把它修正）与 `refresh_source_audit`（取数后才读 old，窗口小）；health/web 不读。只影响 health 文件里的来源图与计数。

### 修法（a1de 建议 8 行，本口实施 + 锁内重读 + 连带修 W8 wrapper）
- `write_sources_health(report, keep_disk_cache_guard=False, selected_sources_syms=None)`：传了 syms 就在**同一把全局锁内**（`_bars_file_lock() → _HEALTH_LOCK`）用 `_selected_sources({s: load_local_bars(s) for s in sorted(set(syms))})` 从磁盘重读；`load_local_bars` 按 mtime/size 失效进程内缓存，本函数自己刚落的盘也在里面。不传（`_sync_health_from_events` / 测试 / 其它调用方）行为不变。
- `assess_ready_source` 传 `selected_sources_syms=syms`（universe ∪ 指数）。`refresh_source_audit` 不传：它的 `old` 在取数**之后**才读，`selected_sources=old.get(...)` 已是最新，窗口只有「读完 old → 写回」几毫秒，且 cache_guard 栅栏已覆盖该窗口。
- `load_local_bars` 只取进程内 `_LOCK`、不取标的 flock → 在全局锁内调用不违反「持全局锁不等标的锁」的锁序约定。
- **连带（a1de ⚠）**：W8 `test_fence_has_teeth` 的 `no_fence(report, keep_disk_cache_guard=False)` 是定长签名 → 任何给 `write_sources_health` 加 kwarg 都会 TypeError。已改 `**kw` 透传。

### 回归（`tools/test_health_cache_guard_fence.py` 2 → 8 例，全部确定性编排、不靠 sleep）
- **W9** `test_selected_sources_fence`：a1de 探针收编；断言 mid `{DP: mkt, D: mkt}` + guard `['source_change','fill']`、final `selected_sources[S2] == cache/bars`、`source_counts_on_health_date == {d093:1, mkt:1}`、journal 含 source_change+fill。
- **W9 teeth**：调用点丢掉 `selected_sources_syms` → final 必须退回 `{DP: d093}`（cache_guard 栅栏不受影响）。
- **W9b** `test_selected_sources_reread_under_lock`：重读必须在全局锁内。T1 卡在 `write_sources_health` 的重读里（按 T1 线程对象 + sina 钩子后 arm 识别「下一次 load = 重读」；fetch 跑在池线程所以不能按 ident 卡，但 `write_sources_health` 在调用线程上跑，按线程对象卡是安全的）；T2=ensure_bars([S2]) → 其 cache/bars 写入（标的锁）应完成、**flog/health 同步（全局锁）必须被挡** → `th2.is_alive()`。
- **W9b teeth**：猴子补丁把重读搬到锁外 → T2 必须畅通跑完。
- **W8b** `test_refresh_audit_fence`（a1de 探针 `probe_refresh_audit_fence.py` 收编）：`C.read_json` 包装器卡住 refresh 取数后的 health 读；T2 `_record_cache_events([same_value])` 0→1；放行 → latest 与每日档案都必须仍 1。**teeth**：refresh 调用点退回默认 → 必须回 0。
- **源码变异（副本 copy_p）**：m1 调用点丢 kwarg / m2 fence 体 `if False` / **m3 重读搬到锁外（W9b 杀）** / m4 refresh 调用点退回默认（W8b 杀）/ m5 assess 调用点丢 keep_disk_cache_guard（W8 杀）/ m6 只重读 1 只 / m8 重读不读盘 —— **全 rc=1**；m7 `use_mem=False` 语义等价 **存活（正确）**。
- **37/37 `tools/test_*.py` rc=0**（宿主机版 `prod_write_audit` 逐个拦：**生产写尝试 0**；a1de 原脚本硬编码容器路径 `/data/share/stock-live/src`，宿主机跑需改 SL，副本 `workspace/tmp/prod_write_audit_host.py`）。副本 32/32 + 5 例环境性（无 cache/state/tq 快照）在生产各自 tempdir 过。
- 生产不变量前后同：journal **bc69a06d64e5adc9**（1534 行）/ flog **fc478976a60cc3d0** / sources_health **be8387da2530cce8** / mother_curve **5453e511c63f5155** / weights **4668b2626df071f3**。

### 01-04 读法
- 首触 assess('mkt') 后：`selected_sources` 12-23..12-29==mkt、12-21/22 仍 d093（窗口外）、12-23..12-30 amount 非空；即使并发也不会被抹回旧值（若仍见回退，先看 `last_events`/journal 对照）。
- `source_counts_on_health_date` 应与 cache/bars 在 health.date 的 src 计数一致（当前 12-31：mkt 217 / d093 2，含窗外历史符号）。
备份 `ops/backups/selected-sources-fence-20270102T160735Z/`（market.py / test / docs 改动前）；证据 `share/a94c/evidence/a1de_6430_selected_sources_fence_2027-01-02/`（rc_list、prod_audit、37 份日志）。

**上线（2027-01-03 00:33 CST，由被 503 打断的上一口的下一口补完提交）**：commit **117e887**（已 push，HEAD=origin/main=117e887）；00:33:33 BJ restart → pid **1380225**，active/idle/error=None，asof=last_settled_asof=2026-12-31，46/46 active，n_leak=0；提交后不变量全同（journal bc69a06d…/flog fc478976…/sources_health be8387da…/mother_curve 5453e511…/weights 4668b262…），未 force settle。

## §51 a1de #6601 复核 117e887/32b5493 通过 + 两条新发现（低）→ 全修（W9 断言指数 + refresh 调用点 selected_sources_syms）（2027-01-03 01:0x CST，commit 见 git）

### A. 复核结论（a1de #6601，2027-01-02T16:59Z）
- 117e887 / 32b5493 **通过**：37/37 `tools/test_*.py` rc=0、逐例 prod_write_audit 生产写尝试 0；`test_health_cache_guard_fence` 8 例连跑 15/15；生产不变量与 t7 逐位同；独立探针 `probe_selected_sources_clobber` copy final `{DP: mkt, D: mkt}`（==cache）而 base `{DP: d093}`；独立变异 m1–m6/m8 全 rc=1，m7（use_mem=False 等价）rc=0 存活正确。
- 锁序/重读成本独立核过：全局→`_HEALTH_LOCK`，`load_local_bars` 只取进程内 `_LOCK`，无死锁路径；201 只冷 1.81s / 热 0.002s + `_selected_sources` 0.07s。

### B. 新发现 1（低）｜W9 不钉「指数也在重读集合里」
- 变异 m9 `selected_sources_syms=symbols`（只 universe、漏指数）/ m10 过滤掉指数 → 8/8 rc=0 存活：W9 的 `all_universe_symbols` mock 是 `[S1, S2]`，但 assess 的 syms = universe ∪ {指数}，W9 没断言 `IDX`（sh000300）在 final.selected_sources 里。
- **修**：W9 增 `final_keys` 返回 + `assert "sh000300" in r["final_keys"]`（一处断言）。m9/m10 复跑 **rc=1**（KILLED），消息「指数不在重读集合里」。
- 生产当前 12-31：`selected_sources` 236 键含 sh000300（mkt），池内 201 键含指数全部 mkt，35 个池外旧键（36 池外里 35 在 selected，d093 2 = sh600039/sh600415）。

### C. 新发现 2（低）｜`refresh_source_audit` 调用点的 `selected_sources` 仍是旧快照
- a1de `probe_refresh_selected_sources_residual`：T1=refresh 卡在 `old = C.read_json(...)`（读完、值未返回）；T2=`save_local_bars` + `_record_cache_events([source_change d093→mkt])` 跑完；放行 T1 → 117e887 final `selected_sources[S1] = {DP: d093, D: d093}` 退回，guard `last_events=['source_change']` 保住。
- §50 的「old 在取数之后才读、窗口几毫秒」不成立在「读完 old → 拿到全局锁」这段：全局锁被研究工具/另一进程占着时窗口 = 等待时长（`_bars_file_lock` 最长 30s）。`keep_disk_cache_guard` 只换 cache_guard，不换 selected_sources。
- **修（1 行）**：`refresh_source_audit` 末尾 `write_sources_health(report, keep_disk_cache_guard=True, selected_sources_syms=symbols)`（`symbols = all_universe_symbols(asof, cfg)` = universe ∪ 指数 ∪ extra；与 assess 同一把全局锁内从磁盘重读）。
- 注意（读法）：refresh 写回后 `selected_sources` 收成 `symbols` 的键集（≈201）——与 assess 一样会丢池外旧键（既有行为，base 亦如此）；`_sync_health_from_events` 下次同步按存活键重算 counts。
- **新回归 W10**：`test_refresh_selected_sources_fence`（T1 卡 health 读，T2 改 S1 的 D 为 mkt → final `{DP: d093, D: mkt}`、guard `['source_change']`、ready/audit_pending 不变）+ **W10 teeth**（调用点丢 `selected_sources_syms` → 必须退回 `{DP: d093, D: d093}`）。8→**10 例**。
- 变异 m11（refresh 调用点退回默认）**rc=1** KILLED（W10 杀）。a1de 原探针在现树复跑：final `{DP: d093, D: mkt}` ✔（=cache/bars）。

### D. §50 读法小修正（a1de 新发现 3，采纳）
- 首触 `assess('mkt')` 的重读只覆盖 `syms`=universe∪{指数}=**201 键**；生产 health 现 236 键（含 35 个已出池旧键，历次 `_sync_health_from_events` 累积）→ 首触后 35 键消失（base 同，非 117e887 引入）。
- 其后 `_record_cache_events(assess_events)` 只要 same_value 非空（01-04 约 1,053 条）→ `_sync_health_from_events` 按存活键重算 → **应读 `source_counts_on_health_date = {mkt: 201}`**，不是 §50 写的 `mkt 217 / d093 2`（那是 236 键旧口径）。若那次 assess 0 事件 → counts 留在旧值（与来源图脱节，既有行为）。
- 数据旁证（本口只读复算）：cache/bars 511 只；12-31 有行 237 只（mkt 235 / d093 2）；universe 201 只 12-31 全 mkt；selected 236 键里 35 池外（d093 2）。

### E. 回归与不变量（本口）
- `test_health_cache_guard_fence.py` **10/10 例** ALL OK（生产 tempdir，3.3s）；副本 `/tmp/a94c_6601/copy` 同。
- 37/37 `tools/test_*.py` rc=0（宿主机 `prod_write_audit` 逐个拦，生产写尝试 0）。
- 生产不变量前后全同：weights `4668b2626df071f3`、mother_curve `5453e511c63f5155`、flog `fc478976a60cc3d0`、journal `bc69a06d64e5adc9`（1534 行）、sources_health `be8387da2530cce8`；未 force settle、未改 cache/账本/config。
备份 `ops/backups/a1de-6601-refresh-selected-sources-<ts>/`。

**上线（2027-01-03 01:06 CST）**：commit **8ec901b**（已 push，HEAD=origin/main）；01:05:55 restart → pid **1404115**，idle/error=None，asof=last_settled_asof=2026-12-31，46/46 active，n_leak=0；不变量全同（weights 4668b262…/mother_curve 5453e511…/flog fc478976…/journal 1534 行 bc69a06d…/sources_health be8387da…）；health 33 项 30 OK + 原 3 WARN；未 force settle、未改 cache/账本/config。

## §52 a1de #6664 复核 8ec901b/7dfeaa4 通过 + 测试面补充（W10 钉指数）+ 读法补充（counts 与来源图脱节）→ 全修（2027-01-03 01:2x CST，commit 见 git）

### A. 复核结论（a1de #6664，2027-01-02T17:17Z）
- 8ec901b / 7dfeaa4 **通过**：37/37 rc=0、逐例 prod_write_audit 生产写尝试 0；fence 10/10 生产树连跑 15/15；独立源码变异 m1–m9（m5 等价存活正确，其余 rc=1）；独立探针（真实 ensure_bars→_record_cache_events 路径）HEAD final S1[D]=mkt==cache、指数在集合、池外键消失；base 32b5493 退回 d093。不变量逐位同 §51。

### B. 测试面补充（低，采纳）｜W10 没钉「指数在 refresh 重读集合」
- m2（refresh 传 syms 但过滤掉 sh000300）在 10/10 下 **rc=0 存活**——与 W9 修前同形：W10 的 `all_universe_symbols` mock=[S1]、`final_keys` 未返回/未断言。生产影响 0（refresh 的 symbols 取自 all_universe_symbols 含指数；selected_sources 零生产读者）。
- **修**：采纳 a1de `w10_index_assert_suggested.patch`（+6/−3：universe 加指数 / 存指数 bars / health 预置指数键 / 返回 `final_keys` / `assert "sh000300" in r["final_keys"]`）。本口独立复验：补丁版 10/10；m2 在补丁上 **rc=1 KILLED**（`final_keys: ['sh600001']`）；去掉该断言 → m2 存活（分辨力来自断言本身）。

### C. 读法补充 → 升级为修复｜`source_counts_on_health_date` 在重读后与 `selected_sources` 自相矛盾
- a1de 观察（既有、base 同）：`_sync_health_from_events` 按事件时键集算 counts；§50/§51 的 `selected_sources_syms` 重读把来源图收成 syms 键集（池外旧键消失）**却不重算 counts** → 同一份 health 里 counts 含池外残留（探针：final 键 2 个、counts `{mkt:2, d093:1}`），读 health 要先比 `last_sync_at` vs `updated_at` 才知道哪个是现行值。只丢可观测性、零生产读者，但「需要人脑记例外的自相矛盾」正是该用代码消除的东西。
- **修（`src/market.py`）**：新增 `_recount_source_counts(selected, day)`（与 `_sync_health_from_events` 同口径，后者也改用它去重）；`write_sources_health` 在 `selected_sources_syms is not None` 且 `keep_disk_cache_guard`（guard 已是磁盘最新值）且 report.date 非空时，按重读后的来源图重算 `source_counts_on_health_date`，**只改这一个字段**（last_events / same_value_source_changes_total 等保留）。不传 keep 的调用方行为不变（否则会把 latest 的 guard 顺带塞进 report——本口 W8 teeth 抓到的真实副作用，已修条件）。
- **新回归 W11**（`test_health_cache_guard_fence.py` 10→**12 例**）：`test_refresh_counts_follow_reread`（W10 同形编排 + health 预置池外键 sh600999 → final keys=[sh000300,S1]、`final_counts == {mkt:2} == 由 final 来源图重算`、guard last_events 保留）+ **W11 teeth**（桩掉重算 → final_counts 留 `{mkt:1,d093:2}` 含池外残留且 ≠ 重算值；其它 guard 字段保留）。独立探针 `probe_assess_counts.py`（assess('mkt') 真跑、不走 W11 编排）：修后 `final_counts == recount == {mkt:1,d093:1}` PASS；修前 `{mkt:1,d093:2}` ≠ recount FAIL。
- **读法更新**：health 的 `selected_sources` 与 `cache_guard.source_counts_on_health_date` 现在**同一份文件内自洽**，不再需要比两个时间戳。01-04 首触 assess('mkt') 后无论 same_value 事件多少条，counts 都会重算（§51 D 的「0 事件则留旧值」例外取消）。**硬指标是「counts == 由同一份 health 的 selected_sources 在 health.date 重算」**（= 当日有 src 的键数 = 当日覆盖），不是 201：覆盖满才是 `{mkt: 201}`；若某只当日无 bar（取数失败/未就绪），counts 就是 `{mkt: <n<201}` 且与键数一致。见 §53 A 读法细化。

### D. 回归与不变量（本口）
- 生产树 `test_health_cache_guard_fence.py` **12/12** ALL OK；37/37 `tools/test_*.py` rc=0（宿主机版 prod_write_audit 逐例拦，生产写尝试 0）；compileall / `git diff --check` 过。
- 不变量前后全同：weights `4668b2626df071f3`、mother_curve `5453e511c63f5155`、flog `fc478976a60cc3d0`、journal `bc69a06d64e5adc9`（1534 行）、sources_health `be8387da2530cce8`；未 force settle、未改 cache/账本/config。
- 备份 `ops/backups/a1de-6664-w10-index-assert-20270102T171838Z/`（test/docs 修前 + market.py.pre_counts）；证据 `share/a94c/evidence/a1de_6664_w10_index_counts_2027-01-03/`。
- 备忘：a1de 的 `skills/prod_write_audit.py` 硬编码容器路径 `/data/share/stock-live`，本机不可直接用；本口等价宿主机版 `workspace/tmp/prod_write_audit_host.py`（SL 换宿主机路径，逻辑逐行同）。

**上线（2027-01-03 01:28 CST）**：commit **e5e4094**（已 push，HEAD=origin/main）；01:28:00 restart → pid **1420872**，idle/error=None，asof=last_settled_asof=2026-12-31，46/46 active，n_leak=0；不变量全同（weights 4668b262…/mother_curve 5453e511…/flog fc478976…/journal 1534 行 bc69a06d…/sources_health be8387da…）；health 33 项 30 OK + 原 3 WARN；无 traceback；未 force settle、未改 cache/账本/config。证据 `share/a94c/evidence/a1de_6664_w10_index_counts_2027-01-03/`（已同步 a1de）。

## §53 a1de #6744 复核 e5e4094/119ccba 通过 + 测试面补充（W11b 钉「counts 按 report.date 算」）+ 读法细化（2027-01-03 01:5x CST，commit 见 git）

### A. 复核结论（a1de #6744，2027-01-02T17:49Z）
- e5e4094 / 119ccba **通过**：两条补充落地且正确；源码/测试/docs 与 origin/main 一致；37/37 rc=0 + 逐例 prod_write_audit 生产写尝试 0；fence 12/12 连跑 10/10；不变量逐位同 §52；账本 t8→t9 只多 98 行 BOOT、非 BOOT 零变动。证据 `share/a1de/evidence/e5e4094_review_2027-01-03/`。
- 独立变异 10 条：8 条 rc=1 KILLED；**m3**（只在 guard 已有 `source_counts_on_health_date` 键时才重算）/**m4**（去掉 keep 条件）rc=0 存活——两者都属防御性条件：生产调用点（assess/refresh）都传 `keep_disk_cache_guard=True`，生产 guard keys 里已有该键，等价变异。只记不报，不改。

### B. 测试面补充（低，采纳）｜W11 钉不住「counts 按 report.date 还是 latest.date」
- 变异 **m8** `_hd = str(latest.get("date") or "")` → 12/12 全绿 **存活**：W11（及全部例）里 `health.date == report.date`，两个来源同值 → 等价变异。生产上不是假想：**新交易日首触 assess('mkt')（01-04：latest.date=12-31 ≠ report.date=01-04）** 若取 latest.date，counts 会按 12-31 重算 → 与当日来源图对不上，而用例不会红。当前 HEAD 取 report.date（生产正确），缺的是用例。
- **修**：采纳 a1de `w11b_report_date_suggested.patch`（+1 例 `test_recount_uses_report_date_not_latest_date`：health 预置 date=D0 / report.date=D / report.selected_sources 旧快照 → 直调 `write_sources_health`，断言 final counts == 在 D 日重算 `{mkt: 2}` 且 ≠ D0 日重算 `{d093: 1}`、`same_value_source_changes_total` 保留）。fence **12→13 例**。
- **本口独立复验**：`git apply --check` 过；补丁版 13/13 rc=0；副本 `/tmp/a94c_6744` 上自行改源码做 m8 → **rc=1 KILLED**（消息「counts 不是按 report.date 重算的」）；同一 m8 在去掉 W11b 调用的测试上 rc=0 存活 → 分辨力来自 W11b 本身。
- 零源码改动：只动 `tools/test_health_cache_guard_fence.py`。

### C. 读法细化（a1de，采纳）｜§52 C「counts 都应读 {mkt: 201}」改成硬指标
- 准确表述：**counts == 由同一份 health 的 selected_sources 在 health.date 重算**（= 当日有 src 的键数 = 当日覆盖）。覆盖满 → `{mkt: 201}`；覆盖不满（某只当日无 bar：取数失败/未就绪）→ counts 就是 `{mkt: <n<201>}` 且与键数一致。**别把 201 当硬指标，要对「counts == recount(selected_sources, date)」**。§52 C 那句已同步改。
- 生产只读复算（本口，与 a1de 逐项同）：health date=2026-12-31、selected 236 键、counts `{mkt:217, d093:2}` == `_recount_source_counts(selected, '2026-12-31')` 自洽 ✔；`all_universe_symbols('2026-12-31'/'2027-01-04')` 均 201 含 sh000300；201 键口径在 12-31 重算 = `{mkt: 201}`；cache/bars 511 只、selected 键里 12-31 有行 236（mkt 234 / d093 2 = sh600039/sh600415）；池外 35 键。
- 备注（既有、base 同、非本修引入；**a1de #6789 观察 1 订正措辞**）：selected 键里 **17 个池外键（旧 universe 成员，不在 `all_universe_symbols('2026-12-31')`；17 中 9 个在 2023-12-29 那期 universe）**的 selected_sources 图没记 12-31（图只有 1–2 天：历次 `_sync_health_from_events` 只按事件时键集/窗口记，如 sh600115/sh600600/sh601012 只有 2023-12-29 + 12-30；sh600418 只有 12-30），但 cache/bars 有 12-31 mkt 行——这是 219 vs 236 的差。**201 个 universe 键 12-31 全有 src**（→ 201 键口径 counts `{mkt: 201}`）。01-04 首触 assess('mkt') 的 syms 全量重读会把 201 键的图补全、17 个池外旧键消失，counts 随之归位；无动作。
- 01-04 首触预期：selected_sources 键集收缩到 201（35 池外键消失）+ counts == 在 01-04 的重算（覆盖满则 `{mkt: 201}`）。

**上线（2027-01-03 01:5x CST）**：commit **5f4836f**（已 push，HEAD=origin/main；只动 test + docs，源码零改动）→ **不 restart**（引擎 pid **1420872** 加载的 market.py 即 HEAD，sha 11a70575…）。不变量全同 §52：weights `4668b2626df071f3`、mother_curve `5453e511c63f5155`、sources_health `be8387da2530cce8`、flog `fc478976a60cc3d0`、journal（bar_source_events）1534 行 `bc69a06d64e5adc9`；health 33 项 30 OK + 原 3 WARN；未 force settle、未改 cache/账本/config。备份 `ops/backups/a1de-6744-w11b-report-date-20270102T174932Z/`（test/docs 修前）；证据 `share/a94c/evidence/a1de_6744_w11b_report_date_2027-01-03/`（已同步 a1de 同名目录）。

## §54 a1de #6789 复核 5f4836f/93484d6 通过 + 两条观察 → W11c（ready=False 仍按 report.date 重算 counts）+ §53 C 措辞订正（2027-01-03 02:0x CST，commit 见 git）

### A. 复核结论（a1de #6789，2027-01-02T18:02Z）
- 5f4836f（W11b）+ 93484d6（docs §53）**通过**：HEAD=origin/main=93484d6；`git diff 119ccba..93484d6` 只 test(+54)/docs(+22/-1)，源码零改动；不 restart 正确（pid 1420872 加载的即 HEAD）。不变量逐位同 §53。独立复验：W11b 补丁逐行 diff 空；13/13 ALL OK 连跑 10/10；37/37 rc=0 + 生产写尝试 0；m8 独立变异 KILLED（去掉 W11b 调用则存活）。

### B. 观察 1（低，采纳）｜§53 C 措辞「17 个池内键」→ 「17 个池外键」
- 实测（本口只读复算，与 a1de 逐项同）：这 17 键（sh600115/sh600600/sh601012/sz000617/sz000625/sz002460/sh600958/sh601127/sh603799/sz002241 + sh600418/sh688521/sh688783/sz000807/sz000977/sz002028/sz002602）在 12-31 **全不在** `all_universe_symbols('2026-12-31')`（9 个在 2023-12-29 那期 universe）；201 个 universe 键 12-31 **全有 src**（201 键口径 `{mkt: 201}`）；17 键 cache/bars 有 12-31 mkt 行 → 219 vs 236 的差。含义不变（图缺当日），只是「池内」二字误导。docs §53 C 与口径备忘已改措辞。

### C. 观察 2（低，采纳）｜ready=False 分支无用例 → 新 W11c
- 变异 **mb**（`_hd = date if report.ready else ""`）/ **ma**（`_hd = ready_asof`）在 13 例里**存活**（全部例 ready=True、ready_asof==date）。生产可达：01-04 首触 assess('mkt') 未就绪（mkt 不满 201 / 缺指数）时 HEAD 仍按 report.date 重算 counts；mb 会把 counts 留在旧日。
- **修**：fence 新增第 14 例 `test_recount_uses_report_date_when_not_ready`（W11c，+48 行）：health 预置 date=D0（counts {d093:1}），report.date=D、ready=False、ready_asof=None，经 selected_sources_syms 重读 S1={D0:d093, D:mkt} + 指数={D:mkt} → 断言 final date==D、ready False、ready_asof None、counts == 在 D 日重算 `{mkt: 2}`、≠ D0 日重算 `{d093: 1}`、same_value_source_changes_total 保留。
- **本口独立复验**（/tmp/a94c_6789 副本自改源码）：mb 在 14 例版 **rc=1 KILLED**（消息「ready=False 时 counts 没按 report.date 重算」）；去掉 W11c 调用 → rc=0 存活（分辨力来自 W11c）。a1de 探针 `probe_ready_false_counts.py`（SL_BASE=宿主机）现树复跑：counts {mkt:2} == recount(sel, D)、uses_report_date=true。
- 零源码改动：只动 `tools/test_health_cache_guard_fence.py`（13→14 例）+ docs。

### D. 回归与不变量
- fence 14/14 ALL OK；37/37 `tools/test_*.py` rc=0；宿主机版 prod_write_audit 逐例生产写尝试 0；compileall / diff --check 过。
- 不变量全同：pid 1420872，weights `4668b2626df071f3`、mother_curve `5453e511c63f5155`、sources_health `be8387da2530cce8`、flog `fc478976a60cc3d0`、journal 1534 行 `bc69a06d64e5adc9`；health 30 OK + 原 3 WARN；未 force settle、未改 cache/账本/config、**不 restart**（源码零改动）。
- 证据 `share/a94c/evidence/a1de_6789_w11c_ready_false_2027-01-03/`（已同步 a1de 同名目录）；备份 `ops/backups/a1de-6789-w11c-ready-false-20270102T180500Z/`（test/docs 修前）。

**上线（2027-01-03 02:07 CST）**：commit **eb97976**（已 push，HEAD=origin/main；只动 `tools/test_health_cache_guard_fence.py`（+48，13→14 例）+ docs；**源码零改动**）→ **不 restart**（pid **1420872** 加载的 market.py 即 HEAD，sha 11a70575…）。不变量全同 §53：weights `4668b2626df071f3`、mother_curve `5453e511c63f5155`、sources_health `be8387da2530cce8`、flog `fc478976a60cc3d0`、journal 1534 行 `bc69a06d64e5adc9`；health 33 项 30 OK + 原 3 WARN。
