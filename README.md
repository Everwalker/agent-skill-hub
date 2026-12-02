# Agent Skill Hub

一个低风险的跨 Agent 自动学习试点。Git 保存唯一的标准技能源文件；
Codex 和 Antigravity 用项目级 Stop hook 提交脱敏经验，使用同一份 .agents/skills。
不写全局配置、不抓历史聊天、不自动上传到 GitHub 或 OpenViking。

## v0.3 快速上手

要求 Python 3.10+、Git、干净且有提交者身份的独立 main checkout。
真实回放需要本机 OpenAI 兼容 HTTP chat-completions 服务（例如 oMLX）。
默认拒绝非 loopback 地址、代理和重定向；可用临时环境变量
SKILLHUB_REPLAY_API_KEY 连接需要鉴权的本机服务。

    python3 skillctl validate
    python3 -m unittest discover -s tests -v
    python3 tooling/bootstrap_project.py /path/to/pilot-project
    python3 tooling/bootstrap_project.py /path/to/pilot-project --apply

接入脚本不覆盖已有 AGENTS.md 或 hooks。已有文件可手动合并。Codex/Antigravity
如提示项目或 hook 未受信任，按客户端的正常界面确认，脚本不会替你绕过。
自动收尾只适用于已经启用的项目；宿主需要根据规则先生成脱敏 note，Stop hook 不读取 transcript。
用实际任务验收 note 是否被生成；人工放入样例只能验证 hook 和后端。

另开终端，在 Skill Hub checkout 内运行常驻本地 worker：

    python3 skillctl drain --endpoint http://127.0.0.1:8000/v1/chat/completions \
      --model YOUR_LOCAL_MODEL --project /path/to/pilot-project --apply --interval 60

默认不加 --apply 为预览，不会改 Git；不加 --interval 为单次。正式发布后若指定
--project，只会分发这次新生成的已通过技能，不会覆盖用户自己编辑过的目标文件。
仅支持一个明确指定的项目，多个项目可分别显式 sync。队列状态：

    python3 skillctl queue-status
    python3 skillctl enqueue /path/to/sanitized-note.json

learn 是 enqueue 的兼容别名。v0.3 不再用生成时产生的断言直接晋升。
手动维护命令仍保留，用于独立审核的人工作业，不参与自动队列。

## 如何晋升、如何隔离

1. 只接受与 examples/pilot-experience.json 结构一致的文本记录。按 ID 和技术指纹去重。
   SQLite 队列、运行报告、历史经验和候选草案不会入 Git；已处理 note 从项目 outbox 移除。
   未验证或疑似含密钥、地址、专用路径、外部命令的内容不自动晋升。扫描不是完整的隐私保证。
2. 按技能名读取 Git HEAD 的 evaluations/heldout/NAME.json。测试题独立维护，
   不放入生成输入，答案不发送给评测模型。suite 缺失或模型离线会等待，无人工审批步骤。
3. 同一个模型用三组输入对比：无技能、旧版、候选。判定任务结果与是否误触发拆开：
   候选必须全部答对、负向用例不触发，并且任务成绩严格超过对比组。
   只提升“自称用了技能”不算改善。失败保留旧版。
4. 对通过的低风险文本包，在 Git 提交并打版本标签。升级以旧版已发布技能和新笔记为输入；
   不需要旧机器保留全部证据原文。Git 只记录来源 ID、指纹、评测摘要和脱敏后的技能正文。
   标签和目标路径冲突时不会以覆盖方式解决。生产用的固定 held-out 套件应保留在可信主分支，
   且不把该 checkout 提供给生成候选的模型；同 OS 账户并不是权限隔离。
5. GitHub Actions 模板在 tooling/validate-workflow.yml。拥有 workflow 权限的维护者可将其放入
   .github/workflows/validate.yml 启用。当前发布包不自动启动 GitHub Actions；本地可以运行相同检查。
   CI 仅做 Schema/包一致性和离线回归，不持有发布凭据。测试替身用于验证工作流，
   不用于声称某个模型已经学会技能。需要共享发布时另用已授权的分发流程。

## 分发与回滚

    python3 skillctl sync SKILL --agent project --project /path/to/project --tag skill-SKILL-1.0.0
    python3 skillctl sync SKILL --agent hermes --hermes-home /path/to/profile --tag skill-SKILL-1.0.0

默认预览，加 --apply 写入。目标由 Hub 管理且内容未改时，加 --replace 可切回旧标签。
Hermes 如果没指定路径，则使用 HERMES_HOME，最后才回退到默认 home。
Git 标签和包 SHA-256 用于发布来源校验。使用 OpenViking 的现有 publish 命令前先预览；
仅支持添加单 SKILL.md，不自动覆盖，也不会在 CI 中调用。

项目路径参考：[Codex hooks](https://learn.chatgpt.com/docs/hooks)、
[Antigravity hooks](https://antigravity.google/docs/hooks)、
[Agent Skills Standard](https://agentskills.io/specification)。

## v0.4 私人独立会话

独立会话用全局 SessionStart + Stop 和本地 MCP 工作。SessionStart 发放一次本地会话凭证，
只允许明确的无项目上下文；工具只收 Agent 主动提交的结构化、已脱敏流程，Stop 成功时入库。
没有读取日志、项目文件或历史聊天的接口，也没有模型调用。项目仍使用自己原有的规则。

无风险、已验证的简短操作说明可以直接生成文本技能，不需要另建评测题或人工批准；
这是与 Hermes 相近的低风险写入方式，只验证格式、范围和敏感内容，不冒充独立行为回放。
高风险、涉及权限和有敏感数据的条目不发布。这些私人技能保存在本机无远程地址的 Git
库中，版本同步到两个宿主的用户技能目录。同名未托管或手动改过的技能不会覆盖。

此模式仅在已配置的本机宿主中生效。启动上下文由运行时判定，明确不属于已知独立会话的
工作目录不会自动归入私人库。使用客户端正常的 Hook/MCP 信任机制，安装不会跳过权限。

## v0.5 OpenViking worker and runtime

Git remains authoritative. The v0.4 private daily adapter is unchanged; the v0.5 worker
is a separate deployment, not an upgrade that grants write permissions to existing agents.

    Native agent capture → OpenViking Agent Evolution → Experience
       → bounded curator intake → SQLite candidate → independent held-out replay
       → versioned Git release → OpenViking Skill → native agent search/read

1. Enable Experience extraction in the **existing** OpenViking agent integrations
   where authorized. Skill Hub does not install hooks over the existing capture,
   pull raw session histories, enable capture, or transfer a whole memory store.
   Confirm that extraction creates Experience files before pointing the worker at them.
2. Use a dedicated clean Git checkout on main, with a Git committer identity and a committed
   held-out suite for each routed skill. Configure a local OpenAI-compatible model
   endpoint for the curator and another model/configuration for blind replay.
   No model or network service is bundled. Skill Hub sends only the exact routed
   Experience to the curator; select and configure the model endpoint according to
   your data policy. A loopback relay can still forward data outside the machine.
3. Set SKILLHUB_OV_URL to the OpenViking origin (HTTPS, or HTTP on a verified local interface), SKILLHUB_OV_READER_KEY and
   optionally SKILLHUB_OV_READER_USER for the Experience reader. Set
   SKILLHUB_OV_PUBLISHER_KEY and optionally SKILLHUB_OV_PUBLISHER_USER only
   in the publisher worker. SKILLHUB_OV_ACCOUNT sets the account header when required.
   Keep credentials out of Git and agent configurations. Use dedicated server-side
   principals with least privilege; client separation is not a replacement for ACLs.
4. Copy tooling/openviking-policy.example.json to a private configuration file.
   Routes identify exact Experience documents under the current user's experience
   root, not session logs. Share only procedures appropriate for the entire account.
   Dry run validates curation without writing. A supervised recurring command:

       python3 skillctl ov-worker /path/to/private-policy.json \
         --curator-endpoint http://127.0.0.1:8001/v1/chat/completions --curator-model CURATOR \
         --endpoint http://127.0.0.1:8002/v1/chat/completions --model EVALUATOR \
         --apply --interval 120

   Use a service manager and restart on abnormal exit. To stop, terminate the worker.
   To retry a failed publish without generating a new candidate, rerun the worker or
   use ov-release against the immutable tag. Worker output reports curation, replay,
   and publication separately. A private-only route may use one bounded semantic
   query instead of an exact URI to discover new Experience automatically. Set the
   reader user explicitly for matching canonical URIs. Account-wide routes require
   an exact, deliberately selected Experience document; they never mine the whole vault.
5. In receiving agents, use their OpenViking integration to discover and read the
   exact shared Skill. The native plugin is the primary runtime path; native Git sync
   remains a fallback for a host without the plugin. Shared/private scopes must be
   consistent; do not add duplicate native/remote names. Hermes needs its own connected
   OpenViking runtime or the existing Hermes sync command; Git installation is not proof
   that a native agent loaded or used the skill.

The worker processes only the enabled skill's queue; it cannot publish project scopes.
Distribution is per-route opt-in and only uses an independently evaluated Git release.
Failed replay leaves the previous Git and OpenViking versions unchanged. First remote
publication refuses name collisions. Updates require the exact prior verified Git version;
the worker carries this version in a local receipt. Unmanaged files, unexpected scope,
shadowing or drift block mutation. Use **one administrative writer** per target
skill: OpenViking's update API replaces the full package and is not compare-and-swap.
Only text-only SKILL.md packages are currently eligible for remote release.

For rollback, first pause the route (otherwise the worker can deploy the latest Git
version again), then use:

    python3 skillctl ov-release SKILL --scope shared --tag skill-SKILL-OLD \
      --expect-previous skill-SKILL-CURRENT --apply

Omit --apply to preview. Skills and scores are tracked in Git/local queue state.
This worker does not enable GitHub workflow permissions, publish release tags to
GitHub automatically, or collect production reuse telemetry. Validate real model
behavior and actual host discovery before enabling account-wide distribution.

References: [OpenViking Skills API](https://docs.openviking.ai/en/api/04-skills),
[OpenViking sessions and memory](https://docs.openviking.ai/en/concepts/08-session).

## v0.6 private automatic learning

Run auto_learn.py in a dedicated private registry using an explicit UTC
watermark. It lists Experience metadata and reads only eligible Markdown files
modified from that watermark onward. Start with a new watermark for deployment;
there is no historical backfill. Older evidence updated by a new session may
become eligible. The worker uses the local oMLX Inkling route only. Existing
OpenViking Experience extraction continues to use its original server settings.

It selects an existing managed private skill or a new learned-* name, builds
and audits fictional tests in separate prompts without the new candidate,
then compares baseline, prior version and candidate. These are independent
prompts, not independent models or a substitute for ground truth. An
unsupported, unsafe, ambiguous or tied result is not published. Previous
evaluated cases remain in the suite on updates; private packages can publish
only after the gate passes. Only retained skills and synthetic cases go into
the local registry. Source text is not committed or written to logs. No
account-wide share or Git remote push is performed.

    python3 auto_learn.py --since YYYY-MM-DDTHH:MM:SSZ       --endpoint http://127.0.0.1:10100/v1/chat/completions       --model omlx/Inkling-2-Mini --interval 300 --publish-private

Set the OpenViking reader identity explicitly if the server returns canonical
URIs. Use --only for an exact synthetic acceptance source, and omit
--publish-private to avoid remote writes. File discovery is paginated and
fails closed beyond 2,000 metadata entries. A first automatic promotion does
not establish long-term accuracy on normal sessions.

### Follow the active OpenViking VLM

On the same machine as OpenViking, opt in with
`--follow-openviking --ov-python /absolute/path/to/server/python --ov-account ACCOUNT`
instead of `--endpoint` and `--model`. The local bridge checks the server's
running configuration revision and account override, then calls the native
OpenViking VLM using the existing credentials. The existing local server
administrator credential is accessed only within the local bridge process;
do not grant it to the worker or copy it to another host. This is not separate
OS isolation and assumes the same trusted owner account.

The selected VLM is resolved at the next batch. A pending server restart or
a mid-batch configuration change defers the affected work. Skill Hub does not
select or silently fall back to a second model. If the inherited provider is
remote (such as Codex OAuth), eligible Experience text and evaluation inputs go
to that configured provider. Publishing remains private and unchanged.
