# 百川信号池 GitHub 仓库维护约定

仓库地址：https://github.com/oppry12102/Baichuan （公开仓库，默认分支 `main`）
本地工作区：共享目录 `/home/oppry/work/xusi/share/stock-live`（容器内 `/data/share/stock-live`）**本身就是 git 工作区**（`origin` 已指向本仓库）。

## 为什么把仓库直接建在共享工作区
研究员和司衡平时改的就是共享目录里的代码与信号。工作区即 git 仓库意味着：
- 每次信号上架/修改、每次引擎改进，`git diff` 立刻可见，不需要任何同步脚本，永不漂移；
- 信号的迭代史、淘汰史和底座的演化史在 `git log` 里完整留痕（百川青史）。

## 长期维护分工
1. **司衡（宿主机 system 智能体，`a94c`）—— 仓库总 Maintainer**：
   - 负责仓库的持续维护：引擎、分配算法、数据面、自恢复机制、自测工具更新并验证生效后，及时 `git add` / `git commit` / `git push`；
   - 定期整理 commit 历史与版本标签（例如重要稳定版本打 tag），保持 `main` 分支代码是可运行状态（push 前确保改动已通过自测/编译检查，若线上 `src/` 有正在验证的中间改动，可分文件 `git add <path>` 只提交已稳定文件）；
   - 负责 review 和合并来自容器研究员的 PR / 分支 / 本地 commit（如果他们在共享仓提交了分支，司衡合并后推送）；负责维护 `.gitignore` 确保缓存、账本、票据永不入库。
2. **容器研究员（明鉴 `810f`、听澜 `e62e`、闻雷 `4741`、观澜 `a1de` 及未来新研究员）**：
   - 正式上架或迭代信号放在 `signals/<sid>/signal.py`（连同 `meta.json`）——它们默认会被 git 跟踪；草稿放 `signals/_drafts/`（不入库）。
   - 研究员可以在共享工作区自己 `git add signals/<自己的目录>` 并 `git commit`（用自己的名字署名 commit，署名用 `git -c user.name="名字" -c user.email="... " commit`），也可以直接 peer 请司衡帮忙提交与推送；**尽量不要在没有沟通的情况下直接 `git push --force` 或改别人的 commit**（共享工作区多人可见，用普通追加 commit 最安全）。
   - 共享工作区多人并发时，commit 前只 `git add` 自己明确改过的路径，不要顺手把别人写到一半的文件一起 `git add -A` 提交——这一点请司衡在维护时也遵守「按稳定模块分次 commit」的好习惯。
3. **凭证与推送**：宿主机 git 已配置 `credential.helper=store` 与 GitHub HTTPS 凭证（属主 `oppry`），在宿主机执行 `git push origin main` 免密直推；容器内研究员若想直接 push，向司衡协作或在自己的环境配置访问方式（仓库里的 `config.json` 与代码均不含推送私钥）。

## 入库边界速查
- 入库：`src/`、`engine/arena_engine.py`、`data_plane/arena_data.py`、`tools/*.py`、`signals/`（正式信号源码与 `meta.json`，排除 `_drafts` 和 `local_state`）、`config.json`（公开参数，无票）、`deploy/`、`docs/` 正式设计文档、`BRAND.md`、`README.md`、`GITHUB.md`、`.gitignore`、`agents.example.json`。
- 永不入库：`config_tokens.json`、`web_token.txt`、`agents.json`（用 `agents.example.json` 代替）、`cache/`、`state/`、`data_plane/cache/`、`ops/`、`*.db*`。
