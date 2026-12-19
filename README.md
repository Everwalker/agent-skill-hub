# Agent Skill Hub

**把一次解决问题的方法，变成 Codex、Hermes 和 Antigravity 下次能自己找到的技能。**

项目首先要让用户在同类任务中少做重复指导和纠错。我们希望三个客户端能主动找到同一份方法，各自依据工具条件和验证结果使用它。详见[项目目标、使用边界与成效衡量](docs/project-goals.md)。

**开发版**　已增加[任务检索、按端试用与纠错反馈](docs/task-learning.md)。同一个版本可以在一个客户端正式使用、另一个客户端只读试用。OpenViking 全局自动发布仍要求独立对照和三端验证。

**正式版**　下文的下载和安装步骤对应 v1.3.0。该标签不含开发版功能。

Agent Skill Hub 是一个在本机运行的 Python 工具。它从 OpenViking 经验、会话结束时提交的方法和 Hermes 新增技能中整理可复用步骤，生成带适用条件、排除项和验收方法的 `SKILL.md`。本地 Git 保存每个版本，SQLite 记录处理进度，OpenViking 负责私有检索与分发。

[下载 v1.3.0](https://github.com/Everwalker/agent-skill-hub/releases/tag/v1.3.0) · [首次安装](docs/mac-setup.md) · [旧版升级](docs/mac-setup.md#旧版升级) · [验收规则](docs/mac-handsfree.md) · [故障与回退](docs/operations.md)

**从 v1.2.0 升级**请在更新运行库后检查 Antigravity 钩子和 Hermes 试用档案。更新程序会保留旧配置，已有安装无需重跑首次安装器。

## 它能帮你做什么

例如，一次导出有四条源记录和四条结果记录。只比总数会漏掉重复和缺失。你在工作中验证了按唯一编号对账的方法，系统可以把这套步骤整理成技能。下次请求核对另一批数据时，客户端可以根据描述自行选择它，无需记住技能名。

| 阶段 | 系统如何处理 |
| --- | --- |
| 采集 | 保存获准范围内的有限证据。合并同一来源的旧修订，保留去向 |
| 提炼 | 判断是否可迁移，查找相似技能，生成草案或更新已有版本 |
| 评估 | 用固定输入核对正常、边界和不适用场景，与无技能及已有稳定版比较 |
| 试用 | 在三个独立环境中检查实际读取、工具操作和结果，按标签与包摘要核验 |
| 分发 | 三端均通过后才自动晋升。私有库回读成功后同步原生目录，遇到手改文件保留原件 |

**适用范围**　v1.3.0 的三端自动模式面向 macOS，实测环境为 Apple Silicon。内置五类独立评估，覆盖导出清单对账、回归测试统计、功率守恒、分域温度标记核对和任务状态与回执核对。温度题只核对给定数据与标记，不能证明仿真求解正确。其他方法可以保留为草案。真实工作中的命中率与长期收益仍需观察。Linux 和 Windows 的完整服务流程尚未验证。

### v1.3.0 有哪些变化

- Codex 能识别嵌套工具调用的宿主完成记录。只有方法、缺少可靠结果时，评审不能直接将其晋升为已验证技能。
- Antigravity 改用具名钩子组，使用统计跳过工作副本。Hermes 仅在试用期间临时接入专用档案。
- `mac-status` 分端显示交接、试用和加载记录，并把需要处理的故障与草案提示分开。支持单用户 OpenViking 的[可选读写代理](docs/mac-handsfree.md#同用户单密钥部署)。

## 1. 下载和离线检查

需要 Git 和 Python 3.11 或更高版本。核心离线检查只用标准库。以下命令在 macOS 终端执行，后续步骤均从下载的仓库根目录开始。

```sh
git --version
python3 --version
git clone --branch v1.3.0 https://github.com/Everwalker/agent-skill-hub.git
cd agent-skill-hub
git describe --tags --exact-match
python3 skillctl validate
python3 skillctl doctor
```

正常情况下会看到 `v1.3.0` 和 `registry validated`。`doctor` 显示各端目录及 OpenViking CLI 的发现情况。此时没有后台服务，也不会调用模型或发布技能。

也可以从 [Release 页面](https://github.com/Everwalker/agent-skill-hub/releases/tag/v1.3.0) 下载 `agent-skill-hub-1.3.0.zip` 和 `SHA256SUMS`，放在同一目录后执行以下命令。ZIP 适合阅读和离线检查。**部署和升级请使用上面的 Git 克隆**，它保留了版本标签和历史。

```sh
shasum -a 256 -c SHA256SUMS
unzip agent-skill-hub-1.3.0.zip
cd agent-skill-hub-1.3.0
python3 skillctl validate
```

可选的离线回归测试为 `python3 -m unittest discover -s tests -q`。部分测试需要监听临时本机端口或 Unix socket。依赖真实 Hermes 安装的测试默认跳过。

## 2. 建立独立运行库

不要把每天生成的技能、队列和评测数据放进用于协作的源码仓库。运行以下命令先预览，再创建一个没有 Git 远端的本地运行库。已有安装请直接阅读升级部分。

```sh
R="$HOME/Library/Application Support/AgentSkillHub/OpenViking/registry"
python3 provision_runtime.py init "$R" --ref v1.3.0
python3 provision_runtime.py init "$R" --ref v1.3.0 --apply
python3 "$R/skillctl" validate
git -C "$R" remote
```

最后一条命令应无输出。以后在新终端运行命令前，先重新设置 `R`。源码中只有演示包和测试数据，不含开发者的工作记录。

## 3. 启用三端自动学习

先完成以下准备，再按[从零配置 macOS 服务](docs/mac-setup.md)设置网关、身份、启动水位及常驻进程。只安装下面的钩子不会启动学习器。

- 同机 OpenViking 已开启经验提取，具备私有经验读取和私有技能发布权限。模型支持工具调用。准备可导入 OpenViking 的 Python 环境。
- 三端客户端已安装、登录且能正常工作。当前试用器从 `~/.local/bin/` 查找 `codex`、`hermes`、`agy`。Hermes 使用标准安装布局，主网关须支持多档案按需启停。Codex 与 Hermes 的专用试用要求可用的 `gpt-6.3-astra`。Antigravity 需要支持 `stream-json` 的 CLI。
- 先决定允许收集的工作范围和允许使用的模型服务。**本机运行仍可能产生云端请求与费用。** 模型评审会使用筛选后的证据，原生试用会调用客户端。请勿将不允许发送的工作资料接入对应路由。

首次安装 Codex 和 Antigravity 的收尾适配器时，先预览配置变更。第二条会备份现有配置，注册 SessionStart、Stop 和本地 MCP。安装后按客户端提示检查并确认钩子来源，再开启新会话。

```sh
python3 tooling/install_macos_daily.py --handsfree
python3 tooling/install_macos_daily.py --handsfree --apply
```

默认只允许符合规则的独立会话。若要接入项目，请在**首次执行上述两条命令时**都追加 `--capture-root "$HOME/Projects/example"`，替换为真实存在的目录。可重复指定。此范围只限制直接收尾适配器，OpenViking 的经验范围由其自身集成和账号决定。Hermes 的技能回流与使用统计由后台处理。

已有适配器时安装器会拒绝覆盖。省略 `--handsfree` 会使用旧的独立会话直接安装流程，不具备本页描述的三端晋升要求。

## 4. 验证与日常使用

启动服务后，在已授权范围内正常完成工作。第一次可以用虚构清单做一次可核验的对账，随后用另一份数据提出类似请求，不点名技能。按下面的顺序检查运行情况。

```sh
python3 "$R/skillctl" mac-status
python3 "$R/auto_learn.py" --queue-status
git -C "$R" log -5 --oneline
git -C "$R" tag --list 'skill-learned-*'
```

| 观察结果 | 如何理解或处理 |
| --- | --- |
| 没有心跳 | 核对运行库路径、`mac_since` 和学习进程是否真的启动 |
| `warnings` 非空 | 查看对应阶段及最近成功时间。网关故障时先查 socket 和模型路由 |
| `pipeline.result.hosts` | 对比各端启动、暂存、交接、评审和试用记录。核对 `last` 的时间戳，钩子计数从升级后开始 |
| `advisories` 非空 | 查看 `drafts.result` 中超期、来源失效、已被取代和缺少评测的数量。历史草案仍保留 |
| `source_missing` | 来源已不可读，历史记录保留。恢复同一修订或产生新修订后再处理 |
| `needs_evidence` | 需要更可靠的结果，草案在 `.skillhub-state/drafts/`，不会直接安装 |
| `released` | 已写入本地 Git。检查 `catalog/` 的成熟度和 `publication`，确认是否已分发 |
| `usage` 有读取 | 客户端确实读过技能，是否改善结果还要看任务验收 |

默认运行不需要逐条审核。无需启动历史回填或手动批量发布草稿。普通 `queue-status` 属于旧项目试点，与自动学习队列分开。

## 5. 升级、暂停与卸载

1. 先停止学习器和网关。备份运行库、隐藏的 `.git` 和 `.skillhub-state`、运行配置以及客户端原配置。记录当前程序版本。
2. 在干净源码目录执行下方命令。升级只同步程序清单，保留私有技能和已有工作记录。
3. 按[旧版升级指南](docs/mac-setup.md#旧版升级)迁移钩子、确认试用档案暂停状态，再恢复服务。保留已有 `since`、`mac_since` 和采集范围。尚未启用三端模式的用户需先完成三端配置。

```sh
R="$HOME/Library/Application Support/AgentSkillHub/OpenViking/registry"
git fetch origin --tags
git switch --detach v1.3.0
python3 provision_runtime.py update "$R" --ref v1.3.0
python3 provision_runtime.py update "$R" --ref v1.3.0 --apply
python3 "$R/skillctl" validate
```

暂停时停止对应进程和自建的开机启动项。卸载时从 Codex 和 Antigravity 配置里移除本工具的钩子与 `skillhub_local`，对照 `~/Library/Application Support/AgentSkillHub/daily-preinstall-config/` 备份保留后来新增的其他设置。先归档私有运行库，确认无其他服务使用后再清理。已同步的技能和远端私有副本需要单独核对。

进一步阅读 [模型网关](docs/model-gateway.md) · [隔离试用](docs/isolated-trials-v1.1.md) · [版本治理](docs/private-skill-governance.md) · [通用架构及兼容命令](docs/architecture-v2.md)
