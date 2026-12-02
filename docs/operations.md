# Skill Hub 运行手册

如果是第一次使用，请先按[项目首页](../README.md)完成合成验收。早期项目试点和手工发布不是日常自动学习的前置步骤。

## 部署配置

| 配置 | 用途 |
| --- | --- |
| `SKILLHUB_OV_URL` | OpenViking 地址。使用 HTTPS，或已验证属于本机的 HTTP 地址。 |
| `SKILLHUB_OV_READER_KEY` | 读取私有 Experience 的凭据。 |
| `SKILLHUB_OV_READER_USER` | 明确指定读取身份；服务返回带用户名的 URI 时需要。 |
| `SKILLHUB_OV_PUBLISHER_KEY` | 仅在启用发布时使用，授予目标私有库的必要权限。 |
| `SKILLHUB_OV_PUBLISHER_USER` | 发布身份；同一用户的 Agent 才能复用该私有库。 |
| `SKILLHUB_OV_ACCOUNT` | 服务要求显式账号头时填写。 |

凭据由服务管理器或本地密钥存储注入，不放进 Git 和 Agent 配置。使用服务端权限约束读写范围。

### 选模与常驻

- **跟随 OpenViking**：传入 `--follow-openviking --ov-python /绝对路径/到/OpenViking服务的Python --ov-account ACCOUNT`，不要同时传 `--endpoint`、`--model`。要求同机运行、使用兼容的 OpenViking 服务运行时。管理员凭据由同机辅助进程按需读取，不传给常驻进程；这并不构成操作系统级的账号隔离。服务配置尚未生效或运行中改了模型时，相关任务延后。
- **固定本地**：传入 `--endpoint http://127.0.0.1:10100/v1/chat/completions --model omlx/Inkling-2-Mini`。需要鉴权时使用 `SKILLHUB_REPLAY_API_KEY`。
- **长期运行**：把完整命令配置到用户级服务，在 macOS 可用 LaunchAgent。保留同一份仓库和 `--since` 水位，不要每次重启都改成当前时间。同一工作副本只运行一个发布进程。仓库不包含面向所有机器的自动注册服务。

## 评测与存储边界

- 只扫描上线后修改、归属当前账号的私有经验文件；旧文件若被新会话更新，可能成为新输入。后台把发现的任务和扫描位置一起保存，后续轮询分批继续；同时复查目录开头并循环对账，不依赖递归列表严格按时间排序。
- 候选先通过内容和格式检查，再用正向、边界和负向用例比较无技能、旧版和候选。用例由另一轮调用从经验生成，测试生成器不读取候选。更新保留核心正向、边界和全部负向用例，其余回归用例按最近使用的窗口滚动，旧用例仍留在 Git 历史。自动生成的新版本标记为 L1 试用，不代表已通过真实工具执行或宿主任务验收。安全和质量检查不等于完整隐私保证。
- 经验正文不进运行库 Git，也不写入日志。运行库会保存产出的技能和合成测试用例；不要把运行库自动推送到源码仓库。跟随模式使用云 VLM 时，模型调用不是离线的。
- 自动发布只面向 `learned-*` 私有技能。远端版本与本机记录不符时不覆盖。OpenViking 不提供原子的比对后替换；同一技能只保留一个发布进程。
- GitHub Actions 只有[模板](../tooling/validate-workflow.yml)，仓库未启用自动发布。

## 怎么排查

| 现象 | 先检查 |
| --- | --- |
| 后台正常，但没有新技能 | 确认 Agent Integration 提交了会话、OpenViking 已产生 Experience，而且修改时间晚于启动水位。没有经验时不会调用模型。 |
| 模型不可用或改了配置 | 核对 OpenViking 当前生效的 VLM，或本地路由是否可访问。跟随模式不另设备用模型。 |
| 有经验但没有发布 | 看后台结果是忽略、评测未通过，还是远端版本冲突；不要跳过盲测。也确认传入了 `--publish-private`。 |
| 发布了，但另一个 Agent 找不到 | 核对两个 Agent 的 OpenViking 身份和插件，开新会话后按任务语义搜索。同名本地技能可能影响实际选用。 |

后台将临时故障放回队列，按退避间隔重试；输入或模型格式异常只有限重试，敏感内容和质量拒绝不会自动放行。查看状态及恢复指定失败任务：

```sh
python3 auto_learn.py --queue-status
python3 auto_learn.py --retry-job JOB_ID
```

命令须从对应运行库执行。状态只列汇总和脱敏任务编号；修复故障后再恢复指定任务。

## 私有发布回滚

先暂停自动发布，否则后台可能重新发布 Git 中的最新版。拿到正确的技能名、远端当前版本标签和要恢复的版本标签后，先预览：

```sh
python3 skillctl ov-release SKILL --scope private \
  --tag skill-SKILL-OLD --expect-previous skill-SKILL-CURRENT
```

确认预览后加 `--apply`。命令会核对远端当前版本、完整发布包并读回结果，不覆盖未知变更。恢复常驻前，先决定本地应继续使用哪个版本。

## 兼容入口

- **单条或固定路线**：`python3 skillctl ov-cycle --help`、`python3 skillctl ov-worker --help`，[策略文件示例](../tooling/openviking-policy.example.json)。
- **按项目试点**：`python3 tooling/bootstrap_project.py PATH` 默认预览，`--apply` 才写入。使用已有独立用例时可搭配 `python3 skillctl drain --help`。
- **旧版无项目 hooks**：`python3 tooling/install_macos_daily.py` 默认预览。此模式只做内容门槛，不等同于 OpenViking 自动发现和独立回放。
- **原生技能目录与 Hermes**：`python3 skillctl sync --help` 可按 Git 标签同步。它不替代 OpenViking 的检索、学习和私有发布流程。

### 自动同步到 Hermes 原生目录

在私有发布的常驻命令中加上 `--sync-hermes-home "$HOME/.hermes"`，指定一个现有配置。
后台仅同步这份运行库中通过评测、且已经从 OpenViking 私有库读回确认的版本。不会反向上传
Hermes 的本地技能，不会移除已有副本，也不会覆盖同名的未托管技能或手工改过的副本。
远端发布或 Hermes 写入失败时，后台会在下轮重新核对。先在 Hermes 新会话验证技能可发现。
