# Agent Skill Hub

一份标准 Agent Skills 技能包，分发给 Codex、Antigravity、Hermes。不为每个 Agent 维护技能副本的源代码，也不修改其插件、会话钩子或运行配置。V1 无 Web UI，不自动读取原始会话。

- **Git 是权威版本**：`skills/` 放审核后的技能，`catalog/` 记录范围、证据编号、评测与技能包 SHA-256。只有显式 Git 标签中的字节可以分发；未提交的改动不会发出去。
- **学习与运行分开**：`experience/`、`candidates/` 默认不入 Git；已处理的本地经验允许复用，候选不能被原生技能扫描或 OpenViking 发现。示例和评测只使用合成数据。
- **OpenViking 用作运行索引**：用已有 `ov` CLI 读写，按发布范围选择共享根或私人根。部署只新增，拒绝覆盖任何不一致的线上同名项。不会安装新的插件或授予新权限。
- **原生文件备用**：Codex、Antigravity 和 Hermes 的全局目录来自单个目标映射；Codex/Antigravity 项目共享 `.agents/skills`。命令默认预览。已有用户技能或修改过的技能不会被覆盖；已由 Hub 安装且未改动的版本可替换或回滚。同个技能的同个使用方优先选一条分发路线，避免本地同名遮蔽 OpenViking。

## 运行

要求 Python 3.10+、Git；OpenViking 发布另需现有的 `ov` 登录。无 Python 第三方依赖。到 Hub 根目录执行：

```sh
./skillctl doctor --online
python3 -m unittest discover -s tests -v
TAG=skill-dev-hub-evidence-check-1.0.0
./skillctl publish dev-hub-evidence-check --tag "$TAG"
./skillctl sync dev-hub-evidence-check --tag "$TAG" --agent project --project /path/to/project
# 上述两条只预览；确实要发布／安装时才加 --apply
```

## 自动学习（不需要人工审核）

任意 Agent 完成可复用的已验证任务后，按
[经验 JSON 示例](examples/experience.json) 写一份脱敏笔记，然后运行：

    ./skillctl learn /path/to/sanitized-experience.json

命令会自动去重、生成标准技能、检查风险和触发边界、提交本地 Git 并打标签。已验证的一次经验可生成首版，不需要人工审批。后续不同经验可更新由此流程管理的技能；相同证据或相同做法不会反复发版。未验证、疑似含密钥或高风险动作的输入不会进入正式库。可用已有 Agent 的项目规则调用它，参考 [任务收尾规则](tooling/agent-completion.md)。使用全新克隆时，Git 写入需要正常配置提交者，且应在干净的 `main` 分支运行。

自动学习是纯本地、文本优先。它不修改 Agent 配置、不扫描所有旧会话，不向 GitHub 推送，也不会自动发布到 OpenViking。自动门禁检查结构、触发条件和文本内容，不是模型回放，也不能保证摘要为真或识别所有敏感信息。手动发布、更新别处维护的技能和基于真实任务跑评测仍是独立路径。

## 手动维护（可选）

1. 任一 Agent 从已验证任务提取经验摘要。按 `examples/experience.json` 格式保存到 Hub 外，验证字段写可核查结果；不同标题不等于独立证据，人工需要检查。
2. 通过 `./skillctl ingest FILE` 送入待审区。重复记录是幂等的，冲突 ID 拒绝。不要交给它原始对话、日志、客户资料或密钥。也可从 OpenViking Experiences 选择记录后由 Curator 脱敏成这一格式；上游无须绑定某个 Agent 的会话文件格式。
3. `./skillctl propose NAME 1.0.0 --evidence ID1 ID2 ID3` 生成 Markdown 草案。相同名称为更新，近似描述提示可能重复。V1 仅做文本相似度，不做语义检索。只有人工指定且已验证的流程才使用 `--reviewed-workflow`。
4. 写独立的正向、边界和负向断言，运行 `./skillctl evaluate candidates/NAME@1.0.0 evaluations/NAME.json`。V1 是静态内容门禁，不是模型回放，不能据此声称 Agent 使用技能后表现更好。
5. 发布者人工比对证据、检查敏感信息、看技能 diff，然后用报告内的 `package_sha256` 执行
   `./skillctl approve candidates/NAME@1.0.0 evaluations/NAME.json --reviewer REVIEWER --sha256 HASH`。
   审核后检查 Git diff、提交 `skills/NAME catalog/NAME.json evaluations/NAME.json`，打新标签 `skill-NAME-1.0.0`。不要改写历史标签。
6. `publish` 或 `sync` 先看 dry run 再加 `--apply`。共享候选从不连带复制。文件分发如果需要回滚，指定旧标签加 `--replace --apply`；OpenViking V1 不做在线覆盖或回滚，遇到同名冲突保留原状。

## 权限边界

采用自动学习时，请给它单独的本地 checkout，避免与维护者的日常编辑冲突。共享发布仍由持有发布凭据的一方处理。**同一系统账户下仅靠目录和 CLI 参数不构成权限隔离**。若普通 Agent 现有 OpenViking 凭据可以写技能，Hub 不会替你收回它。需要硬隔离时，将候选区与发布 checkout/凭据放到不同账户，并使用 OpenViking 只读入口。不要将发布凭据或现有可写 OpenViking 接入交给 Curator。默认不自动上传、覆盖、删除或安装技能。

## V1 范围

技能包用 [Agent Skills 标准](https://agentskills.io/specification)。仓库采用故意收紧的规范：标准 `name`、`description`、`metadata.version`，原生分发支持 Markdown `references/`，OpenViking 发布暂只允许经读回验证的单 `SKILL.md`，不执行附件或测试指令。不爬会话、不调用模型做回放、不注册后台服务。跨 Agent 的实际发现与效果要在各宿主的新会话中单独验证。

官方接入：[OpenViking](https://github.com/volcengine/OpenViking/blob/main/docs/en/agent-integrations/16-capability-reference.md) · [Codex](https://developers.openai.com/api/reference/cli) · [Antigravity](https://antigravity.google/docs/customization-discovery/)

演练技能：让各宿主在新会话明确读取 `dev-hub-evidence-check`，以「请找出该技能用于演练的验收标记」验证实际读到正文。不要把正确标记放进提示。对普通问答另测是否不应触发。路径可见、OpenViking 读回和真实宿主调用是三个不同的验收级别。
