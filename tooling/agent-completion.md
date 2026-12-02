# Agent 任务收尾规则

用 bootstrap_project.py 在隔离项目接入 Codex 和 Antigravity 的项目规则与 Stop hooks。
Agent 只写脱敏 note 到项目内 .skillhub-outbox。Stop hook 只转交 note，不扫描对话或启动模型。
已启用的本地 worker 独立回放：通过才入库。没有宿主 hook 时，也可以手动 enqueue。
所有原始会话、运行队列和工作路径留在本机。具体命令见 README。
