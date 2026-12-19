# Skill Hub 运行手册

第一次使用请按[项目首页](../README.md)完成安装与验证。macOS 三端自动模式请优先查看[交接与状态](mac-handsfree.md#交接与状态)和[旧版升级](mac-setup.md#旧版升级)。下文也涵盖早期单独运行的学习器和手工命令。

## 部署配置

| 配置 | 用途 |
| --- | --- |
| `SKILLHUB_OV_URL` | OpenViking 地址。使用 HTTPS，或已验证属于本机的 HTTP 地址。 |
| `SKILLHUB_OV_READER_KEY` | 读取私有 Experience 的凭据。 |
| `SKILLHUB_OV_READER_USER` | 明确指定读取身份；服务返回带用户名的 URI 时需要。 |
| `SKILLHUB_OV_PUBLISHER_KEY` | 仅在启用发布时使用，授予目标私有库的必要权限。 |
| `SKILLHUB_OV_PUBLISHER_USER` | 发布身份；同一用户的 Agent 才能复用该私有库。 |
| `SKILLHUB_OV_ACCOUNT` | 服务要求显式账号头时填写。 |
| `SKILLHUB_OV_ROLE_BROKER` | 个人服务可设为 `1`，改由本地受限进程访问客户端配置。仅用于不需要显式账号头的部署，详见[单密钥说明](mac-handsfree.md#同用户单密钥部署)。 |

凭据由服务管理器或本地密钥存储注入，不放进 Git 和 Agent 配置。使用服务端权限约束读写范围。

### 选模与常驻

- **跟随 OpenViking**：传入 `--follow-openviking --ov-python /绝对路径/到/OpenViking服务的Python --ov-account ACCOUNT`，不要同时传 `--endpoint`、`--model`。要求同机运行、使用兼容的 OpenViking 服务运行时。管理员凭据由同机辅助进程按需读取，不传给常驻进程；这并不构成操作系统级的账号隔离。服务配置尚未生效或运行中改了模型时，相关任务延后。
- **固定本地**：传入 `--endpoint http://127.0.0.1:10100/v1/chat/completions --model omlx/Inkling-2-Mini`。需要鉴权时使用 `SKILLHUB_REPLAY_API_KEY`。
- **长期运行**：把完整命令配置到用户级服务，在 macOS 可用 LaunchAgent。保留同一份仓库和 `--since` 水位，不要每次重启都改成当前时间。同一工作副本只运行一个发布进程。仓库不包含面向所有机器的自动注册服务。

## 评测与存储边界

启用 `mac_since` 的三端自动模式要求质量检查、独立对照和三端同版本试用。使用统计仅用于观察。此模式不接受 `--publish-drafts`，不适用下文的旧版直接晋升方式。

- 只扫描上线后修改、归属当前账号的私有经验文件；旧文件若被新会话更新，可能成为新输入。后台把发现的任务和扫描位置一起保存，后续轮询分批继续；同时复查目录开头并循环对账，不依赖递归列表严格按时间排序。
- `auto_learn.py` 的默认闸门是 `--gate-mode quality`：先做确定性的格式、触发条件与安全红线检查（`SKILL.md` 包格式、描述长度、`applies_when` 与 `does_not_apply` 条件、具体步骤、验收，外加 `scrub_check` 与 `AUTO_HOLD`/`HARD` 红线），再由 `auto_learn.py` 接入的一次独立模型调用复核触发条件与步骤是否连贯，该模式不生成盲测集。`hub_v3.evaluate_quality` 自身的模型复核回调是可缺省的可选参数，因此 `skillctl drain` 仍默认 `--gate-mode replay`。显式改用 `--gate-mode replay` 时才做闭卷对照：用正向、边界和负向用例比较无技能、旧版和候选，用例由另一轮调用只从经验生成，测试生成器不读取候选，更新时保留核心正向、边界和全部负向用例，其余回归用例按最近使用的窗口滚动，旧用例仍留在 Git 历史。在 `auto_learn.py` 下，带实测观测（`verified_observations`）、负责人确认的偏好修正（`owner_confirmed_preference`）或由使用遥测晋升的版本记为 `verified`（注：适用范围反馈本身不是执行证据，手工 `skillctl approve` 也不会写入 `maturity: "verified"`）；结构化经验草稿（`structured_experience`）与 Hermes 原生回流一律从 `auto-draft` 开始；其余没有显式指定成熟度的自动发布新版本记为 `trial`（评测等级 L1）。评测通过不代表已通过真实工具执行或宿主任务验收。安全和质量检查不等于完整隐私保证。
- 经验正文不进运行库 Git，也不写入日志。运行库会保存产出的技能和合成测试用例；不要把运行库自动推送到源码仓库。跟随模式使用云 VLM 时，模型调用不是离线的。
- 自动发布只面向 `learned-*` 私有技能。远端版本与本机记录不符时不覆盖。OpenViking 不提供原子的比对后替换；同一技能只保留一个发布进程。
- v1.4.0 包含[只读离线 CI](../.github/workflows/validate.yml)，在推送和拉取请求时运行校验与回归，未启用自动发布。

## 怎么排查

| 现象 | 先检查 |
| --- | --- |
| 后台正常，但没有新技能 | 确认 Agent Integration 提交了会话、OpenViking 已产生 Experience，而且修改时间晚于启动水位。没有经验时不会调用模型。 |
| 模型不可用或改了配置 | 核对 OpenViking 当前生效的 VLM，或本地路由是否可访问。跟随模式不另设备用模型。 |
| 有经验但没有发布 | 看后台结果是忽略、评测未通过，还是远端版本冲突；不要绕过质量门或可选盲测；草稿默认留在本地 Git，如需发布草稿需显式传入 `--publish-drafts`。也确认传入了 `--publish-private`。 |
| 发布了，但另一个 Agent 找不到 | 核对两个 Agent 的 OpenViking 身份和插件，开新会话后按任务语义搜索。同名本地技能可能影响实际选用。 |

后台将临时故障放回队列，按退避间隔重试；输入或模型格式异常只有限重试，敏感内容和质量拒绝不会自动放行。查看状态及恢复指定失败任务：

```sh
python3 auto_learn.py --queue-status
python3 auto_learn.py --retry-job JOB_ID
```

命令须从对应运行库执行。状态只列汇总和脱敏任务编号；修复故障后再恢复指定任务。

## 私有发布回滚

对私有技能，手工发布默认固定到指定版本；后台会同步已回读的同一版本，不会升回最新版。拿到准确标签后，先预览：

```sh
python3 skillctl ov-release SKILL --scope private \
  --tag skill-SKILL-OLD --expect-previous skill-SKILL-CURRENT
```

确认预览后加 `--apply`；传入 `--hermes-home` 可立即同步固定版。确认要重新跟随最新时，用目标标签、`--unpin --apply`。回读或 Hermes 写入失败会保留此前的成功记录。

## 兼容入口

- **单条或固定路线**：`python3 skillctl ov-cycle --help`、`python3 skillctl ov-worker --help`，[策略文件示例](../tooling/openviking-policy.example.json)。
- **按项目试点**：`python3 tooling/bootstrap_project.py PATH` 默认预览，`--apply` 才写入。使用已有独立用例时可搭配 `python3 skillctl drain --help`。
- **旧版无项目 hooks**：`python3 tooling/install_macos_daily.py` 默认预览。此模式只做内容门槛，不等同于 OpenViking 自动发现和独立回放。
- **原生技能目录与 Hermes**：`python3 skillctl sync --help` 可按 Git 标签同步。它不替代 OpenViking 的检索、学习和私有发布流程。

### 自动同步到 Hermes 原生目录

原生同步不需要任务插件。若要在本机 CLI 使用任务工具，请按[插件指南](../tooling/hermes-skillhub/README.md)安装并核对消息端隔离。

在私有发布的常驻命令中加上 `--sync-hermes-home "$HOME/.hermes"`，指定一个现有配置。
`--sync-hermes-home` 本身只做单向落盘：同步这份运行库中通过评测、且已经从 OpenViking 私有库读回
确认的版本到 Hermes 原生目录，不会上传 Hermes 的本地技能，不会移除已有副本，也不会覆盖同名的未托管
技能或手工改过的副本。要把 Hermes 本地技能吸进 Git 真源，可显式运行 `hermes_bridge.py` 或 `skillctl hermes-ingest`，两者默认只预览：预览不写 Git 技能提交、发布与三端原生同步，加 `--apply` 才写入这三项，但预览自身的查库步骤可能初始化一个空的 `.skillhub-state/queue.sqlite3`（`q` 与 `hermes_ingested` 表，0 条吸收记录）；也可以在自动学习常驻命令中加 `--ingest-hermes-home 目录`，它在每轮自动周期内以 `apply=True` 直接执行回流，只在 `--only` 指定单条经验 URI 时跳过（`auto_learn.py:536`），发布与草稿范围仍分别受 `--publish-private` 与 `--publish-drafts` 约束。
远端发布或 Hermes 写入失败时，后台会在下轮重新核对。先在 Hermes 新会话验证技能可发现。


## 私有技能停用与恢复

用 `python3 skillctl ov-retire SKILL --tag skill-SKILL-CURRENT` 预览。明确选择停用后加
`--apply`，可加 `--hermes-home` 归档未被编辑的 Hermes 托管副本。命令不会碰同名账号共享技能，
也不会删除 Git 标签。停用写入本地标记，阻止后台重新发布；用 `ov-release --unpin --apply` 显式恢复。
保留运行库的状态目录，否则不会保留停用标记、回滚固定或同步回执。两个已发布包不会被语义相似度自动合并；
需先归并内容并验证主技能，再显式停用旧包。[纠错与别名](private-skill-governance.md)

## 真实验收

`python3 evaluation_contracts.py FIXTURE_ROOT CONTRACT.json` 使用固定、只读的验证器核对隔离目录的
JSON、CSV 或文件摘要（L2），并可核对 Codex/Hermes 原生 JSONL 中的实际技能读取、工具结果和结构化输出（L3）。
它不会执行技能的命令，也不会把模型自报的 `used_skill` 当成工具轨迹。只给它批准的合成验收目录，
不要给它普通用户会话原文。自动生成的技能默认仍是 L1 试用，不因存在代表性验收而集体升级。

## 统一部署入口

`python3 provision_runtime.py init /绝对/运行库 --ref v0.8.0` 可预览独立运行库；
`update` 只更新程序白名单，不复制技能、评测数据、密钥或 SQLite。明确确认后加 `--apply`。
`python3 runtime_dispatch.py /绝对/配置.json` 只打印命令，`--run` 才运行。
用 `workflow` 选择 `automatic`、`fixed-routes` 或 `project`；只有必要时才保留旧入口。
自动模式用 `model.type` 选择 `gateway`、`follow-openviking` 或 `local`，
用 `targets` 声明 `openviking-private` 和可选的 `hermes` 配置；无共享默认项。配置不含密钥。
[模型网关部署与系统账号隔离](model-gateway.md)


### 自动同步到本机技能目录

自动运行配置可在 `targets` 中启用 `{"type":"openviking-private"}`，
再按需要加入 `{"type":"codex"}`、`{"type":"antigravity"}` 或
`{"type":"hermes","home":"/absolute/profile"}`。前两个目标沿用项目中已经
接入的全局技能目录，Hermes 只同步到指定配置。同步只发生在精确的私有版本
回读一致后；保护已有的非托管或本地修改文件。默认不分发 `auto-draft` 草稿（除非显式传入 `--publish-drafts`）。


## Hermes 原生复盘

这是独立的可选复盘入口，未配置时仍使用原有学习器。需要与 Hermes 1.0 兼容的安装目录（含其 Python 虚拟环境）和已部署的 Skill Hub 模型网关；网关当前仅允许经过策略许可且支持工具调用的 OpenViking `openai-codex` 路由。具体选用的模型仍跟随 OpenViking，不设第二个模型，也不会在失败时切换模型。升级时要让网关与学习器都使用新版源码。

对现有自动运行配置，在保留 `since`、`targets` 和原有网关策略的前提下，加入一个顶层字段：

```json
"native_hermes_root": "/absolute/path/to/hermes-agent"
```

可先以 `python3 runtime_dispatch.py /absolute/path/to/runtime.json` 确认生成的命令包含 `--native-hermes-root`，不加 `--run` 不会启动。实测优先使用合成输入、隔离运行目录，不配置私有发布或同步目标。回滚时删掉该字段并按现有方式重载学习器；既有私有技能、已保存的反馈、队列时点均不用删除。

复盘来源不等于原始聊天：Codex 适配器目前只提取受限的结构化信号，Antigravity 使用既有的经验交接。有些普通任务没有可以安全提取的证据，不会强制生成技能。原生复盘只停留在候选阶段；允许读取的是临时目录里的合格技能副本，不是任意文件，不能执行命令、联网浏览或改 Hermes 记忆。现有反馈页面使用同一个本地反馈队列，不另建模型服务。


### 不发布的真实模型冒烟测试

已有 OpenViking 网关策略时，可以用一个完全虚构、没有执行结果的例子检查原生工具调用。命令启动第二个临时套接字，不停原来的网关、不导入聊天、不写发布库：

```sh
python3 tooling/native_hermes_smoke.py \
  --gateway-python "$OV_SERVER_PYTHON" \
  --gateway-policy "$SKILLHUB_GATEWAY_POLICY" \
  --hermes-root "$HERMES_AGENT_ROOT"
```

默认反例没有执行结果，不应产生可发布候选。为同一命令加 `--exercise verified` 可运行有明确观察结果的正例，预期得到引用证据的候选。两个样例都不会正式发布。该检查证明模型网关和 Hermes 工具轮次可以通信，不是两版学习效果的对照数据。

隔离试用配置、准确版本验收与自动晋升边界见 [v1.1.0 隔离试用](isolated-trials-v1.1.md)。
