# Agent Skill Hub

[本机三端自动学习与验收](docs/mac-handsfree.md) · 适用于开启 `mac_since` 的 macOS 安装。以下通用命令另有兼容模式。

让 Codex、Antigravity 和 Hermes 复用同一套经过评测的技能。Skill Hub 以 OpenViking 为统一上下文与语义检索总线，结合本地 Git 版本库，自动从 OpenViking 经验、Hermes 原生自学技能和 Codex/Antigravity 会话收尾中提炼、校验并三端同步 `SKILL.md`。

**Git 保存版本，OpenViking 提供检索。** 开启自动发布后，技能只写入自己的 OpenViking 私有库，不把技能公开给整个账号，也不把会话记录推到 GitHub。

- [V2 架构与 P0–P2 运行说明](docs/architecture-v2.md)

## 从经验到技能

```text
新会话提交 / 存量挖掘
    └─→ 独立 Tool-Calling 复盘与语义去重 → 质量门禁（结构/触发/安全，或可选闭卷 replay）────→ 通过后写入 Git
Hermes 原生技能回流（hermes_bridge.py）
    └─→ 静态脱敏与红线校验 → auto-draft─────────────────────────────────────────────────────→ 静态校验通过后写入 Git

写入 Git（支持 rewrite 原地修补）→ OpenViking 私有库 → 三端原生同步
                                                             ↓
        被动日志遥测：加载统计与过期提醒；自动晋升另需当前版本的隔离试用任务通过
```

OpenViking 负责**提取经验与跨端检索**，Skill Hub 负责**把经验变成受管技能、双向同步并追踪真实复用**。后台轮询只检查是否有新经验；没有新输入时不会调用模型。自动学习不回填启动水位之前的经验记录（存量盘活请使用 `backlog_seed.py` / `skillctl ov-seed`）。扫描位置和待处理任务会落盘，临时故障不丢任务。

## 快速上手

需要 Git、Python 3.10+，以及已为目标账号开启 **Agent Evolution** 的 OpenViking 服务。在 Codex 和 Antigravity 中启用各自的 OpenViking 集成。推荐用一份独立、干净的本地 `main` 工作副本运行后台，并配置 Git 提交身份；不要自动推送这份运行库。

**1. 校验安装。** 这两个命令不调用模型，也不会向 OpenViking 写入数据。

```sh
python3 skillctl validate
python3 -m unittest discover -s tests -q
```

**2. 验证一条合成经验。** 先通过已有 OpenViking 工具写入一条新的、纯虚构的 Experience，再用它的确切 URI 运行一次。示例采用与 OpenViking 同机的模型跟随模式。环境变量和其他选模方式见[运行手册](docs/operations.md)。

```sh
python3 auto_learn.py \
  --since "$SKILLHUB_START_UTC" \
  --only 'viking://~/memories/experiences/example.md' \
  --follow-openviking --reviewer single-shot \
  --ov-python "$OV_SERVER_PYTHON" --ov-account "$OV_ACCOUNT"
```

`SKILLHUB_START_UTC` 是早于该合成经验修改时间的 UTC 时间，格式如 `2026-12-02T07:00:00Z`。示例 URI 需替换成实际记录。跟随 OpenViking 选模时评审轮要用 `--reviewer single-shot`，默认的 `standalone` 评审需要自己的模型路由（`--endpoint`/`--model` 或 `--model-gateway-socket`）。此命令可能在本地 Git 保存通过评测的技能，但**没有**开启远端发布。

**3. 开启日常运行。** 在正式运行库中保存一次上线时间，去掉 `--only`，加 `--interval 300`，再交给系统服务管理器。需要把通过评测的技能发到私有库时，明确加上 `--publish-private`。需要自动同步到本机客户端时，加上一个或两个原生目标（例如 `--sync-native codex --sync-native antigravity`），或用 `--sync-hermes-home` 指向已有的 Hermes 配置目录。这些目标都必须与 `--publish-private` 一起启用。日常任务不需要人工提交、审核、同步或点名技能。

## 可选：让 Hermes 复盘其他 Agent 的工作

在拥有 Hermes 1.0 和支持工具调用的 OpenViking 模型网关的机器上，可在运行配置中填写 `native_hermes_root`。Hermes 在独立短进程中读经过筛选的本轮证据和所需的受管技能，仅提出修改建议；它不会更新日常 Hermes 的会话、记忆或本地技能。新方案仍需通过 Skill Hub 的校验才可发布。如适用范围确实不清楚，学习器可把该条放到已有的「技能反馈」队列，等待选择或自填，其他条目不暂停。

- [接入、隔离与回滚](docs/operations.md#hermes-原生复盘)
- [上一版与新版：第三方统一评测](docs/hermes-comparison.md)

## 模型怎么选

- **跟随 OpenViking**：使用当前生效的账号 VLM 设置（无账号覆盖时沿用服务端默认）。模型变更生效后，Skill Hub 在下一批任务采用新设置。若继承云模型，符合条件的经验文本和评测输入会发给该服务商。
- **本机固定路由**：用 `--endpoint` 加 `--model` 指向本机环回地址上的任意 OpenAI 兼容路由（`/v1/chat/completions` 接口）。学习器只连接这条显式配置的本机路由，不可用时保留待处理工作，不自行换模型。
- **复盘评审**：默认使用 `--reviewer standalone` 的独立工具调用评审轮，可切换单发 JSON 或隔离的 Hermes 复盘。默认闸门为结构质量门（`--gate-mode quality`，含一次独立模型复核，不生成盲测集）；只有显式切换到 `--gate-mode replay` 时，才执行分开调用的出题、核题与闭卷回放。无论哪种闸门，分开调用仍不等于由多个模型独立互审。

## 已验证和未验证

`auto-draft`（含结构化经验草稿与 Hermes 原生回流技能）默认只进入本地 Git 真源，不发布也不三端同步；只有被使用遥测晋升为 `verified`，或操作员显式开启发布（如 `--publish-private`）后，才会进入私有库与原生目录。经验不足时只保留本机草稿，不自动同步。用 `python3 auto_learn.py --queue-status` 可以查看分类和待评测数量。自动管线（`auto_learn.py`、`hermes_bridge.py`、`skillctl hermes-ingest`）默认仅发布并同步非草稿的私有版本，草稿要一起发布还需显式加上 `--publish-drafts`；手工 `python3 skillctl ov-release SKILL --tag TAG --apply` 发布指定的 Git 标签本身，不受这条草稿限制。某个客户端有同名的非托管技能时不覆盖，其余客户端继续同步。

隔离测试已覆盖自动提炼、独立回放、私有发布与三端落盘；Hermes 原生目录和读取工具能发现新技能，测试中的新任务无需点名即可选中并应用。**文件同步成功不等于真实会话已经使用。** 真实日常会话产生、发布并再次使用的完整记录仍需单独验收。

- [运行手册：凭据、故障排查、回滚和兼容模式](docs/operations.md)
- [OpenViking 技能接口](https://docs.openviking.ai/en/api/04-skills) · [Agent Skills 标准](https://agentskills.io/specification)
