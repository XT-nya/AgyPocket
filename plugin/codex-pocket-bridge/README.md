# AgyPocket · Codex 桌面追加

本目录可随 AgyPocket 源码一同发布。它提供 Codex 插件清单、三项钩子的声明和一个只用 Python 标准库的处理脚本。手机继续通过已配对的 AgyPocket 网关访问，脚本不监听端口，也不需要模型密钥。

## 电脑端安装

1. 先让 AgyPocket 能读取本机 Codex 会话。打开桌面客户端的「Agent → Codex」，选择「审核并接入」。
2. 核对三个事件、脚本、完整 SHA-256、将要运行的命令及目标配置文件。确认后，客户端备份已有的 `hooks.json` 和 `config.toml`，只合并这三项，并向本机 Codex 核对各自的信任状态。点「检查状态」可以重新核验。
3. 重新加载安装前已经打开的会话。仍未加载时，等任务完成后完全退出并重新打开 Codex。手机进入原项目、原会话。在运行中的回合看到「桌面插件在线」后使用「追加」。只想在下一轮使用时才点「排队」。

桌面安装器通过用户级 `$CODEX_HOME/hooks.json` 注册，默认目录是用户主目录下的 `.codex`。它将已审核版本复制到 AgyPocket 数据目录下的 `agents/hooks/<SHA-256>/relay.py`，命令固定使用本机安装时的解释器及数据库绝对路径。备份位于 `$CODEX_HOME/agypocket-backups/`。这些文件和本机配置都不能提交到仓库。

## 交付时机和权限

| 事件 | 行为 |
| --- | --- |
| UserPromptSubmit | 异步登记顶层会话和回合。登记晚到时不会重开已关闭的回合。 |
| PostToolUse | 工具返回时原子领取本轮补充。通过 additionalContext 传递带用户优先级说明的引用文本。 |
| Stop | 结束前尚有补充时，向同一回合返回一次继续请求。无消息时正常结束。 |

每次接收都要同时匹配会话和回合。脚本忽略子代理，不替电脑审批，不执行消息里的命令，不调用外部程序，不保存工具参数或输出。Codex 会向处理程序传入事件数据。用户补充交给 Codex 后，可随会话记录保存，并按 Codex 当前的模型设置交给相应服务处理。

手机提示「等本轮读取」时仍可撤回。每回合同时最多 6 条待收，合计不超过 6400 个 UTF-8 字节，10 分钟内有效。交付后不自动重试，回执只表示脚本已向 Codex 输出消息。长时间的单次工具调用、等待审批和模型生成期间不会强制插入。同步钩子每次会启动短命 Python 进程，耗时受系统和命令解释器影响。手机记录显示最近 24 小时的最多 12 条，网关启动时和运行中每小时清理过期记录。Codex 自身的会话记录另行管理。

## 手机图片

支持图片的网关会将本轮追加的图片存到 AgyPocket 数据目录下的 `agents/phone-images`。钩子仍只传递用户文字和这批文件的引用，Codex 需要有读取图片的工具和权限。脚本不会代为打开文件，也不会自动批准权限。桌面回合收到本地路径后，读取结果可能进入 Codex 会话及用户所选的模型服务。请只发送愿意交给相应模型的图片。

尚未领取时可以撤回，网关会同时删除对应的暂存图。网关在启动时和运行期间每小时清理超过 24 小时的临时文件。单次最多 4 张 PNG、JPEG 或 WebP，总计 8 MiB，电脑暂存目录总额 128 MiB。删除临时文件不改变 Codex 已保存的历史或模型服务自身的数据保留方式。由手机直接发起的任务使用 Codex 原生图片输入。

## 从仓库安装便携插件

如果已经在电脑客户端审核并接入，跳过本节。两种方式启用同一份逻辑，同时启用会在每次调用时多启动一份脚本。

1. 仓库提供 [本地插件目录](../../.agents/plugins/marketplace.json)。可在仓库根目录执行 `codex plugin marketplace add .` 注册该目录，或让支持项目目录的客户端发现它。打开本地 `agypocket-local` 来源后选择 `agypocket-codex`。目录只声明可安装，未预先授权。
2. 初始化接收库。Windows 桌面安装用户可在 PowerShell 运行下列命令。源码运行时把解释器、工作目录和数据目录替换为该实例的路径，确保网关与插件继承相同的 `AGYPOCKET_DATA_DIR`。

```powershell
$env:AGYPOCKET_DATA_DIR = Join-Path $env:LOCALAPPDATA 'AgyPocket\profile'
Set-Location -LiteralPath (Join-Path $env:LOCALAPPDATA 'Programs\AgyPocket\backend')
& .\.venv\Scripts\python.exe -X utf8 -m app.codex.relay enable
```

3. 在 Codex 的钩子管理中核对来源、命令和脚本，只信任自己已检查的三个处理程序。首次安装默认未信任。在实际运行的回合用手机的「桌面插件在线」检查连接。AgyPocket 电脑版的「检查状态」只校验其自己安装的用户级定义。
4. 停用时在同一环境运行 `python -m app.codex.relay disable`，并在 Codex 内停用或卸载此插件。两条接收库命令只操作 AgyPocket 数据目录。

## 运行环境与回退

- `.codex-plugin/plugin.json` 和 `hooks/hooks.json` 是供支持该插件格式的宿主使用的相对路径清单。系统需可调用 Python 3.10 或更高版本，Windows 使用 python.exe，其他系统使用 python3。先由 AgyPocket 初始化接收库，再选一种注册方式。已经使用桌面安装器时不要重复安装清单。
- 清单使用 PLUGIN_ROOT，数据目录优先读取 AGYPOCKET_DATA_DIR。Windows 默认使用 `%LOCALAPPDATA%\AgyPocket\profile`，其他系统使用 `~/.config/agypocket`。Windows 优先使用 `AGYPOCKET_PYTHON` 指定的可信 Python 绝对路径，其次使用默认桌面安装目录下的虚拟环境，最后从 PATH 调用 python.exe。自定义环境变量需要在启动 Codex 前设置。桌面安装器直接传入绝对路径，无需额外设置环境变量。
- 桌面注册的版本在「Agent → Codex」里选择「移除」，它只移除匹配本版本的三个定义，停用本地接收并取消未取走的消息。其他插件或钩子保留。已有配置备份、旧版脚本和 Codex 信任记录不会一起删除。若需彻底清除，可在退出相关应用后核实并清理本版本残留，保留其他用户配置。清单方式请从对应的插件管理界面卸载。
- 更新脚本、更换解释器或移动目录会改变定义。升级前先在旧客户端移除旧定义，更新后再次检查新命令和指纹。安装器遇到配置冲突会停止，请保留备份，不要整份覆盖已有配置。

本地验收脚本 `backend/tests/smoke_codex_relay.py` 使用临时配置、回环模拟模型和两个本机 app-server，检查同一回合的接收、撤回、去重和卸载。`backend/tests/smoke_codex_plugin.py` 另行验证目录安装、未信任初始状态、版本核对及同回合投递。测试只在一次性目录启用处理程序。新版本脚本需重新审查和更新测试指纹。

更多资料见 [Codex Hooks](https://learn.chatgpt.com/docs/hooks) 和 [AgyPocket 自定义 Agent 接口](../../docs/agents/PROTOCOL.md)。
