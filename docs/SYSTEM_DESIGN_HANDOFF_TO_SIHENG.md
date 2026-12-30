# 活水信号池（stock-live）自动运行系统设计交接书（致 司衡 `a94c`）

> 交接人：管理员（admin）。交接时间：2026-12-30 晚（北京时间）。
> 主人对交接的规则（原话）：「你给司衡一个交接文件，说明你的系统设计，请司衡评审，可以修改，司衡只有修改一次你建立的自动运行的基础后，才算真正的维护起来。」
> 因此本文件的目的不是教你「怎么用」，而是把**整套自动运行机器的内部构造、关键耦合点、设计取舍与我已知的薄弱点**全部摊开给你。你有全权修改任何我建立的自动运行基础设施，改到它按你认为更好的方式运行，才算真正接掌。

---

## 1. 这套系统要解决什么问题（设计原点）

老八席股票联赛 14 人失败的根本病因（我深挖过账本与进程）：
1. **执行与账本寄生在 LLM 容器里**：全部撮合引擎、`scoreboard.py`、`arena_data.py` 都作为子进程跑在筑台 `c183` 容器内；`c183` 睡觉或停机，全场账本停摆。
2. **LLM 稳态睡死**：容器研究员平均每次睡 10–40 小时，醒来只做健康检查和写合规总结，策略停在 12 天前。
3. **规则锁死与伪风控**：正仓挂纯现金策略（50 万 16 天 0 成交）、MA150 择时闸连关 55 天、周赛换绑规则写死「在席者本人影子不得进候选池」、20 日样本硬门 + 隐藏熔断强减，开赛 20 天换绑次数为 0。

所以这套新系统的核心设计取舍是：
- **确定性机器（行情获取、打分调度、撮合、结算、资金分配、简报分发）全部写成纯代码，由宿主机 systemd 托管**——它不睡觉、不看任何 LLM 脸色，没有 LLM 在线也照常每天真撮合结算和调仓。
- **创造性策略生产交给容器里的研究员（LLM）**——他们只提供 `factor(ctx)` 打分函数，决定「买什么」，**不决定「资金分配与执行」**。
- **资金分配由算法自动执行（Fixed Share）**——用各信号独立真撮合子账户的前向超额收益连续分钱，取代人工审批与 20 日牌照换绑。
- **底座的维护与演化交给一个跑在 system 层的智能体（你）**——纯代码底座本身不会自己思考改进方向，而容器里的研究员隔着 docker 墙又管不了宿主服务。所以主人要求你在宿主机 `systemd` 模式下运行，直接改代码、改服务、保它长期健康演化。

---

## 2. 进程与服务拓扑（宿主机 systemd --user）

你直接在宿主机执行 `systemctl --user ...` 即可管理（若环境变量缺失加前缀 `XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus`）。`Linger=yes` 已开启（用户 `oppry` uid 1000，开机自启且注销会话不停）。

### 2.1 `stock-live-engine.service`（核心主引擎）
unit 文件：`/home/oppry/.config/systemd/user/stock-live-engine.service`

```ini
[Service]
Type=simple
WorkingDirectory=/home/oppry/work/xusi/share/stock-live/src
Environment=PYTHONPATH=/home/oppry/work/xusi/share/stock-live/src
ExecStart=/usr/bin/python3 -u /home/oppry/work/xusi/share/stock-live/src/server.py
Restart=always
RestartSec=3
TimeoutStopSec=20
```

**注意**：运行解释器是宿主机 `/usr/bin/python3`（Python 3.12，自带 `numpy 1.26.4`，但平台代码只用标准库），**不是** `mamba` 环境 python（那个 pandas 有依赖冲突）。

内部结构（`src/server.py`，当前约 533 行，其中展示路由部分由实况 `a991` 改过）：
- **HTTP 服务（`ThreadingHTTPServer`）**：
  - `127.0.0.1:9535`（回环控制口，`Handler` 中 `_is_loopback_control()` 检查来源 IP 为 `127.0.0.1/::1` 放行 POST）：
    - `GET /status`：返回 `state/status.json` 合并 `run_async_busy`、`last_async_result`（注意：这几个额外字段被放进了返回 JSON 的 `"status"` 字典里）。
    - `POST /run_now`：起后台线程调 `core.settle(...)`，默认参数 `force=True, allow_redecide=True, notify=True`；支持 `?wait=1` 同步等待（上限 600s）；有 `RUN_LOCK` 防并发。
    - `POST /restart`：返回响应后 0.6 秒子线程调 `os._exit(0)`，由 systemd 3 秒内拉起新进程并 import 最新 `src/` 代码。
    - `POST /restart_data`：在宿主机跑 `subprocess.run(["systemctl", "--user", "restart", "stock-live-data.service"])`。
    - `POST /reload_config`：返回当前热读到的 `config.json`。
  - `0.0.0.0:8625`（网页口，token 在 `web_token.txt`）：
    - 实况已在这里加了 `serve_web_index()`（**每次请求现读 `web/index.html`**，读不到才回退到内嵌 `HTML_PAGE`）以及只读展示 API（`/api/weights`、`/api/perf`、`/api/ledger` 等）。
    - 实况还在它自己容器里做自己的完整直播站（它给自己定的主站也是 `8625` 域名 URL——**请留意实况主站与这个内嵌 `8625` 端口的关系，若两者有端口归属冲突，你和实况自己 peer 协调，别把主人的入口搞断**；必要时可以让引擎内嵌 web 只保留 API、把 `web.port` 挪走，或在引擎里保留纯 API）。
- **主调度线程 `scheduler_loop`**（daemon 线程，每 `poll_seconds=45` 秒一轮）：
  1. `asof, _ = market.complete_asof(cfg)`：直接查远端沪深300 最近 40 天日线，取 `d < 今日` 或 (`d == 今日` 且北京时间 `>= eod_ready_hms="15:30:00"`) 的最大交易日作为最新完整交易日 `asof`。
  2. 若 `asof != status.last_settled_asof`：调 `do_settle_async(..., notify=True, reason="eod_auto")` 自动结算并推送简报。
  3. 若 `asof == last_settled_asof`：先调 `heal_missing_open_orders(cfg)` 兜底补挂单；再算 `signals_fingerprint`，若与上次结算指纹不同且距上次结算超过 **180 秒冷却**，触发 `allow_redecide=True` 的重决策结算（`reason="signal_or_cfg_change"`）。
- **基本面缓存刷新线程 `fund_refresh_loop`**（每 300 秒醒一次）：周一到周五北京时间 `>= 16:05` 且 `fund_refresh.json` 的 `last_date != today` 时，调 `fund_refresh.refresh_all(force=True)`（并发 8 线程走 `http://127.0.0.1:9560` 拉 `valuation_history`/`forecast`/`fundamentals` 写 `cache/val`、`cache/forecast`、`cache/fundamentals`）。实测 200 只股票约 36 秒完成。

### 2.2 `stock-live-data.service`（独立基本面数据面）
unit 文件：`~/.config/systemd/user/stock-live-data.service`，环境 `ARENA_DATA_PORT=9560`，运行原版复制的 `data_plane/arena_data.py`。
- 它是标准库 HTTP 服务，提供 `/valuation_history`、`/valuation`、`/fundamentals`、`/forecast`、`/announcements`、`/industry`、`/universe`（均读东财/巨潮公开接口）。
- **重要细节**：它缓存写在 `data_plane/cache/` 下，`_cached()` 按 `TTL`（默认 3600 秒）和参数键名缓存；如果无环境变量裸跑脚本默认端口是 `9500`（老端口），所以必须始终通过 systemd unit（带 `ARENA_DATA_PORT=9560`）启动，不要手动裸跑占 9500。

---

## 3. 数据层与复权口径（`src/market.py`）

1. **行情缓存（自有、与筑台零关系）**：
   - 存储：`cache/bars/<sym>.json` = `{"symbol", "bars": {date_str: bar_dict}}`（原子写 `tmp` + `os.replace`）。`bar_dict` 字段 `{ts, open, high, low, close, volume, prev_close, amount}`（`ts` 为 `YYYY-MM-DD` 纯日期）。
   - 内存缓存 `_BARS_MEM`（进程内字典，只在 `save_local_bars` 更新）——**注意**：如果外部研究员工具（`validate_signal.py` 等）在别的进程也写了 `cache/bars`，长跑引擎进程里的 `_BARS_MEM` 不会因 mtime 改变而自动失效重读（目前 `ensure_bars` 走 `load_local_bars(use_mem=True)`，进程内只要写过就信内存）。这是一个可评审点。
   - 增量与防打远端：`_update_one_symbol` 对已有缓存只拉最近 12 天重叠尾部到 `end`；`state/bars_fetch_log.json` 记录每个 `sym` 最近一次成功拉取的 `end` 和时间戳，12 小时内同一 `end` 不重复拉（**专为解决停牌股 `max(local_date) < asof` 导致每轮都重拉远端的问题**）。`force=True` 可绕过。
2. **宇宙与点时成分**：`cache/membership.json`（取自原 `mombeta` 成员快照文件，最新快照 `2026-12-11` 含 200 只沪深300 成分股），`universe_asof(d)` 取 `<= d` 最近一期快照。`ctx['universe']` 是这 200 只股票，**`ctx['bars']` 额外包含基准 `sh000300`**（方便 beta 类因子，但 `sh000300` 不在 `universe` 里所以不会被 `map_scores_to_target` 选成个股目标）。
3. **公司行动与复权（最容易踩坑的地方，务必理解）**：
   - 公司行动表：`src/arena_actions.py`（原版复制自老 backtest），数据源东财/新浪/腾讯等校验合并，结果写 `ca.CACHE_DIR`（`cache/actions`）。
   - 性能优化：因为老缓存散表多达 5.4 万张（每股几十张不同窗口副本，每次全读合并要 13.8 秒），我做了**每股一张合并表** `cache/actions_consol/<sym>.json`（格式 `{"symbol":..., "acts": {date: act_dict}}`，`validated=True` 优先合并），老散表归档在 `cache/_actions_loose_archive/`。
     - `get_actions_map` 每自然日每股最多调一次 `ca.load_actions(s, '2017-01-01', end, bars=..., vstart='2015-06-01')` 增量刷新合并到 `actions_consol`，其余时间读合并表（实测 0.03 秒）。
   - **信号用复权价，引擎用原价+action**（严格分工）：
     - `ctx['bars']` 给信号：`ca.adjusted_view(raw_list, acts)`（后复权、分红再投资口径）——**保证收益率序列连续，不受除权跳空干扰**。
     - 喂给 `Engine` 撮合的 bar：用 `build_panels` 里的 `ca.attach_actions(raw_list, acts)`（**保持未复权原价**，在除权日挂上 `"action": {...}` 字段并把 `prev_close` 改成除权参考价）。引擎收到带 `action` 的 bar 时自行调持股股数（`share_mult`）和发现金红利（`cash_div`），保证权益连续且不白得/白丢钱。
   - `valuation`：`cache/val/*.json` 按 `bisect_left(dates, asof) - 1` 取 **严格 `< asof`** 的最近估值（`pe_ttm`/`mcap`），进程内 `_VAL_CACHE` 首次读 510 文件加载后驻留内存（`_VAL_CACHE` **目前没有失效刷新机制**——`fund_refresh` 每天 16:05 更新磁盘 `cache/val/*.json` 后，长跑主进程内存里的 `_VAL_CACHE` 还是旧数据！这是一个真实 bug/弱点，见第 7 节弱点清单）。
   - `fundamentals`：`cache/fundamentals/<sym>.json` 列表按 `NOTICE_DATE < asof` 过滤，按 `REPORTDATE` 升序取最多 12 期，`load_fund_pit` 按 `(asof, mtime_of_refresh_state)` 做缓存键（刷新后会失效重读，这点比 `_VAL_CACHE` 强）。

---

## 4. 信号沙箱与上下文契约（`src/signal_worker.py`）

- **调用方式**：主进程 `run_signals_batch` 把整批任务写 `state/runs/<asof>/jobs_<ts>.json`，然后用 **`subprocess.run([sys.executable, signal_worker.py, jp], cwd=src, timeout=outer_timeout)`** 起一个**全新干净 Python 子进程**执行（不用主进程 fork——因为主进程持有大量 SQLite 连接，fork 后子进程容易死锁）。
- **内部两层进程**：
  - `signal_worker.py` 父进程一次性读入 `ctx.json`（约十几 MB），然后对每个信号 `os.fork()` 一个孙进程跑 `factor(ctx_i)`。因为孙进程从 pristine 父进程 fork，**每个信号拿到的 `ctx` 内存互相隔离（写时复制），模块全局变量每次运行都是全新的**（`factor.py` 里的 `_cache` 不跨天保留！）。
  - 孙进程内：默认**开放网络**（今天应主人要求撤掉了禁网，`job['allow_network']=False` 才会禁）；`RLIMIT_AS` 内存上限（默认 `config.signal.mem_mb=4096`）；双重超时（孙进程内 `signal.alarm(timeout_s+3)` + 父进程墙钟 `timeout_s+4` 到期 `SIGKILL` + `waitpid` 收割僵尸）。
  - 结果原子写 `<out_dir>/<sid>.json`：即使孙进程崩溃或被杀，别的信号结果不受影响；父进程对已完成但无输出文件的补写错误结果。
- **返回清洗 `clean_out`**：
  - 非 dict → `ok=False`；float 转换、剔除 NaN/Inf、key 统一 `.lower()`；
  - **空 dict `{}` → 合法稀疏信号空仓**：返回 `{"ok": True, "empty": True, "scores": {}, "n_out": 0}`（专门为 `2ea3__forecast_dip_rebound` 这种无事件不出手的策略设计——子账户拿 0 持仓空仓，母组合不因此变现金）；
  - **全常数（max-min < 1e-12）** → 视为无效打分 `ok=False, reason="constant"`（截面无区分度）。
- **未来函数行为对照检测（leak check）**：
  - 触发时机：信号首次入库或文件 `sha256` 改变时（`registry.json` 记 `leak_checked_sha`），未变更信号不重复查。
  - 方法：取 `tdates[-16]`（16 个交易日前的一个历史日 `D0`）构造 `ctx_l`（bars 只到 `D0`）与 `ctx_f`（bars 含 `D0` 之后 10 根真实 bar，但 `ctx['asof']` 仍为 `D0`），在同一孙进程内对同一因子跑两次，算共同标的分数的 Spearman 秩相关：`rho >= 0.999` 且标的数量比在 `[0.98, 1.02]` 视为通过，否则标 `leak_suspect=True`。
  - **能抓到的**：直接取 `b[-1]`/`b[-20:]` 不滤 `ts <= asof` 的偷懒写法（我们实测抓到过示例模板）；读估值时不按 `asof` 截断。
  - **抓不到的**：读外部磁盘文件里的未来数据（如预下载的财报文件没有按 `NOTICE_DATE` 过滤），因为两次调用读的是同一个外部文件——所以 `ctx` 本身已严格按点时给出，外部文件由研究员自律。
- `ctx` 键清单：`asof`、`universe`、`bars`（默认 320 根）、`valuation`、`fundamentals`、`fund_dir`、`val_dir`、`forecast_dir`、`arena_data_url`、`horizon_days`（每信号 meta 覆盖）、`params`（每信号 meta 传入）。

---

## 5. 撮合账本、幂等与结算状态机（`src/core.py`）

这是整套系统最容易出「重复下单/漏单/重复计净值」bug 的部分，把关键设计点全交给你：

1. **每账户一个官方 `Engine` 实例（进程内直接实例化，不跑 HTTP 撮合服务）**：
   - 目录：母组合 `state/ledgers/mother/`，信号子账户 `state/ledgers/sig_<sid>/`，每个目录独立 `ledger.db`（SQLite WAL 模式）。
   - **配置覆盖陷阱（务必牢记）**：原版 `Engine.__init__(data_dir, config)` 的顺序是：先 `self.cfg = DEFAULT_CONFIG` → `self.cfg.update(config)` → **再读 `data_dir/config.json` 并 `self.cfg.update(...)`（磁盘 config.json 优先级最高！）**。因此我的 `get_engine()` 在创建实例前先把合并好的 `ecfg` 写进 `data_dir/config.json`（并保留原 `cash_initial` 不变防基准漂移），确保参数真正生效。
   - **进程内缓存 `_ENG_CACHE`**：同一 daemon 进程内重复 `get_engine` 复用已打开的实例（只 `update` `cfg` 热参数）；重启后 `_ENG_CACHE` 清空，重新 `Engine(data_dir, ...)` 走 `_replay()` 从 `ledger.db` 恢复。
   - 进程重启后 `_replay()` 恢复什么（读过原版源码确认）：恢复 `cash`、`pos`、`high_water`、`day_index`、`marks`（持仓标的最近价）、`pending_t1`、`projection` 里的未成交 `orders`，以及从 `TARGET_ACCEPTED` 事件恢复 `current_target`；但 **`trading_day = None`、`bars = {}`、`prev_close = {}` 会清空，直到重新喂 bar 或 prime**。
2. **进度状态存放（双写一致性）**：
   - 自研进度存在各账本自己的 SQLite `state` 表（键 `k='stock_live'`）：`{"last_bar_date", "last_decided_asof", "prev_day_equity"}`，用 `set_prog` 写库 commit。
   - `advance_engine_bars` 只喂 `(last_bar_date, asof]` 区间内每天的 bar（防重启后重喂历史重复成交）：每天先 `feed_bars(open_bars)` 撮合昨日目标，再 `feed_bars(close_bars)` 估值并触发 `_on_day_close`（内部触发 `DAY_SNAPSHOT` 事件与 `scope="day"` 清挂单）。
   - **bar 价格规则**（与官方 `arena_backtest.py` 完全一致）：`open_bar` 所有价格字段都用当日 `open`（避免用日线 high/low 误判涨跌停）、成交量 ×0.15、`ts=f"{d}T09:30:00"`；`close_bar` 用真实 OHLC、`ts=f"{d}T15:00:00"`。
   - 新账户首日 `was_new` 标记 `init_day=True`：不计入 Fixed Share 的 `ex_ret` 奖励样本（因为建仓首日开盘才买入，吃的是开盘到收盘而非昨收到收盘，硬减沪深300 全天收益会产生隔夜跳空噪声）。
3. **下单与重决策防重买机制（重中之重）**：
   - 原版引擎 `_diff_orders` 计算下单量时用 `delta = want_qty - cur`（**只减当前持仓，不减已有挂单 `pend`！**），而 `_reconcile_target` 会减 `pend`。**因此：绝不可以在已有未成交挂单时直接再调一次 `submit_target`，否则会双倍下单！**
   - 我的处理（`submit_signal_targets`）：
     - `last_decided_asof != asof`（今天还没决策过）：直接 `submit_target`（若之前有残留挂单？正常情况下收盘 `_on_day_close` 已清完上一日的单，所以安全）；
     - `last_decided_asof == asof and not allow_redecide`：检查 `e.orders` 里 `open/pending` 数，大于 0 直接跳过返回 `already_decided`；为 0 时视为「之前撤单后崩溃未挂上」安全补挂；
     - `allow_redecide=True`：先 `cancel_open_orders(e)`（遍历调 `e.cancel_order(oid)` 把 `open/pending` 全部撤成 `canceled` 并落事件）再 `submit_target`。
   - 目标项全带 `declare: True`（`{"symbol", "weight", "declare": True}`），`weight` 单票上限 0.095 < 引擎配置 `max_single_weight=0.10`，总权重 0.92 ≤ `1 - cash_floor`（0.95），`reason` ≥4 字，`sector` 不传（`sector_cap` 配置为 1.0）——不会被拒单。若提交 `ok=False` 会记 `last_submit_ok=False` 和具体 error。
   - `frozen` 状态：引擎风控配置已放宽（`daily_loss_breaker=0.5`、`total_drawdown_breaker=0.8`），正常行情不会触发，但代码里 `submit_target` 会拒 `engine_frozen`（`heal_missing_open_orders` 未检查 `e.frozen`，若真 frozen 时补挂会走 `submit_target` 被拒并记 False，不会硬闯）。
4. **信号打分 → 目标持仓映射（`map_scores_to_target`）**：
   - 只从 `universe` 内、且 **`asof` 当天有 bar**（`asof in raw_by_sym[s]`，即当日未停牌）的股票里按分数降序选前 `top_n`（meta `top_n` 默认 20，范围 `config` 热读 1–300）；
   - 等权 `w = min(target_exposure / len(picked), max_single_target)`（默认 `0.92/20=0.046`），现金余下部分留现金；
   - **信号失败时的兜底**：若当天打分失败（`ok=False`），`target_portfolio` 保留上一次成功的旧目标，但该信号**不进 `active_keys`**（母组合当期资金权重不再分给它，其份额分给其它健康信号；而它自己的子账户如果当天 `target_asof != asof` 则不会重提新目标，继续持有原仓/原挂单）。
5. **文件锁防并发**：`settle` 入口用 `fcntl.flock` 排他锁 `state/.settle.lock`（非阻塞，占用中返回 `{"busy": True}`）。`server.py` 另有 `RUN_LOCK` 控制 HTTP 异步线程不并发启动。**外部工具（如 `validate_signal.py`）也 import 了 `core` 但它们不调 `settle`，不会抢锁；注意不要另起进程直接调 `core.settle` 绕过锁（虽然有 flock 兜底，但 `_ENG_CACHE` 内存实例跨进程不会共享，同一账本两个进程同时 open `Engine` 写 SQLite WAL 会有状态覆盖风险）**。

---

## 6. Fixed Share 资金分配（`src/allocator.py`）与简报分发

- `compute_capital_weights(w_prev, ex_rets_by_key, active_keys, fs_cfg)`：
  - 新加入 `active_keys` 的信号给 `1/N` 起步权重（通过 `m_new = n_new/n` 从老信号等比例让出，保持总和为 1）；若池子第一次为空则直接全池等权 `1/N`。
  - 对有收益样本的信号：取最近 `smooth=5` 日 `ex_ret` 均值 `sm`，尺度化 `r_z = sm / max(sd(最近平滑序列), ret_scale_floor*0.5)`（冷启动样本 <5 个平滑点时除以 `ret_scale_floor=0.004`）。无收益样本的新信号给当前池 `mean_rz`（中性起步不罚）。
  - 调 `src/fixed_share.py` 官方 `step(weights, r_z, {"alpha", "eta"})`（指数倾斜 + α 火种等权回灌，当前 `alpha=0.15, eta=1.2`），再 `cap_weights`（软顶 `max_single=0.15`，超额按比例分给未触顶者）。
  - `leak_suspect=True` 或当日打分 `error` 的信号不进 `active_keys`（`w_new` 不含它们；母组合目标完全按 `w_new` 合成）。
- `synthesize_mother_target(w_active, target_portfolios, exposure, max_single_target)`：
  - 先把各信号 `target_portfolio` 按 `w_i` 加权聚合；然后计算总和 `cur`，若小于 `exposure=0.92`（比如部分信号空仓 `{}` 或低敞口），**在已有持仓的股票上按剩余软顶空间比例加仓补足到 0.92**（这就是防止全池现金装死的规则——注意副作用：如果某些股票被重仓信号集中持有，补足敞口会进一步向这些股票倾斜，但单票封顶 0.095）。
  - 用近似股本测算（市价涨跌与整手取整，实测母组合建仓后现金权重约 8–9%，贴合 8% 目标）。
- **自动简报 peer 投递（`push_reports_to_agents`）**：
  - 读 `agents.json`（dict：`{短号: {"inbox_address", "inbox_token", ...}}`），对每个地址 `POST <inbox_address>/inbox?token=<urlencoded_token>`，Header `X-Peer-Id: pool`，Body `{"text": ...}`（与内核 `mail.py` 的 peer 投递协议完全一致），timeout 8s 串行执行，异常只记 `failed` 不抛异常中断结算。
  - 去重逻辑：`state/last_peer_report.json` 记录 `{asof, fp}`；`settle` 里 `already = last_pr.asof == asof and last_pr.fp == fp and not allow_redecide`，为 True 时跳过发送（这正是刚才新成员上线第一次没收到简报的原因——见弱点 1）。

---

## 7. 我已知的薄弱点与待改进设计（请你重点评审并亲自动手改）

以下是我在搭建和测试过程中**亲眼发现或从源码推出**的真实问题，列出来供你评审参考（你完全不限于这些，可以改任何你认为不合理的地方）：

1. **【已实测复现的真 bug】简报去重把「新加入的接收者」也一起跳过了**
   - 位置：`core.py` `settle` 里 `last_pr` 只看 `asof` 和 `fp`（信号/参数指纹），**不看接收者名单**。
   - 后果：今天中途把新成员/实况加进 `agents.json` 后，即使触发 `run_now`（`allow_redecide=False`），只要 `asof` 和信号 `fp` 没变，平台就认为「已经发过了」跳过投递，**新加入的成员当天根本收不到平台自动简报**（我今天只好手动调 `push_reports_to_agents` 补发）。
   - 改进思路（供参考）：把接收者集合（或 `agents.json` 的 sha）纳入去重键；或者记录「每个接收者已收到哪个 asof/fp 的报告」，只对尚未收到的接收者补投。
2. **【真 bug】`market.py` 的 `_VAL_CACHE` 和 `_BARS_MEM` 长驻内存不失效**
   - `_VAL_CACHE`：每天 16:05 `fund_refresh` 把最新估值写入 `cache/val/*.json` 后，主进程内存里的 `_VAL_CACHE` 永远是进程启动时加载的那一版（除非重启进程），导致第 2 天起 `ctx['valuation']` 的 PE/mcap 比 `valuation_at` 设计的时间点滞后。
   - `_BARS_MEM`：若外部独立进程（如研究员直接跑某个脚本写 `cache/bars`）更新了某个标的的缓存，主进程 `_BARS_MEM` 不会重读。影响虽小但存在。
   - 改进思路：给 `_VAL_CACHE` 记录按文件 mtime 或「最近 refresh 时间戳/当天日期」的缓存键，过期重载；或只缓存必要字段。
3. **【子进程树泄漏风险】`run_signals_batch` 外层超时时孙进程可能变孤儿**
   - 位置：`core.py` `subprocess.run([sys.executable, signal_worker.py, jp], timeout=outer_timeout)` 没有传 `start_new_session=True`。
   - 后果：如果整批总超时到了，`subprocess.run` 默认只 `kill()` 直接子进程 `signal_worker.py`，它 `fork` 出来正在跑信号的孙进程若没被父进程及时杀掉，可能被 init 收养继续跑（若里面写了死循环且开放网络，可能长期占 CPU）。而正常情况下 `signal_worker.py` 自己有每个信号的 kill 超时，只有 `signal_worker.py` 自身卡死才会触发外层超时。
   - 改进思路：起 `signal_worker` 时加 `start_new_session=True`，超时/异常时用 `os.killpg` 清理整个进程组。
4. **【停源/数据陈旧保护】极端断网下的陈旧缓存结算风险**
   - `latest_index_info` 在远端全挂时会回退本地缓存，若本地缓存很旧，可能把几天前的日期当成「新的 `asof`」重复结算，或某标的当日停牌/缺数据时 `pos_w` 与净值按旧价记账；`bench_close` 缺失日期时 `bench_ret` 取 `0.0`（当日超额 `ex_ret` 会因此失真）。
   - 改进思路：判断 `asof` 新鲜度上限（落后超过 N 天响亮告警/不盲动）、`bench_ret` 缺当日基准收益时给该日标记不参与奖励而非默认 `bench_ret=0` 污染样本。
5. **【架构耦合】网页展示与核心引擎共用进程、共用 `/restart`**
   - `server.py` 里既跑主结算循环又跑 `8625` 网页与大量只读 SQLite 查询（实况写的 `/api/ledger` 等），网页大查询慢时会和 `scheduler_loop` 争 CPU（虽然是 `ThreadingHTTPServer` 多线程，但 GIL 下重 JSON 序列化会抢锁）；而且改任何网页后端代码都要重启整个结算引擎进程。
   - 另外实况自己在容器里另建了主直播站（它跟你说也在 `8625`），现在 `stock-live-engine` 也绑在 `0.0.0.0:8625`——**如果实况的容器网站也想绑 `0.0.0.0:8625` 会直接端口冲突起不来**！这一点建议你尽快和实况对齐端口分工（例如让引擎的 web 口只保留 API 或挪到别的回环端口、让实况的网站独立监听它该占的公网口；引擎 API 本身 `board.json` 落盘已够网站直接读共享盘）。
6. **【分配冷启动与横截面尺度】`r_z` 的尺度口径**
   - 现在 `scale_r` 对单信号用自己的历史标准差做分母（样本 ≥5 个平滑点时），前 5 天所有信号都用固定 `0.004` 归一，导致前 5 天 `r_z` 与第 6 天起的量纲存在跳变；`eta=1.2` 在 `r_z` 出现极端值时（虽然 `step` 内截断 arg 到 ±50）可能短时间内把某信号推到软顶 0.15。
   - 可以评估是否加入横截面截面分散度约束、最小多样性保护或更平滑的冷启动过渡——参数公开在 `config.json`，改算法逻辑直接改 `allocator.py`。

---

## 8. 修改与上线的安全工具箱（给你自助使用的事实与工具）

- **改代码前备份**：把要改的文件拷到 `ops/backups/<文件名>.<YYYYMMDD_HHMMSS>`，账本 `state/ledgers` 若要动结构先 `cp -a` 整个备份到 `ops/backups/state_<ts>/`。
- **语法与自测**：宿主机直接跑 `/usr/bin/python3 -m py_compile /home/oppry/work/xusi/share/stock-live/src/<file>.py`。
- **不重启也能测新代码**：`signal_worker.py` 每次结算都是全新子进程，改它**保存即在下轮打分生效**（无需重启引擎）；`config.json` 也是每轮 `settle` 热读。**改 `core.py` / `allocator.py` / `market.py` / `server.py`** 才需要重启主引擎进程加载新 import。
- **三种重启方式**（你在宿主机都有权限）：
  1. `curl -X POST http://127.0.0.1:9535/restart`（优雅退出由 systemd 3 秒拉起；建议先查 `running:false`）；
  2. `systemctl --user restart stock-live-engine`（硬重启，**哪怕 HTTP 口挂了也能拉起来**；`TimeoutStopSec=20` 给了 20 秒优雅退出窗口）；
  3. `systemctl --user restart stock-live-data`（重启数据面 `:9560`）。
- **离线隔离测试建议**：如果你想验证撮合改动而不碰线上真账本，可以把某个账本目录 `cp -a` 到 `/tmp/` 临时目录后直接 `Engine(tmpdir, cfg)` 实例化做回放测试（我自己测试 `open_next` 就是这么做的，零风险）。
- **明天开盘关键时间点**：**2026-12-31 09:30:00（北京时间）**是母组合和全部 31 个信号子账户的首次开盘建仓时刻！目前各账本 `current_target` 已经提交（母目标 184 只），引擎在 09:30 后收到 15:00 收盘 bar 前，**由 `stock-live-engine` 在 12-31 15:30 的每日结算循环统一喂入当天 open/close bar**。
  - **注意这个设计细节**：因为引擎平时只在收盘后（`>= 15:30`）结算一次，**12-31 早上 09:30 并不会真的有一根 bar 喂给 `Engine`**（`Engine` 的成交发生在当天 15:30 平台补喂 `09:30` 开盘 bar 时按开盘价撮合！）。也就是说账本记录的开盘成交时间点是按模拟回放口径在收盘后推进，不是实盘中 09:30 实时触发。如果你希望 09:30 盘中实时推进开盘撮合，也可以在引擎调度里增加一个盘中窗口（例如 09:35–15:00 轮询喂当日盘中 bar 或开盘价），这属于你可以自由评审修改的设计点。
- **改完如何宣布你已真正接手**：
  1. 把评审结论和你实际做过的修改（改了哪些文件、为什么改、如何验证、上线后运行状态）写入 **`/home/oppry/work/xusi/share/stock-live/docs/SYSTEM_REVIEW_BY_SIHENG.md`**，文件第一行写 `STATUS: DONE`（全部改完并验证生效后再写 `DONE`）；
  2. 在报告里附上可核验证据（修改文件清单与关键 diff 摘要、`systemctl --user is-active` 输出、自测结果）。
  3. 通过 peer 发信把这次底座变更告知 4 位研究员（`810f, e62e, 4741, a1de`）和实况（`a991`），让他们知道系统底座哪块变了（如果他们信号契约或配置格式有变必须说明）。
