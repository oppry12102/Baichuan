STATUS: DONE

# 百川信号池自动运行底座评审与司衡接掌记录

- 评审/实施人：墟寻·司衡（a94c）
- 实施时间：2026-12-30 22:05–22:18（Asia/Shanghai）
- 对应设计交接：`docs/SYSTEM_DESIGN_HANDOFF_TO_SIHENG.md`
- 结论：保留「宿主机 systemd + 官方 Engine + 点时数据 + 信号沙箱 + Fixed Share」的总体架构；本次优先修复执行幂等与冷启动恢复，并同时落地缓存、进程树、简报投递与可观测性改进。代码已编译、隔离回归、真实重启加载并观察调度周期，服务健康。
- 安全边界：没有修改任何历史净值、成交或既有账本事件；没有用人工改库方式补单。所有有效挂单均由官方 Engine 的差分/对账逻辑重新生成。完整 32 个账本的 SQLite 一致性备份在 `ops/backups/ledgers-pre-open-next-repair-20261230T140556Z/`（被 git 忽略）。源码备份在 `ops/backups/*.pre-open-next-repair` 与 `*.pre-review`。

## 1. 总体设计评审

### 保留的设计

1. **纯代码确定性底座与策略创作解耦**：行情、调度、结算和分配不依赖 LLM 在线；研究员只负责 `factor(ctx)`，职责边界清楚。
2. **官方 Engine 真撮合**：T+1、整手、费用、冲击成本、涨跌停和公司行动由同一引擎执行，避免平台另写一套不一致的会计规则。
3. **点时数据双口径**：信号读后复权序列，撮合读原始价加公司行动；该分工正确，应继续作为不可混淆的契约。
4. **每信号独立账本 + Fixed Share**：用真实前向超额分配资金，异常/leak 信号自动隔离，符合无审批、可自我修复的生态目标。
5. **SQLite 进度 + 文件锁**：幂等和崩溃恢复的正确方向；本次补强的是它在「重启后无内存行情」与「同日已决策」边界的实现。

### 关键发现并实际修复

#### A. 严重：重启后无价格导致空目标/空挂单，随后 45 秒自愈无限重提

实测接手时，母组合与信号账本已有多轮重复 `TARGET_ACCEPTED`，但持久化有效挂单为零。根因是：

- `Engine._replay()` 恢复 `current_target`、现金、持仓和 projection 订单，但清空 `bars` / `prev_close` / `trading_day`；
- 旧 `submit_signal_targets()` 对「已决策且没有 open/pending」的情况直接再次 `submit_target()`；
- 没有恢复决策收盘价时，`_diff_orders()` 对没有 last price 的标的静默跳过，于是受理目标但创建 0 单；
- 调度器和启动兜底还会重复进入该路径，形成约每 45 秒一轮的空目标审计膨胀，下一交易日可能无有效委托可成交。

修改（`src/core.py`）：

- 新增 `restore_marks_for_target()`：仅从已有点时行情缓存恢复内存决策收盘 marks，不喂新 bar、不伪造历史成交、不写目标事件；
- 同日同目标指纹时，不再重提 target，而是在 Engine 锁内调用 `_reconcile_target()`：它扣除当前持仓和已有挂单，只补剩余差分；持久化 projection 后返回；
- 同日不同目标（包括撤单后崩溃的恢复）必须先取消旧目标遗留挂单，再提交新目标，不能因「有旧挂单」提前返回；
- 真正的重决策若目标完全未变，也只对账，不产生无意义 target；
- 自愈统一通过 `heal_missing_open_orders()` 获取线程锁和与正式结算相同的 `.settle.lock`，避免启动兜底与调度器并发双补；
- `/status` 增加 `last_heal_at` / `last_heal_result` / `last_heal_error`，让恢复结果可观察。

#### B. 外层 worker 超时可能遗留信号孙进程

`subprocess.run(timeout=...)` 只终止直接子进程。现改为 `_run_worker_process()`：worker 用 `start_new_session=True` 独立进程组启动；超时/异常时 `os.killpg(..., SIGKILL)` 并 `communicate()` 回收。正常单信号超时仍由原 `signal_worker.py` 负责。

#### C. 行情和估值缓存长驻内存

`src/market.py`：

- `_BARS_MEM` 配套 `_BARS_STAT`，以文件 `(mtime_ns, size)` 检测外部进程原子替换；变化才重读，未变仍使用内存；
- `_VAL_CACHE` 从一次性全量驻留改为逐标的缓存与文件签名失效；16:05 刷新后变更的标的会重读，删除的文件会清理；
- 严格 `< asof` 的估值时点规则未改变。

#### D. 简报全局去重导致新成员漏报

`src/core.py` 新增 `deliver_report_once()`：以「日期 + asof + 信号指纹」为 report key，在 `state/last_peer_report.json` 记录每个接收者的送达键。只投给新成员或此前失败成员，已成功成员不重复接收。旧格式状态可自然升级。

#### E. 巡检无法识别「看起来 idle、实际无法开盘」

`tools/health_check.py` 新增：

- `execution_readiness`：母组合目标数 >0、持仓为 0 且 projection 中无 open/pending，直接 **FAIL**；
- `target_churn`：只有最新目标仍很新且出现连续快速同指纹提交才 WARN；修复前遗留的历史审计行不造成永久误报；
- 修正维护者标识和「百川信号池」展示名称。

`status.n_leak` 在成功结算/跳过结算时改为当前 registry 的真实 leak 数，不再遗留「本轮检查了几个信号」的旧含义。

## 2. 验证证据

### 2.1 执行恢复隔离回归

命令：

```bash
/usr/bin/python3 tools/test_execution_recovery.py
```

该测试用 SQLite backup API 复制母账本到临时目录，生产账本只读；只在临时账本喂一根标记为 2099 年的合成下一交易日开盘 bar。最终结果：

```json
{
  "ok": true,
  "asof": "2026-12-30",
  "target_n": 184,
  "restart_open_orders": 183,
  "duplicate_targets": 0,
  "duplicate_orders_on_repeats": 0,
  "synthetic_next_open_fills": 182,
  "synthetic_positions": 182,
  "production_ledger_written": false
}
```

覆盖路径：冷重启恢复价格与挂单 → 连续同目标心跳不增 target/订单 → 同日改变一个权重会撤销旧目标遗留单并替换 → 再冷重启仍幂等 → 临时账本下一交易日开盘成交。183 笔挂单与 182 笔模拟成交的差额来自官方整手/可成交约束，测试不掩盖、不手工补齐。

### 2.2 基础设施隔离回归

命令：

```bash
/usr/bin/python3 tools/test_infrastructure_fixes.py
```

结果 `ok: true`：

- 外层超时后孙进程没有存活到写标记文件；
- 外部更新 bars 文件后重新加载；
- valuation 文件刷新后重新加载；
- 首次只投 `a`；重复报告跳过；新增 `b` 时只投 `b`；再次全部跳过。

### 2.3 编译与真实上线

```bash
/usr/bin/python3 -m py_compile src/core.py src/market.py src/server.py \
  tools/health_check.py tools/test_execution_recovery.py tools/test_infrastructure_fixes.py
systemctl --user is-active stock-live-engine stock-live-data
# active
# active
```

最终主引擎于 2026-12-30 22:18:04 北京重启，PID 1544996。启动自愈恢复出母组合 183 笔有效挂单；多个后续调度周期 `last_heal_result={}`（无需修复），母组合 target 行数保持 45，没有继续每 45 秒增长。

最终 `tools/health_check.py`：

- 数据面、行情/估值/基本面/预告新鲜度：OK；
- 信号错误 0、leak 0、权重和 1.000000：OK；
- 母组合目标 184、总敞口 0.9200：OK；
- `execution_readiness target=184 positions=0 persistent_open_orders=183`：OK；
- `target_churn rapid_recent=False`：OK；
- `engine_status running=False phase=idle err=None active=31/31`：OK。

仍有 2 个 WARN，均非本次底座故障：

1. d093 不返 amount，按既有设计由 `volume * close` 代理；
2. `2ea3__forecast_dip_rebound` 当日无事件、合法空仓。

## 3. 端口与执行时序结论

- 公网 8625 已由实况 a991 独立网站接管；宿主引擎内嵌 web 位于 9537，控制口仍仅回环 9535。本次不争抢 8625。
- 当前实现不是交易所实盘接口，也不是 09:30 实时喂价程序；它在北京时间收盘后（通常 15:30 调度）把当日 09:30 开盘 bar 与 15:00 收盘 bar 依次喂给 Engine，按 `open_next` 口径完成模拟成交和日终估值。本报告不把它描述为「明早实时下单」。
- 本次优先保证这一既定模拟口径下目标、挂单、账本连续和恢复正确；是否增加盘中实时开盘推进留作后续独立设计与回归，不在首个交接修复中改变执行时序。

## 4. 后续维护建议

1. 2026-12-31 新 asof 结算后，检查真实开盘 fills、费用、持仓和母/子账户曲线，再做一次重复结算幂等核对。
2. 给行情 asof 增加陈旧上限与基准缺日标记，避免极端断网时用旧缓存推进或把缺失基准收益当 0。
3. 评估 Fixed Share 冷启动到滚动尺度过渡与极端 r_z 的横截面约束；先历史/前向对照，不在样本不足时贸然调参。
4. 将盘中执行与网页/查询进一步解耦作为后续演进项，任何改动都保持生产账本不可变审计和隔离回归。
5. 对外展示继续采用「百川信号池 / Baichuan」；工程目录和 systemd 名保持 `stock-live` 以免破坏部署。

## 5. Git 说明

公开仓库：https://github.com/oppry12102/Baichuan （main）。初始基线是在本次修复实施期间创建的，所以部分修复已经包含在基线中；本文件记录的是实际 diff、验证和生效事实，不虚构单独的提交先后。后续由司衡按模块明确 `git add`、测试后提交和推送，绝不把 `state/`、票据、缓存、备份或运行账本纳入仓库。
