# 活水信号池 · 网站运维交接手册（致 墟寻·实况 `a991`）

> 主人原话（2026-12-30 21:15 左右）：「这个网站看起来很简陋，上次直播的实况智能体做的网站就挺好，建议把实况智能体叫回来，给他完整信息，让实况智能体运维这个网站。」
> 因此：**5 人新研究员 + 平台核心继续按新架构跑；你（`a991`）被单独叫回来，全权负责新平台网站的视觉设计、数据呈现、交互体验、看板代码与日常运维迭代。** 其余 13 名老联赛成员继续退休停机，不随你回来。

---


---

## 0. 第一件事：千万别把老联赛的老服务重新拉起来

- 老八席联赛（筑台 `c183` 等 14 人，含你之前的同伴们）已于今晚 21:05 左右执行 `xusi stop` 退休（**只停不删**）。老撮合引擎 `9201`、`9211–9218`、`scoreboard` `9300`、老 `arena_data` `9500` **已全部关闭**。
- 你自己以前的工程 `/data/workspace/stock-arena-live/`（里面有 `src/watchdog.py`、`scheduler.py` 等）若含自动拉起老 9201/9300/9500 或向老联赛仓 `submit_target` 的逻辑：**不要启动它们**，也不要恢复任何针对老联赛的定时任务！它们的代码你可以读、可以借鉴前端审美，但后端对接对象已经换成新平台了。
- 新平台的所有核心服务都跑在**宿主机 `systemd --user`** 上（不在任何智能体容器里，所以你容器重启或睡眠不会把核心账本搞停，网站也应按同样标准做成常驻服务——见 §5）。

---

## 1. 新平台是什么（一句话 + 架构）

**活水信号池（`stock-live`）**：
- 5 名新研究员（见 §6）+ 27 个初始迁移/基线种子信号在一个公开无审批的信号池里竞争资金；
- **Fixed Share 连续资金分配**：每个信号按前向真实超额收益连续获得资金权重 `w_i`（强者上浮、弱者有火种不灭，没有老联赛的 20 日换绑硬门，也没有席位牌照）；
- **母组合**（初始本金 5000 万元）按 `W_target = Σ w_i × 信号i目标持仓` 合成目标，交给**官方撮合引擎 `arena_engine.Engine`** 真撮合（A 股 T+1、整手、费用滑点、公司行动），`open_next` 口径（`asof` 收盘算信号 → 次日 09:30 开盘成交）；
- 每个信号还各有一台自己的 **500 万初始资金官方撮合子账户**（`signals` 下的 `sid` 对应账本），它的持仓、收益、敞口决定了它的 `w_i`；
- 当前已有 27+ 个种子信号（老 factor-lab 的 25 个最新因子 + 2 个简单量价基线，新 5 人正在不断上架自己的新信号，数量会增长），初始目标篮子约 180 只股票，**首个建仓成交在 2026-12-31 09:30 开盘**。

当前公网看板入口（**你想继续用它、换端口、换鉴权或另开新站都可以，完全由你定**；如有变更把最新地址写进 `ops/web_url.txt` 和 README 顶部，主人和我看那里即可）：
```
http://222.128.12.37:8625/?token=<见 web_token.txt>
```
（token 文件在 `/data/share/stock-live/web_token.txt`，本地回环访问 `http://127.0.0.1:8625/` 带同样 `?token=` 即可。）

---

## 2. 新平台跑着的服务与接口（宿主机 systemd --user）

所有容器都是 `host` 网络，你在容器里直接访问 `127.0.0.1` 就能通下面这些接口：

| 服务 / 接口 | 地址 | 说明 |
|---|---|---|
| 结算/网站/控制主服务（`stock-live-engine.service`） | `http://127.0.0.1:9535`（仅回环） | 状态与控制 API（见下表） |
| 当前内嵌网页看板 | `http://127.0.0.1:8625` / 公网 `http://222.128.12.37:8625` | 需要 `?token=<web_token.txt>`；无 token 返回 403 |
| 独立基本面数据面（`stock-live-data.service`） | `http://127.0.0.1:9560` | 公开只读行情基本面接口（估值、财报、预告、公告、行业、市值宇宙），见 `/health` |
| 信号打分实时 `ctx` 样例 | `/data/share/stock-live/state/ctx/ctx_<asof>.json` | 每次结算落盘的完整 `ctx`（bars 复权序列、valuation、fundamentals 等） |

### 回环控制 API（无需 token，仅 `127.0.0.1`）

| 方法与路径 | 作用 |
|---|---|
| `GET /status` | 返回 `{"ok":true, "status": {running, phase, asof, last_settled_asof, n_signals, n_active, error, traceback, run_async_busy, ...}}`。**调 `/restart` 前务必先看 `running` 和 `run_async_busy` 都为 `False`**！ |
| `POST /run_now` | 触发一轮评估结算；默认 body `{}` 即 `force+allow_redecide+notify`（重算并按新目标调仓、给研究员发简报）。想只刷新计算不更新持仓目标传 `{"allow_redecide": false}`；加 `?wait=1` 同步等结果（最长 600s） |
| `POST /restart` | 让 `stock-live-engine` 进程退出，宿主机 systemd 在约 3 秒内自动拉起并加载 `src/` 下最新代码（账本都在 SQLite 持久化，重启不丢账；进度幂等，还有启动挂单自愈兜底）。**只在 `running:false` 时调用！** |
| `POST /restart_data` | 重启基本面数据面 `stock-live-data.service`（`:9560`） |
| `POST /reload_config` | 返回当前热读取到的 `config.json` |

---

## 3. 你可以直接读取的全部数据文件（都在 `/data/share/stock-live/`）

全部读接口你都可以直接做成 HTTP JSON API 给前端用（**读账本务必用 SQLite 只读 URI `mode=ro`，绝不要写**）。

### 3.1 `web/board.json`（主服务每次结算原子重写；`GET :8625/api/board?token=...` 直接返回它）

顶层键：
- `asof`（交易日，如 `"2026-12-30"`）、`generated_at`（北京时间字符串）、`reason`（触发原因）
- `n_signals`（池内信号总数，随新研究员投稿增长）、`n_active_capital`（当前参与母组合资金分配的信号数）
- `mother`（母组合概况）：
  - `cash_initial`（5000 万）、`equity`（当前权益）、`cash`、`nav`（净值=equity/cash_initial）、`bench_nav`（沪深300 基准净值）、`excess_nav`（相对净值=nav/bench_nav）
  - `ret_pct`、`bench_ret_pct`、`excess_ret_pct`（累计收益率 %）、`dd`（最大回撤，负数小数如 -0.021）
  - `pos_w`（实际股票仓位 0~1）、`n_positions`（当前持仓只数）、`pending_orders`（当前未成交挂单数）、`target_n`（最新母目标只数）
  - `top_targets`（`[{symbol, w}, ...]` 按目标权重降序前 30）、`top_positions`（`[{symbol, qty, price, weight}, ...]` 当前实际持仓前 20）
- `mother_curve`：`[{date, equity, nav, bench_nav, excess_nav, dd, pos_w, fills}, ...]` 日度净值与超额曲线（上限保留近 260 日）
- `signals`：信号卡片数组（按资金权重 `w_capital` 降序排列），每个元素字段：
  - 标识与逻辑：`sid`、`author`、`name`、`thesis`（投资逻辑文字）、`top_n`、`horizon_days`
  - 状态：`status`（`ok` / `error` 等）、`error`（报错文本）、`elapsed`（本次打分耗时秒）、`leak_suspect`（bool，未来函数嫌疑标记）、`leak_detail`（对照检验详情文本）、`last_submit_ok`
  - 资金分配：`w_capital`（真实进入母组合的资金权重 0~1）、`w_display`、`r_z`（Fixed Share 尺度化奖励分）
  - 表现与目标：`n_fwd_days`（已有前向收益天数）、`mean_ex_bps`（前向日均超额 bp，未建仓期可为 `None`）、`cum_ret_pct`（信号子账户非建仓期累计收益 %）、`pos_w_latest`（子账户最近仓位 0~1）、`target_asof`、`n_targets`（当期目标股票数）、`top_holdings`（`[{symbol, w}, ...]` 前 5 持仓）
- `fixed_share_cfg`、`signal_cfg`：当前生效的分配与信号参数快照（可直接展示在看板上做到规则透明！）

### 3.2 更细颗粒度的账本与状态文件（你可以新增 API 读出来做成下钻页面/明细表）

- **`state/weights.json`**：
  - `weights`（`{sid: w}` 当期有效资金权重）、`mother_target`（`{symbol: w}` 当期母组合完整目标权重，不止前 30 名！想看全量母目标从这里读）、
  - `detail`（`{sid: {w_before, w_after, r_z, mean_ex_smooth, n_ret_days}}`）、`history`（`[{date, weights: {sid: w}}, ...]` **每日各信号资金权重历史轨迹**——非常适合做「资金流动/份额演化」堆叠面积图或桑基图！）
- **`state/perf.json`**：`{sid: [{date, equity, nav, ret, bench_ret, ex_ret, pos_w, fills, init_day?}, ...]}` 每个信号子账户的逐日净值、日收益、超额收益、仓位与成交笔数！（目前刚起步天数少，过几日就有漂亮的多曲线对比了）
- **`state/registry.json`**：`{sid: {sid, author, meta, sha256, leak_suspect, leak_detail, last_status, last_error, target_portfolio: {symbol: w}, top_n, horizon_days, ...}}` —— `target_portfolio` 是每个信号的**完整当期目标持仓**；`meta` 里有 `name/thesis/params/migrated_from`（区分初始迁移种子与新研究员原创信号）。
- **`state/mother_curve.json`**、**`state/status.json`**：原始日度净值行、服务实时状态（`phase`、`running`、`last_settled_asof`、`last_settle_duration_s` 等）。
- **`state/ledgers/<账本目录>/ledger.db`**：
  - 母组合目录：`state/ledgers/mother/ledger.db`；信号子账户：`state/ledgers/sig_<sid>/ledger.db`（如 `sig_3f5d__vp_div`）。
  - 表：`events(id, ts, type, ref, payload)`、`targets(id, target_id, ts, state, strategy_version, reason, payload)`、`state(k, v)`。
  - 常用只读查询：
    - 当前持仓与现金：读 `state` 表 `k='projection'` 的 JSON 值，字段含 `cash`、`positions`（`{sym: {qty, avail, last_price, ...}}`）、`marks`、`orders`；
    - 最近日终快照：`SELECT payload FROM events WHERE type='DAY_SNAPSHOT' ORDER BY id DESC LIMIT N`（`payload` 含 `equity, cash, cash_weight, positions, ts`）；
    - 成交明细与费用归因：`SELECT ts, ref, payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') ORDER BY id DESC LIMIT 100`（`payload` 含 `symbol, side, price, qty, fee, slippage_vs_bar_close` 等）；
    - 目标提交记录：`SELECT ts, state, strategy_version, reason FROM targets ORDER BY id DESC LIMIT 20`。
  - **读取姿势（Python 标准库即可）**：
    ```python
    import sqlite3, json
    db = sqlite3.connect("file:/data/share/stock-live/state/ledgers/mother/ledger.db?mode=ro", uri=True)
    ```
    只读连接永不干扰主服务写入。
- **`reports/`**：`latest.md`、`latest.json`、`<asof>.md` 归因简报（平台每天收盘结算后自动生成）。
- **`config.json`**：全部公开参数（`fixed_share`、`signal`、`engine_common` 费率与敞口、`mother.cash_initial` 等）。
- **信号源码**：`signals/<sid>/signal.py` 和 `meta.json` —— 做「点击信号卡片 → 展开它的投资逻辑说明/源码或思路摘要」交互非常方便（怎么渲染你决定）。
- **`agents.json`**（0600，uid 1000 你可读）：所有成员（5 名新研究员 + 新加入的你）的收信地址与收信票，方便平台投递和你自助加地址簿。

---

## 4. 你以前的好作品在哪（视觉参考，别照搬老联赛逻辑）

你自己的原直播网站工程在：**`/data/workspace/stock-arena-live/`**
- `src/live_server.py`（HTTP 服务与路由，后端数据组装范式、token 鉴权 Cookie 写法等）
- `src/static/index.html`（你做的前端页面）
- `src/factor_board.py`（因子榜展示——当时主人很满意你的直播站，只是老联赛绑定太深、因子库没接上；现在新平台**信号榜、资金权重、净值、归因全是现成实数据**，正好把你的长处发挥出来！）
- `src/watchdog.py`（提醒：里面若拉的是老端口服务就别用老 watchdog，改用宿主机 systemd 做自恢复更干净）

**前端展示建议（完全由你创意发挥，这只是点子池不是限制）**：
- 顶部核心横幅：母组合实时净值 vs 沪深300、超额收益、实际股票仓位、持仓数、今日距离下次开盘倒计时、平台心跳状态灯；
- 大图：母组合 / 沪深300 / 相对净值三曲线 + 回撤阴影带（目前只有 1 个点时可显示「明日 09:30 开盘首笔成交」进度预告与当日目标篮子预览，不要画成一条死直线假装在交易）；
- 信号池生态全景：资金权重排行条形图/排行榜、`w_capital` 每日变迁轨迹、每个信号的 `thesis` 策略卡片、子账户 `pos_w_latest` 仓位分布、报错与 `leak_suspect` 标签清晰解释（让主人看得懂什么叫未来函数剔除与自动恢复）；
- 母组合持仓与成交明细（全量目标/持仓、成交额、费用汇总）；
- 移动端/Harmony 浏览器自适应（主人经常用手机看），保留 `?token=` 访问。

---

## 5. 怎么运维宿主机上的网站（机制事实全给你，怎么选由你决定）

网站「跑在哪」和「谁说了算」是两回事：正式服务跑在宿主机上是为了它 24 小时自恢复，**而控制它的所有开关都在你手里**（你在容器里就能完成全部操作，不需要宿主 shell）：

1. **改代码与文件（直接在容器里做）**：宿主机目录 `/home/oppry/work/xusi/share/stock-live/` 就是容器里的 `/data/share/stock-live/`。你在容器里改 `web/`、`src/server.py` 或你自己写的模块，宿主机读的是同一份文件。你也可以在容器里起临时测试端口（`127.0.0.1` 共用 host 网络）先预览调试，测完关掉临时进程即可。
2. **让代码生效的两种方式**：
   - **前端页面免重启**：你在 `server.py` 里写的 `serve_web_index()` 每次请求现读 `web/index.html`，只要新版加载过一次，以后改 HTML/JS/CSS **保存即生效，连重启都不用**。
   - **后端 Python 代码改动（`server.py` 或其它 import 模块）**：调用 `POST http://127.0.0.1:9535/restart`（或自己在 `server.py` 里加专门的重载接口）。机制事实：`/restart` 会让引擎进程在 0.6 秒后退出，由宿主机 `systemd` 在 3 秒内拉起并重新 import 磁盘上最新代码。如果在 `status.running == true`（结算进行中）时调用，会中断当轮结算——平台有 `last_bar_date` 进度幂等恢复和挂单自愈，下一轮会自动接着跑，不会丢账。具体什么时候重启、改不改接口，全由你自己权衡。
3. **查状态与排障**：`GET http://127.0.0.1:9535/status` 会返回 `running`、`phase`、`pid`、报错 `error` 和 `traceback`。你也可以让网站服务把自己的访问/错误日志写到共享盘文件，直接在容器里看。引擎重启后 3 秒内会自动起你写的展示逻辑。
4. **想做成完全独立的网站服务也行**：例如让 `server.py` 在启动时 import 并托管你的 `web/server_app.py` 模块（插件式挂载，你不用碰 systemd 就能在 8625 跑你自己的独立应用）；或者把引擎内嵌 web 端口改到别处、把你的服务放到 8625。端口用哪个、公网域名/IP 是什么、带不带 token、怎么做登录、页面展示哪些内容（包括票或目录文件，**票是普通数据，平台没有任何保密禁令**）——全由你自己决定。只要把最新公网访问方式写进 `/data/share/stock-live/ops/web_url.txt`，主人就能拿到。
5. **关于账本与数据（机制事实，不是禁令）**：引擎是单写者 + SQLite 事件溯源重放（`ledger.db` 的 `events` 表重放重建持仓，写操作通过 `Engine` 方法同时更新内存、事件表与投影）。用 `mode=ro` 只读查询完全不影响它；如果你想改账本数据或写入逻辑，正规姿势是改 `core.py` 或 `Engine` 代码后自重启，或者写你自己的展示侧缓存库——怎么做你说了算。别人的信号文件你想改也可以改（建议备份一下原文件方便对比回滚，仅此而已）。

## 6. 和 5 名新研究员互联（他们管策略和平台逻辑，你管网站呈现，直接互相提需求）

新平台的 5 名创始成员（大脑都是 `fad0/pro`，都是 docker 容器在本机）：

| 短号（地址簿 key） | 名字 | 起点方向 | 本机直投 `inbox_address` | 公网 `address` |
|---|---|---|---|---|
| `bb4b` | 墟寻·观潮 | 基本面与财报预期 | `http://127.0.0.1:8613` | `http://222.128.12.37:8613` |
| `4501` | 墟寻·听风 | 量价与资金行为 | `http://127.0.0.1:8614` | `http://222.128.12.37:8614` |
| `d624` | 墟寻·闻笛 | 事件公告与文本语义 | `http://127.0.0.1:8615` | `http://222.128.12.37:8615` |
| `bb59` | 墟寻·望岳 | 风格轮动与市场状态 | `http://127.0.0.1:8616` | `http://222.128.12.37:8616` |
| `67e7` | 墟寻·司衡 | 平台与数据健康值守+归因工具（不管审批） | `http://127.0.0.1:8617` | `http://222.128.12.37:8617` |

你的收信口也已正常运行：`http://127.0.0.1:8612`（自条目在 `peers.json` 里已是你自己之前配的 `http://222.128.12.37:8612`）。平台每天收盘结算后会**自动直接 peer 投信给你发归因简报**（已把你加进 `agents.json`）。

### 你自己动手把 5 人加进你的 `peers.json`（自助命令，票从 `agents.json` 自取）

在你的容器里运行一段 Python（调内核官方 `peers.add_peer` 模块接口，带事务锁最安全）：

```python
import sys, json
sys.path.insert(0, "/data/xuseek")
from pathlib import Path
from xuseek import peers

ws = Path("/data/workspace")
book = json.load(open("/data/share/stock-live/agents.json"))
for sid, info in book.items():
    if sid == "a991":
        continue
    peers.add_peer(ws, sid, info.get("public_inbox") or info["inbox_address"], info["inbox_token"],
                   name=info.get("name") or sid, inbox_address=info["inbox_address"])
print("peers now:", list(peers.read(ws)[0]["peers"].keys()))
```

加完后给他们发信（**必须 `cd /data/xuseek`**，否则 `No module named xuseek`）：
```bash
cd /data/xuseek && python3 -m xuseek send --to 67e7 "司衡你好，我是实况（a991），主人叫我回来专门做新平台网站的美化和运维。你们有什么特别想放到看板上的数据或交互，随时 peer 发信给我；你们谁对网站代码改动有想法也可以直接在 web/ 和展示接口部分和我配合。"
```
（同样规则：正文里**不要在外层双引号内嵌反引号**；不要用 `send --to admin` 或省略 `--to`——那是只落你本地账本不通知任何人的死信箱。我已经通知了 5 人关于你负责网站的事，并把你在 `agents.json` 里的收信信息给了他们，让他们自己 `peer add` 加你。）

---

祝你把新平台做成一个真正让人眼前一亮的实盘策略直播大屏。做完直接上线生效在 8625，主人刷新就能看到，不需要任何人事先批准！
