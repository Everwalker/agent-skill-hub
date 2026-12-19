# Hermes 本机任务工具（可选）

v1.4.0 的后台回流无需此插件。仅当用户决定为本机 Hermes CLI 开启任务工具、确认信任插件和本机程序后，才从仓库根目录手动安装。

先备份默认档案的配置，记录各平台原有工具集。`hermes plugins enable` 可能自动修改多个 `platform_toolsets`。默认档案也可能服务消息端。承载本机 CLI 的共享网关需要加载插件，勿在该进程设置全局停用变量。仅服务非 CLI 的进程可设置 `SKILLHUB_HERMES_DISABLED=1`。
已有同名目录时先核对版本，避免覆盖。确保当前使用默认档案，且没有设置 HERMES_HOME 指向其他目录。

```sh
D="$HOME/.hermes/plugins/hermes-skillhub"
mkdir -p "$HOME/.hermes/plugins" &&
mkdir "$D" &&
cp tooling/hermes-skillhub/{plugin.yaml,__init__.py} "$D/" &&
"$HOME/.local/bin/hermes" plugins enable hermes-skillhub
```

启用后立即对照备份检查 `platform_toolsets`。仅在 `cli` 中允许 `skillhub`，撤销其他平台自动新增的授权，保留原有无关设置。让承载 CLI 的网关重新加载插件后，新开本机 CLI，确认可见 `skillhub_task_find`、`skillhub_task_outcome` 和 `skillhub_task_save`，并核对消息端均不可见。若发现越界，立即停用插件并恢复原配置。

默认程序位于 `~/Library/Application Support/AgentSkillHub/OpenViking/registry/skillctl`，
须支持 task-find、task-outcome 和 task-save。仅用户目录安装且通过 Hermes 启用时使用默认路径。
可为可信进程设置 SKILLHUB_HERMES_REGISTRY 指向其他可信仓库绝对路径。
停用用 `hermes plugins disable hermes-skillhub` 并重启，或启动前设置
SKILLHUB_HERMES_DISABLED=1。SKILLHUB_NATIVE_REVIEW 非空时也停用。

仅当 pre_llm_call 提供 platform=cli、空字符串 parent_session_id 和完整会话及轮次编号时注入固定提示并允许该轮调用工具。网关承载的 CLI 同样使用 cli。平台缺失、Telegram、cron、API 和子会话均拒绝。插件依赖 Hermes 的平台判定，无法独立验证客户端物理位置。
主代理按新任务分配匿名编号，例如 task_id=t1、category=export-check、
summary=核对缺失和重复项。结束沿用编号，未知值填 unknown。
skillhub_task_save 接收 daily.schema 的七个 note 字段，每轮只暂存一条。
skillhub_task_find 即时执行。skillhub_task_outcome 只在内存暂存，每轮最多 128 个任务，同一编号以最后一次反馈为准。
on_session_end 必须匹配 cli、会话和轮次，且 completed 为真、failed 和 interrupted 为假、退出原因为 text_response(...)，才依次提交反馈及暂存方法。两项提交独立，互不保证成功。
缺少调用上下文、失败、中断、进程退出或回调缺失均不会提交。暂存回执不能证明学习成功。
本版本依赖 approval.context 的内部轮次变量，升级 Hermes 后需复验。
Hermes 可能记录工具参数和返回值，勿提供原文、标题、姓名、路径、凭据或敏感标识。
