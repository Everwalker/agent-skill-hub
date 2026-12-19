# Hermes 本机任务工具（可选）

默认 Mac 档案用户确认信任插件和本机程序后，从仓库根目录执行以下首次安装命令。
已有同名目录时先核对版本，避免覆盖。确保当前使用默认档案，且没有设置 HERMES_HOME 指向其他目录。

```sh
D="$HOME/.hermes/plugins/hermes-skillhub"
mkdir -p "$HOME/.hermes/plugins" &&
mkdir "$D" &&
cp tooling/hermes-skillhub/{plugin.yaml,__init__.py} "$D/" &&
"$HOME/.local/bin/hermes" plugins enable hermes-skillhub
```

重启使用插件的 Hermes 进程。若配置了工具集白名单，在 hermes tools 中允许 skillhub。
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
