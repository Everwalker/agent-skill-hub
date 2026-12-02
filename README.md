# Agent Skill Hub

让 Codex 和 Antigravity 复用同一套经过评测的技能。Skill Hub 从 OpenViking 的经验中找出可重复的方法，自动生成或更新 `SKILL.md`。只有盲测通过并优于对照，才保存新版本。

**Git 保存版本，OpenViking 提供检索。** 开启自动发布后，技能只写入自己的 OpenViking 私有库，不把技能公开给整个账号，也不把会话记录推到 GitHub。

## 从经验到技能

```text
新会话提交 → OpenViking 提取经验 → Skill Hub 生成候选
                                      ↓
                 盲测：不使用技能 / 使用旧版 / 使用候选
                                      ↓
             通过：写入 Git → 发布到私有库 → 其他 Agent 检索
             未通过：不发布，保留旧版
```

OpenViking 负责**提取经验**，Skill Hub 负责**把经验变成技能**。后台轮询只检查是否有新经验；没有新输入时不会调用模型。自动学习不回填启动水位之前的经验记录。扫描位置和待处理任务会落盘，临时故障不丢任务。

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
  --follow-openviking --ov-python "$OV_SERVER_PYTHON" --ov-account "$OV_ACCOUNT"
```

`SKILLHUB_START_UTC` 是早于该合成经验修改时间的 UTC 时间，格式如 `2026-12-02T07:00:00Z`。示例 URI 需替换成实际记录。此命令可能在本地 Git 保存通过评测的技能，但**没有**开启远端发布。

**3. 开启日常运行。** 在正式运行库中保存一次上线时间，去掉 `--only`，加 `--interval 300`，再交给系统服务管理器。需要把通过评测的技能发到私有库时，明确加上 `--publish-private`。通过 OpenViking 在另一个 Agent 中搜索并使用该技能，确认整条链路。

## 模型怎么选

- **跟随 OpenViking**：使用当前生效的账号 VLM 设置（无账号覆盖时沿用服务端默认）。模型变更生效后，Skill Hub 在下一批任务采用新设置。若继承云模型，符合条件的经验文本和评测输入会发给该服务商。
- **固定本地模型**：使用支持的本机 Inkling 路由。模型不可用时保留待处理工作，不自行切到云模型。无论哪种模式，提炼、出题、核题和回放是分开的调用，但不等于由多个模型独立互审。

## 已验证和未验证

已用合成记录验证自动命名、评测和版本保存，也验证了 OpenViking 私有发布、回滚，以及 Codex 和 Antigravity 在新会话中复用同一技能。**真实日常会话的持续产出和质量尚未完成验收。** Hermes 可手工同步技能，尚未验证完整的自动学习链路。

- [运行手册：凭据、故障排查、回滚和兼容模式](docs/operations.md)
- [OpenViking 技能接口](https://docs.openviking.ai/en/api/04-skills) · [Agent Skills 标准](https://agentskills.io/specification)
