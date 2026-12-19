# Hermes 本机任务工具（可选）

仅在可信的本机默认档案（`~/.hermes`）中按 Hermes 插件机制显式启用
`hermes-skillhub`，保留本目录的清单与入口。仅为选定的启动进程设置
`SKILLHUB_HERMES_REGISTRY` 为可信仓库绝对路径，确保其 `skillctl` 已支持
`task-find` 和 `task-outcome`，并允许 `skillhub` 工具集。取消变量并重启即可停用。
不要向试用、审查或其他档案传递该变量。

每轮仅注入固定提示，由主代理判断是否开始新任务。子代理或缺少会话、轮次、
父会话状态时无法调用。示例参数为 `task_id=t1`、`category=export-check`、
`summary=核对缺失和重复项`。结束沿用编号，未知值填 `unknown`。
摘要只经 stdin 交给本机 CLI。Hermes 自身可能记录工具参数和返回值，
字符限制无法识别所有个人信息，勿提供原文、标题、姓名或敏感标识。
