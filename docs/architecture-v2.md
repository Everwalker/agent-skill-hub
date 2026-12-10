# Skill Hub V2 架构与运行指南

V2 把「经验进来、技能出去、用得怎么样再回来」连成一条闭环。Git 仍是技能真源和版本记录，OpenViking 仍是检索与记忆层，三端原生目录承接普通非草稿私有版本；v1.1.0 隔离试用版本只下发到指定试用端（普通草稿仍需显式 `--publish-drafts`）。本文给出 P0 到 P2 的完整数据流、各层职责、迁移步骤和日常运行命令。手工运维与单次写入命令（如 `skillctl sync/publish/ov-release/ov-retire`、`hermes_bridge.py`、`skillctl hermes-ingest`、`backlog_seed.py` 以及 `usage_tracker.py scan --promote`）默认先预览，确认后再加 `--apply`；其中 `usage_tracker.py scan` 会把只读扫描到的遥测计数写入本地状态库 `.skillhub-state/queue.sqlite3`（晋升提交仍需 `--promote --apply`），`hermes_bridge.py` / `skillctl hermes-ingest` 在不加 `--apply` 预览时仅不写 Git 技能、发布与原生同步，但其查库步骤可能初始化空的 `.skillhub-state/queue.sqlite3` 结构（`q` / `hermes_ingested` 表，0 条吸收记录）。自动学习主程序 `auto_learn.py` 则按传入开关（如 `--publish-private`、`--ingest-hermes-home`、`--promote-by-usage`）直接执行本地 Git 写入、发布或晋升，不接受 `--apply` 参数。

## 1. 数据流总览

```text
OpenViking Experiences、Codex / Antigravity Stop 信号（本轮证据）
    └─→ 统一评审（默认质量门 / 可选盲测回放）────→ Git 真源
Hermes 原生技能回流（hermes_bridge.py）
    └─→ 静态脱敏与红线校验 → auto-draft──────────→ Git 真源

Git 真源 ─┬─→ OpenViking 私有库
          └─→ 三端原生技能目录
                    ↓
三端会话日志（只读被动扫描）→ 使用计数 → 晋升为已验证版（verified）/ 过期告警 → 下一次评审与退役决策
```

- 采集与学习是分开的。Agent 收尾只交出本轮的有界事实，经验正文由 OpenViking 提取，学习器只读取归属于当前账号的私有经验。
- 评审由多次互相隔离的模型调用组成。默认闸门是结构质量门 `--gate-mode quality`（结构、触发条件与安全红线，另加一次模型复核）；改用 `--gate-mode replay` 时才做闭卷盲测，比较「无技能 / 旧版 / 候选」三组结果，只有候选严格更好才写入 Git。
- 写入顺序固定为先 Git 提交与标签，再发布到 OpenViking 私有库，最后同步三端原生目录。任何一步失败都不推进到下一步，也不会改写已经成功的 Git 记录。
- P2 的使用遥测把「技能有没有真的被加载」带回来，成为晋升和退役的证据，不再依赖人工回忆。

## 2. P0 分级信任与质量门禁

| 机制 | 责任 |
| --- | --- |
| 分级信任 | `catalog/<name>.json` 的 `maturity` 记录可信级别。`auto-draft` 默认只留在本地 Git 真源，`trial` 是通过默认质量门（`--gate-mode quality`，无需盲测集）或可选盲测回放（`--gate-mode replay`）且未显式指定其他成熟度时的默认自动版本，`verified` 代表已由实测结果（`verified_observations`）、负责人确认的偏好修正（`owner_confirmed_preference`）或使用遥测晋升（注：适用范围反馈本身不是执行证据，手工 `skillctl approve` 也不会自动写入 `maturity: "verified"`）。开启 `--publish-private`（配合 `--sync-native` 或 `--sync-hermes-home`）后发布并同步到客户端的是 `trial` / `verified` 这类非草稿私有版本，只有再显式加上 `--publish-drafts` 时 `auto-draft` 才一起发布与同步。 |
| 原地更新 | 同一名称的新做法走 `skillctl correct` 与 `skillctl alias`。版本递增、名称不变、`catalog` 原地替换，Git 标签保留全部历史，不会为一次修正新建第二个技能包。 |
| 语义去重 | `skill_governance.duplicate` 只在本地现行版本与 Git 标签一致的托管技能中比较步骤顺序、适用条件、排除条件与验收，并要求另一次模型判断确认。检索分数和相似度都不作为结论。 |
| 红线拦截 | `skillctl.scrub_check`（模块函数，非 CLI 子命令）与确定性红线（`skillctl.AUTO_HOLD` / `experience_triage.HARD`）按规则模式拦截凭据、邮箱、主目录/盘符路径（`/Users/`、`/Volumes/`、`/home/`、盘符）、高危破坏性命令以及中英文「忽略之前指令 / 跳过审查」类注入文本；`/tmp/`、`/private/`、`/var/folders/`、`~/` 等临时与私密路径由输入投影（`experience_triage.PATH` / `QUOTED_PATH`）和 Hermes 脱敏器（`hermes_bridge.MACHINE_PATH` / `QUOTED_MACHINE_PATH`）单独识别并脱敏。同时，学习器在评审提示词中进一步约束模型排除改写运行状态或不可移植的步骤。模型路由只接受显式配置的本机端点或 OpenViking 当前 VLM，不可用时不自行换模型。 |

成熟度按证据来源决定：结构化经验草稿（`structured_experience`）与 Hermes 原生回流技能一律从 `auto-draft` 开始，`hub_v3` 的质量门或盲测发布在没有显式指定成熟度时记为 `trial`，带实测观测（`verified_observations`）、负责人确认的偏好修正（`owner_confirmed_preference`）或由使用遥测晋升的版本记为 `verified`。默认评审是结构质量门（`--gate-mode quality`），闭卷盲测回放仍通过 `--gate-mode replay` 保留为可选评审方式，通过质量门或盲测回放都不等于真实会话已经使用过它。

## 3. P1 去耦评审与三端闭环

- `skill_reviewer.py` 把复盘与提炼放进独立的模型轮次。评审输入只有被明确选中的证据和用例，不读会话原文、盲测答案或其他记忆，也不能指定执行器或替学习器写入。
- `model_gateway.py` 给提炼、出题、核题、回放和复盘提供同一个路由入口，按显式配置选择本机端点或 OpenViking 当前 VLM，并记录实际使用的模型。路由不可用时保留待处理任务，不降级到未配置的模型。
- `hermes_bridge.py` 把 Hermes 原生技能吸进 Git 真源。放行前先过与 `skillctl.AUTO_HOLD`、`experience_triage.HARD` 同级的红线：拆开的 `rm -r -f /`、`rm --recursive --force ~`、管道到绝对路径 shell、`mkfs`/`dd if=`、`git push --force` 与 `+ref`、以及中英文注入措辞（忽略指令、跳过审查）一律拦下。通过的技能按 `auto-draft` 发布，评测证据标明 `static-sanitized-ingest`，防护不依赖英文措辞，行为验证仍未发生。声明 `requires.env/bins/binaries/os/config` 等嵌套环境要求的技能默认按环境绑定跳过。源目录的每个祖先都会做符号链接检查，`catalog/` 或 `skills/` 目录本身被符号链接替换时在写任何文件之前失败关闭。机器私有路径（`/Users/…`、`/private/…`、`/var/folders/…`、`/tmp/…`、`~/…`、盘符路径）在正文与代码块内一律替换成 `[本机路径]`。新版本失去某个引用时，发布同时从磁盘与 Git 树删除旧引用，标签、目录与摘要始终一致。内容未变的技能不再写 Git，但仍按 `catalog` 记录的当前版本重试发布与原生同步，使用遥测晋升出的补丁版本因此被补发，不会回退到吸收记录里仍指向旧版本的标签。`hermes_bridge.py` 与 `skillctl hermes-ingest` 默认 `include_drafts=False`：`auto-draft` 只留在本地 Git 真源，直到被使用遥测晋升为 `verified`，或操作员用 `--publish-drafts` 显式选择发布草稿后，才进入私有库与三端目录。
- `turn_review.py` 与 `daily.py` 用同一套判定处理两端 Stop 信号（是否真正结束、是否属于本项目、是否已报错），交出有界的本轮事实，例如测试通过计数或已确认的工作流偏好，写入运行库等待学习器处理。

## 4. P2 使用反馈与存量盘活

### 被动使用遥测 `usage_tracker.py`

只读扫描三端已经在写的会话日志，只有对规范托管路径的成功读取才计数，判定标准与验收工具 `evaluation_contracts.py` 一致。Codex 取无错误完成的 `mcp_tool_call` 读取；`function_call`/`custom_tool_call` 必须按 `call_id` 配对到无错误的输出行才计数，仅有调用不计数，而且工具要确实在读文件：非 shell 工具得是 `read_file` 这类读取工具，shell 调用里要有 `cat`/`sed`/`rg` 这类读命令，`echo`、`ls` 只是打印路径不算加载；`command_execution` 需要 `exit_code` 为 0 且真的执行读命令。Hermes 的 `skill_view` 或 OpenViking 读取必须配对无错误的 `tool_result`，失败或未确认的 `tool_use` 不计数。Antigravity 需要配对的非错误结果，或事件本身被标记为完成。路径必须匹配 `viking://~/skills/<skill>/SKILL.md`、`viking://user/<user>/skills/<skill>/SKILL.md`，或以 `~`、`/Users/…`、`/home/…`、`/root` 为根的 `.agents/skills/`、`.hermes/skills/`、`.gemini/config/skills/` 形态，`/tmp` 下无关的同名副本永不计数。输出正文自己写明 `ok: false`、`success: false`、`error` 或非零退出码的调用同样不计数。`session_id` 取日志文件相对扫描目录的路径哈希，不同会话目录里的同名日志不会并成同一会话。

- 符号链接目录与文件不跟随，超过 16 MB 的文件和超长行直接跳过，坏行跳过且不中断整次扫描。
- `skill_usage_events(host, session_id, skill)` 用主键去重，同一会话同一技能只记一次，重复扫描不会虚增计数。`skill_usage` 汇总各端计数与最近使用时间。
- 加载统计的候选条件仍为 `maturity` 是 `auto-draft`、`trial` 或从未标注，且加载次数不少于 `--min-loads`。v1.1.0 常驻自动晋升还需同版本的已验证试用结果；手动运维命令保持兼容。晋升会提升补丁版本：重写 `SKILL.md` 为规范四行头（去掉 draft 标记），更新 `catalog/<name>.json`（新版本、`maturity: "verified"`、`promoted_by: "usage-tracker-v1"`、`usage_loads` 与新 `package_sha256`），catalog 与技能包同一提交，并新建 `skill-<name>-<新版本>` 标签。旧标签保持原样、仍是其发布内容的忠实记录，`skillctl validate`、`skill_governance` 与 learner 的标签核验在晋升后继续闭环。提交只发生在干净的 `main` 上。
- 过期只告警不删除。长期没有任何加载且登记时间超过 `--stale-days` 的技能进入 `stale_candidates`，由负责人复核后自行执行 `skillctl ov-retire`。

### 存量盘活 `backlog_seed.py`

- 递归分页读取 `viking://~/memories/experiences` 与 `viking://~/memories/preferences`，接受含空格与中日韩文件名的路径，跳过 `.abstract.md`、`.overview.md`、`.source.json` 等派生文件和任何越界路径。候选 URI 用 `ov_hub.SEGMENT` 语法校验，后续管线会拒绝的 URI 不会入队。
- `score_memory` 先挡住明确的密钥与隐私引用：与 `experience_triage.HARD` 同级（私钥、`sk-`、`ghp_`、邮箱、`{{ov_privacy:}}`、危险命令与注入措辞），外加 `api_key`、`password`、`passphrase`、`secret`、`token`、`bearer` 跟 `:` 或 `=` 的常见键值写法；再拒绝过短内容，按结构分节、条目列表、验证线索与噪声打分。
- `seed_queue` 默认只预览。加 `--apply` 时用 `learner_state.key(uri, mod_time, source=<OpenViking 身份>)` 写入 `auto_jobs` 并标记 `seeded=1`（旧库缺该列时先补 `ALTER TABLE`），学习器据此区分刻意入队的存量与轮询发现，`mod_time` 早于启动水位的存量记忆同样可被消费。同时尊重既有 `auto_jobs` / `auto_seen` 去重，已处理过的 URI 不会被重复排队。入队之后仍走原有的分类、评审闸门（默认质量门 `--gate-mode quality`，可选 `--gate-mode replay`）与发布流程，不存在旁路。

## 5. 从 v0.9.0 迁移与日常运行

`v0.9.0` 已经具备经验采集、盲测、私有发布与三端落盘。升级到 V2 只在同一个运行库 `.skillhub-state/queue.sqlite3` 里新增使用遥测表 `skill_usage_events`、`skill_usage` 与 Hermes 回流表 `hermes_ingested`，并给已有的 `auto_jobs` 补一列 `seeded`（`ALTER TABLE`），不迁移技能内容，也不改动既有标签。

```sh
# 先固定要运行的提交，不要用会移动的 main
git fetch --tags
git worktree add --detach ../skillhub-v2 RELEASE_REF
cd ../skillhub-v2
python3 skillctl validate
python3 -m unittest discover -s tests -q
```

1. 沿用 v0.9.0 的运行库与启动水位，不要重置 `.skillhub-state/`。`usage_tracker` 在同一个 SQLite 中新增 `skill_usage_events` 与 `skill_usage`，`hermes_bridge` 新增 `hermes_ingested`，`learner_state` 与 `backlog_seed` 给既有 `auto_jobs` 补 `seeded` 列（`ALTER TABLE`），历史队列游标 `auto_cursor`、`auto_seen`、已发布技能与既有 Git 标签保持不变。
2. 学习后台继续用原来的配置与参数，包括 `--since` 水位、`--publish-private` 和原生同步目标。
3. 先预览使用遥测，再决定是否晋升。

```sh
python3 usage_tracker.py report
python3 usage_tracker.py scan --min-loads 2 --stale-days 30 --promote
# 上面的命令只打印计划，Git 不变。确认预览后追加 --apply
python3 usage_tracker.py scan --min-loads 2 --stale-days 30 --promote --apply
python3 skillctl validate
```

默认日志目录是 `~/.codex/sessions`、`~/.hermes/sessions`、`~/.gemini/antigravity/brain`，可以用 `--codex-dir` 这类参数或 `SKILLHUB_CODEX_LOGS` 这类环境变量改写。

4. 盘活存量记忆，同样先预览再入队。

```sh
# 只读身份即可，不需要发布凭据
export SKILLHUB_OV_URL=... SKILLHUB_OV_READER_KEY=...
python3 backlog_seed.py --roots experiences,preferences --limit 10 --min-chars 80
python3 backlog_seed.py --query 审计 --limit 5
# 确认候选列表后入队
python3 backlog_seed.py --apply
python3 auto_learn.py --queue-status
```

5. 复核过期技能。遥测只报告，撤销远端发布仍走显式命令。

```sh
python3 usage_tracker.py report --min-loads 3 --stale-days 60
python3 skillctl ov-retire learned-NAME --tag skill-learned-NAME-VERSION
```

## 边界

- 使用计数只说明日志里出现过对某个托管 `SKILL.md` 的成功读取，不说明该技能在当前任务里被正确应用，也不能替代盲测与真实会话验收。
- 存量入队不改变质量闸门。打分高只说明值得评审，不说明可以直接发布。
- 晋升是自动产生的 Git 提交，会产生新的补丁版本与标签，旧标签不改。要撤销就用 `git revert` 对应提交，并按需要执行 `ov-retire`。
