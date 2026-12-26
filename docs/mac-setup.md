# macOS 三端无人值守安装 · v1.4.1

已有部署请直接阅读[旧版升级](#旧版升级)。首次安装请从已克隆、含发布标签的源码根目录开始，在同一个 macOS 用户的 zsh 中按顺序执行。每段如有报错，先停下排查。运行库会自动提交技能、创建标签、发布到 OpenViking 私有库并同步到三端。先备份现有宿主配置和技能目录，只接入获准交给指定模型处理的数据。原生试用会使用各客户端的登录和模型配额。

## 1. 确认环境

- 安装 Git、Python 3.11+（安装器使用 `tomllib`）和用于下文常驻的 tmux。保证解释器路径长期有效。Codex、Hermes、Antigravity 应已初始化，并通过各自正常登录、信任和权限确认。启用 Codex 与 Antigravity 的 OpenViking 集成。原生试用按下列固定路径找 CLI，仅在 PATH 中可用还不够。
- 本机已有运行中的 OpenViking，目标账号已开启 Agent Evolution。网关使用该服务的 Python 环境。网关用户的 `~/.openviking/ovcli.conf` 必须有指向本机的 `url`，`~/.openviking/ov.conf` 必须有 `server.root_api_key`。保护这两个文件，仅所有者可读写。管理 API 要能读取文件配置和账号有效配置，集群 `vlm` 与账号覆盖合并后须有可用模型、认证和工具调用能力，且无待重启变更。
- 推荐准备同一目标账号下的两把最小权限 API 密钥。读者能列举与读取本人的经验、检索私有技能，发布者能在自己的私有技能库创建、更新、回读内容与完整性。单用户服务也可使用下文的角色代理。不要把管理员密钥交给学习器。
- Hermes 主网关须保持运行，支持多档案和 `gateway.parked`，默认档案名为 `default`。不要预先创建或复用业务档案 `skillhub-pilot`。首次启动学习器时会建立专用档案并暂停它。仅在试用时由主网关临时接入。
- 下文为**同一系统用户的过渡部署**。文件权限无法隔离同用户进程。需要生产隔离时先按[模型网关指南](model-gateway.md)分设用户，网关使用独立、学习器不可写的代码和解释器，策略由网关持有，专用组目录用 `2750`，两侧引用相同的短 socket 绝对路径。

```sh
git status --porcelain
git describe --tags --exact-match HEAD
python3 -B -c 'import tomllib'
command -v tmux
for c in codex hermes agy; do test -x "$HOME/.local/bin/$c" || echo "缺少 $c"; done
test -d "$HOME/.hermes" || echo "请初始化 Hermes"
```

前两条应分别无输出、显示 `v1.4.1`。若当前分支不同，在干净源码中执行 `git switch --detach v1.4.1`。以下路径应尚未使用，不要复用已有服务的目录。

## 2. 建立独立运行库

```sh
umask 077
R="$HOME/Library/Application Support/AgentSkillHub/OpenViking/registry"
D="$(dirname "$R")"
G="$HOME/.skillhub-gateway"
# 已按 README 建库时只复核，不覆盖已有目录
if [ ! -e "$R" ]; then
  python3 provision_runtime.py init "$R" --ref v1.4.1 --apply
fi
python3 -B "$R/skillctl" validate
git -C "$R" remote
git -C "$R" status --short --branch
```

远端列表应为空，状态应只显示 `## main`。始终从原源码目录执行安装器。让运行库保持干净，配置和日志放在库外，勿推送运行库。

## 3. 创建网关策略

替换下列解释器和账号。示例只授权 OpenAI Codex 路由，可能向远端发送获准的模型输入。若有效配置不同，先核对 `model_gateway.py` 的 `reviewed` 和实际适配器，再填写准确的 `provider` 和 `api_base`。账号限 1–128 个英文字母、数字、下划线或连字符。

```sh
OV_PYTHON="/absolute/path/to/openviking/bin/python"
ACCOUNT="account-name"
"$OV_PYTHON" -B -c 'import openviking, openviking_cli'
mkdir -m 700 "$G" &&
python3 -B - "$G" "$ACCOUNT" <<'PY'
import json, os, pathlib, sys
g = pathlib.Path(sys.argv[1])
sock = str(g / "model.sock")
assert g.resolve() == g and len(os.fsencode(sock)) <= 100
with (g / "policy.json").open("x") as f:
    json.dump(dict(version=1, socket=sock, account=sys.argv[2],
                   allow=[dict(provider="openai-codex", api_base="https://chatgpt.com/backend-api/codex")]), f)
PY
chmod 600 "$G/policy.json"
```

socket 路径须为真实绝对路径，祖先目录应禁止其他用户写入。网关自动创建私有 socket（`0600`）。不要手工创建或强删 socket。

## 4. 写入运行配置并接入宿主

首次安装把两个水位设为当前 UTC。以后重启复用原文件。`since` 控制 OpenViking 经验，`mac_since` 启用三端流程并限定本地采集起点，不能早于 `since`。轮询间隔单位为秒，最小 120，省略则只跑一轮。

```sh
python3 -B - "$D/runtime.json" "$G/model.sock" <<'PY'
from datetime import datetime, timezone
from pathlib import Path
import json, sys
now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
cfg = dict(version=1, workflow="automatic", since=now, mac_since=now,
           interval=300, reviewer="standalone", gate_mode="quality",
           model=dict(type="gateway", socket=sys.argv[2]),
           targets=[dict(type="openviking-private"), dict(type="codex"),
                    dict(type="antigravity"), dict(type="hermes", home=str(Path.home()/".hermes"))])
with open(sys.argv[1], "x") as f:
    json.dump(cfg, f, indent=2)
PY
python3 -B "$R/runtime_dispatch.py" "$D/runtime.json"
# 已按 README 安装适配器时跳过这两条命令
python3 tooling/install_macos_daily.py --handsfree
```

预览应含 `--mac-since`、`--model-gateway-socket`、`--publish-private`、两项 `--sync-native` 和 `--sync-hermes-home`。预览只展开命令，不验证在线权限。不要加 `trial` 或开启 `publish_drafts`。安装预检通过后执行一次：

```sh
python3 tooling/install_macos_daily.py --handsfree --apply
```

安装器为 Codex 和 Antigravity 添加全局 MCP 及 SessionStart/Stop 钩子。需要额外工作区时，在预检和安装命令中都追加 `--capture-root "/绝对路径/已有目录"`，可重复。已有 DailyAdapter、备份或同名 MCP 时先核对旧部署，勿直接覆盖。重开宿主会话并完成信任确认。Hermes 的后台回流由学习器处理。任务工具需用户另行[安装 Hermes 插件](../tooling/hermes-skillhub/README.md)，仅开放给本机 CLI。Antigravity 无界面调用见[会话权限](task-learning.md#antigravity-无界面调用)。预留 `~/.hermes/profiles/skillhub-pilot` 给隔离试用。

## 5. 启动和常驻

以下用独立 tmux 服务维持两个前台进程。先在原终端启动网关，再启动学习器。重启电脑后重新设置第 2、3 节的路径和账号变量，再执行本节。不要重复建库或改水位。

```sh
tmux -L skillhub new-session -d -s gateway "$OV_PYTHON" -B "$R/model_gateway.py" serve --policy "$G/policy.json"
tmux -L skillhub ls
test -S "$G/model.sock" || echo "等待网关就绪后再继续"
```

先将 URL 改为与 `ovcli.conf` 一致的服务源地址，不含 `/api/v1`。用户标识可按服务要求修改或留空。以下在学习器自己的 zsh 中隐式输入密钥，不把密钥写入命令历史、Git 或 JSON。

```sh
tmux -L skillhub new-session -s learner /bin/zsh
```

进入新窗口后，按部署方式二选一。使用独立密钥的部署执行以下命令。

```sh
umask 077
R="$HOME/Library/Application Support/AgentSkillHub/OpenViking/registry"
export SKILLHUB_OV_URL="http://127.0.0.1:1933"
export SKILLHUB_OV_ACCOUNT="account-name"
export SKILLHUB_OV_READER_USER="user-name"
export SKILLHUB_OV_PUBLISHER_USER="user-name"
read -rs 'SKILLHUB_OV_READER_KEY?Reader key: '; echo
read -rs 'SKILLHUB_OV_PUBLISHER_KEY?Publisher key: '; echo
export SKILLHUB_OV_READER_KEY SKILLHUB_OV_PUBLISHER_KEY
exec python3 -B "$R/runtime_dispatch.py" "$(dirname "$R")/runtime.json" --run
```

只有一把个人密钥时，可改用下面的启动方式。要求 `~/.openviking/ovcli.conf` 由当前用户持有、仅本人可读写，含 `url` 和 `api_key`。代理直接使用客户端配置的地址及密钥，适用于不需要显式账号请求头的个人服务。读者用户名应与经验归属一致。发布者默认使用密钥所属用户，如已有明确的发布者用户名，应保留原值。该模式限制应用请求，不提供操作系统级用户隔离。

```sh
umask 077
R="$HOME/Library/Application Support/AgentSkillHub/OpenViking/registry"
unset SKILLHUB_OV_READER_KEY SKILLHUB_OV_PUBLISHER_KEY
export SKILLHUB_OV_ROLE_BROKER=1
export SKILLHUB_OV_READER_USER="user-name"
exec python3 -B "$R/runtime_dispatch.py" "$(dirname "$R")/runtime.json" --run
```

按 Ctrl-B 再按 D 脱离。关闭终端后仍会轮询。tmux 不提供开机自启或崩溃重启。需要自动恢复时，可用两个用户级 LaunchAgent 分别托管上述网关和学习器命令，使用绝对路径、`RunAtLoad` 和带重启间隔的 `KeepAlive`，学习器由私有启动器从已授权的钥匙串读取两把密钥再导出环境变量。先验证非交互读取，勿把密钥写进 plist，也不要同时运行 tmux 副本。

## 6. 观察与排错

```sh
tmux -L skillhub ls
python3 -B "$R/skillctl" mac-status
git -C "$R" status --short --branch
```

- 无心跳时查进程、环境变量、Hermes 目录和重复实例。心跳在 `$R/.skillhub-state/mac-health.json`，超过 900 秒会报 `stale_heartbeat`。检查 `warnings`、阶段的 `error`、`consecutive`、`last_ok` 和 `queue.result.counts`。可用 `tmux -L skillhub attach -t learner` 看阶段变化。进程已退出时，在前台直接运行相同命令查看错误。
- `discovery` 或 `publication` 失败时分别核对读者与发布者权限、账号和私有库范围。`inference_unavailable` 时检查 socket 权限、网关解释器、策略与有效模型、OpenViking 是否待重启。不要改用管理员密钥或绕过网关。
- `learning` 失败先确认干净的 main 和 Git 身份。原生试用失败检查 CLI 路径、登录、配额、模型可用性和隔离目录。心跳正常仅表示进程有进展。用获准的虚构任务核对发现、评测、三端同版本试用和发布回执，详见[三端验收](mac-handsfree.md)。

## 7. 停止与回退

先暂停宿主新输入，等待当前写入结束。按顺序中断学习器、网关，每次确认对应会话退出后再继续。若使用 LaunchAgent，先卸载相应任务以免自动拉起。

```sh
tmux -L skillhub send-keys -t learner C-c
tmux -L skillhub ls
tmux -L skillhub send-keys -t gateway C-c
```

停写后私下备份整个运行库（含 Git 标签、隐藏状态和 SQLite 相关文件）、运行配置与宿主目录。对照 `$HOME/Library/Application Support/AgentSkillHub/daily-preinstall-config` 中的编号备份逐项恢复：

| 编号 | 原文件 |
|---|---|
| 0 | `~/.codex/config.toml` |
| 1 | `~/.codex/hooks.json` |
| 2 | `~/.gemini/config/mcp_config.json` |
| 3 | `~/.gemini/config/hooks.json` |

仅原先存在的文件有备份。有后续修改或无备份时，只移除本次新增的 `skillhub_local` 和指向 DailyAdapter 的钩子。重开宿主确认入口已解除后再移走适配器。停止服务不会撤销已发布版本，按回执核对私有库及三端副本，保留手工修改和队列。不要用清空状态或硬重置运行库来回退。

## 旧版升级

从 v1.2.0、v1.3.0 或 v1.4.0 升级到 v1.4.1 时，先等待正在进行的试用结束，按第 7 节停写并备份，再从源码目录执行 [README 中的运行库更新命令](../README.md#5-升级暂停与卸载)。保留原来的 `since`、`mac_since`、采集目录和身份。不要再次运行首次安装器。

同步更新 Mac 模型网关。第 5 节直接运行 `$R/model_gateway.py`，更新运行库后重启即可。若网关使用独立代码目录，先按[模型网关指南](model-gateway.md)更新该目录。从 v1.3.0 或 v1.4.0 升级且已完成以下两项迁移时，直接进入第 3 步。

### 1. 迁移 Antigravity

如果 `~/.gemini/config/hooks.json` 已把两个事件放在 `agent-skill-hub` 对象下，可跳过。旧安装器写入的是顶层数组。以下命令仅处理标准布局，从原命令识别适配器，保留其他具名钩子。遇到混合事件、重复项或手动修改时会停止，请对照备份逐项核对。先退出正在修改该配置的应用。

```sh
python3 -B - <<'PY'
import json, shlex
from pathlib import Path
from tooling.mac_install import migrate_antigravity_hooks, _private_write

home = Path.home().resolve()
path = home / ".gemini/config/hooks.json"
if path.resolve() != path or not path.is_file():
    raise SystemExit("请检查配置路径")
old = path.read_bytes()
config = json.loads(old)
keys = ("SessionStart", "Stop")
start = config.get("SessionStart")
if not isinstance(start, list) or len(start) != 1 or config.get("Stop") != start:
    raise SystemExit("请检查是否已迁移或包含其他事件处理器")
handler = start[0]
adapter = home / "Library/Application Support/AgentSkillHub/DailyAdapter/daily.py"
argv = shlex.split(handler["command"])
if handler.get("type") != "command" or argv[1:] != [str(adapter), "hook", "antigravity"]:
    raise SystemExit("未识别到原安装器的处理器")
new = migrate_antigravity_hooks(config, handler)
if (not all(isinstance(v, dict) for v in new.values())
        or any(new["agent-skill-hub"].get(key) != start for key in keys)
        or any(new.get(k) != v for k, v in config.items() if k not in keys)):
    raise SystemExit("配置含其他需要单独处理的条目")
backup = path.with_name("hooks.before-skillhub-1.4.1.json")
_private_write(backup, old)
_private_write(path, (json.dumps(new, ensure_ascii=False, indent=2) + "\n").encode(), expected=old)
print("已迁移，原文件备份在", backup)
PY
```

### 2. 暂停已有的 Hermes 试用档案

确认主网关支持按档案暂停，且 `skillhub-pilot` 仅用于试用、没有活动任务。若该目录不存在，交给新版学习器创建。若目录已存在，以下命令仅为带有正确试用标记的目录补建空的 `gateway.parked` 文件。不要停掉整个 Hermes 主网关。

```sh
python3 -B - <<'PY'
import json
from pathlib import Path

pilot = Path.home().resolve() / ".hermes/profiles/skillhub-pilot"
if pilot.resolve() != pilot:
    raise SystemExit("试用档案路径被重定向")
if pilot.exists():
    proof = pilot / ".skillhub-trial-home.json"
    if proof.is_symlink() or json.loads(proof.read_bytes()) != {"host":"hermes","version":1}:
        raise SystemExit("不是受管试用档案")
    marker = pilot / "gateway.parked"
    if marker.is_symlink() or (pilot / ".skillhub-parked-during-trial").exists():
        raise SystemExit("请检查暂停标记和正在进行的试用")
    if not marker.exists():
        marker.touch(mode=0o600, exist_ok=False)
    if not marker.is_file() or marker.stat().st_size:
        raise SystemExit("暂停标记异常")
    print("暂停标记已就绪")
PY
```

等待网关刷新，在 `~/.hermes/gateway_state.json` 的 `served_profiles` 中确认保留 `default`，空闲时不含 `skillhub-pilot`。若启动器要求审计插件，先按该版本要求验证试用档案中的插件程序，勿复制登录材料。

### 3. 恢复与核对

沿用原服务管理方式重启网关和学习器。若从两把密钥切换到第 5 节的单用户代理，先核对服务地址与身份是否一致。重新打开 Codex 和 Antigravity 会话，完成一次已授权的低风险任务。下一轮后检查以下结果。

- `python3 -B "$R/skillctl" validate` 显示 `registry validated`。
- `python3 -B "$R/skillctl" mac-status` 的心跳持续更新。`warnings` 不应出现 `antigravity_hooks`、`codex_hooks` 或 `hermes_pilot_not_isolated`。
- 在 `pipeline.result.hosts` 下核对新会话的启动、结束和实际暂存记录。近七个 UTC 日的计数从升级后开始。只有方法而没有可靠结果时，可能进入待补证或被判为不可复用。
- `advisories` 会列出旧草案、来源变化和评测覆盖提示。历史草案仍保留。对照和同一版本的三端回执均通过后，才会自动晋升。
