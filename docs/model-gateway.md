# OpenViking 模型网关

经验整理器可连接同机 Unix socket，不接触 OpenViking 管理员配置或模型认证。网关按**固定账号**读取当前配置，在每轮解析后固定配置版本；同一已授权路由上修改模型，下轮自动跟随。跨服务、网关不可用、配置待重启或同轮配置变化时，停止该轮，不自动换模型，也不发送到本地 Qwen。

本指南以以下适配器为例：`openai-codex` / `https://chatgpt.com/backend-api/codex`。允许列表不是任意 HTTP 代理。配置里的账号、模型服务和认证由管理员控制，调用者不能指定账号、模型地址或管理 API 操作。只有显式批准可发送给该模型服务的输入才应交给整理器。

## 生产部署

升级到 v1.4.0 时，Mac 模型网关与学习器须同时更新并重启。独立网关目录需要同一版本的六个程序文件，包括 `model_gateway.py`、`learner_state.py`、`hub_v3.py`、`ov_vlm_bridge.py`、`ov_hub.py` 和 `native_review_protocol.py`。升级时保留原策略和账号配置。在该目录使用网关解释器运行 `python -B -c 'import model_gateway, learner_state, hub_v3, ov_vlm_bridge, ov_hub, native_review_protocol'` 检查依赖，再恢复服务。导入成功不能证明推理成功。

1. 为网关和学习器使用不同系统账号。网关账号是现有 OpenViking 配置和模型凭据的持有者。学习器账号只持有其自己的 OpenViking 读/发布凭据，不得读取或修改网关代码、配置或启动文件；网关解释器、依赖和 Python 导入路径也不得被学习器修改。不要把网关直接指向学习器可写的 Git 工作区。
2. 建立只包含网关和学习器的专用组，由网关拥有一个短、实际路径（不能通过软链接）的 socket 目录，目录模式 `2750`（组可读和穿越，不可写）。确保 macOS ACL 等不授予其他账号写权限。网关创建模式 `0660` 的 socket。
3. 将下列 JSON 写入由网关账号拥有的模式 `0600` 配置文件，并按实际情况替换账号和 socket 路径：

   ```json
   {
     "version": 1,
     "socket": "/absolute/skillhub/model.sock",
     "account": "account-name",
     "allow": [
       {"provider": "openai-codex", "api_base": "https://chatgpt.com/backend-api/codex"}
     ]
   }
   ```

4. 使用 OpenViking 的 Python 解释器，以网关账号启动 `python -B model_gateway.py serve --policy /绝对路径/policy.json`。学习器用 `--model-gateway-socket /absolute/skillhub/model.sock` 取代 `--follow-openviking --ov-python … --ov-account …`。
5. 验证学习器账号不能读取网关管理员配置，并使用虚构、无敏感内容的输入验证推理。网关正常退出会移除 socket；非正常退出后会在单实例锁内检查并清理已失效的自有 socket。活跃监听、未知文件或权限异常会阻止启动。

如果只把两个进程拆开、仍使用同一系统账号，学习器没有从网关协议收到管理员凭据，但仍能从文件系统读取，**这不算权限隔离**。旧的进程内账号继承方式属于兼容模式，不应视作合格生产部署。

macOS 的同用户过渡部署允许私有目录 `0700`，套接字为 `0600`。这不是跨用户权限隔离。
