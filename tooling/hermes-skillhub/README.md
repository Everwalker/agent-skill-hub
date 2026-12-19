# Hermes 本机任务工具（可选）

v1.4.0 的后台回流无需此插件。仅当用户决定为本机 Hermes CLI 开启任务工具、确认信任插件和本机程序后，才从仓库根目录手动安装。

先备份默认档案的配置，记录各平台原有工具集。`hermes plugins enable` 可能自动修改多个 `platform_toolsets`。默认档案也可能服务消息端。启用前为共用该档案的网关及其他非 CLI 进程单独设置 `SKILLHUB_HERMES_DISABLED=1` 并重启这些进程，确保禁用生效。无法隔离时跳过安装。
已有同名目录时先核对版本，避免覆盖。确保当前使用默认档案，且没有设置 HERMES_HOME 指向其他目录。

```sh
D="$HOME/.hermes/plugins/hermes-skillhub"
mkdir -p "$HOME/.hermes/plugins" &&
mkdir "$D" &&
cp tooling/hermes-skillhub/{plugin.yaml,__init__.py} "$D/" &&
"$HOME/.local/bin/hermes" plugins enable hermes-skillhub
```

启用后立即对照备份检查 `platform_toolsets`。仅在 `cli` 中允许 `skillhub`，撤销其他平台自动新增的授权，保留原有无关设置。新开本机 CLI，确认可见 `skillhub_task_find`、`skillhub_task_outcome` 和 `skillhub_task_save`，并核对消息端均不可见。若发现越界，立即停用插件并恢复原配置。

默认程序位于 `~/Library/Application Support/AgentSkillHub/OpenViking/registry/skillctl`，
须支持 task-find、task-outcome 和 task-save。仅用户目录安装且通过 Hermes 启用时使用默认路径。
可为可信进程设置 SKILLHUB_HERMES_REGISTRY 指向其他可信仓库绝对路径。
停用用 `hermes plugins disable hermes-skillhub` 并重启，或启动前设置
SKILLHUB_HERMES_DISABLED=1。SKILLHUB_NATIVE_REVIEW 非空时也停用。

每轮只注入固定提示。主代理按新任务分配匿名编号，例如 task_id=t1、category=export-check、
summary=核对缺失和重复项。结束沿用编号，未知值填 unknown。
skillhub_task_save 接收 daily.schema 的七个 note 字段，每轮只暂存一条。
Hermes 的 on_session_end 确认同一主轮次正常完成后，才通过 stdin 向 task-save 提交。
缺少调用上下文、失败、中断、进程退出或回调缺失均不会提交。暂存回执不能证明学习成功。
本版本依赖 approval.context 的内部轮次变量，升级 Hermes 后需复验。
Hermes 可能记录工具参数和返回值，勿提供原文、标题、姓名、路径、凭据或敏感标识。
