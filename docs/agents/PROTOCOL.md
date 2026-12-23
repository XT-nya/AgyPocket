# AgyPocket 本机 Agent 接口 v1

## 接入流程

在电脑客户端的「Agent」页新建连接，命名并勾选需要的操作。默认只读。生成提示词后，可以检查、复制并交给对应 Agent。提示词中包含本机路径，建议只在可信本地环境使用。目标 Agent 需要根据自己的公开接口实现适配器，核实哪些操作确实可用。生成提示词不会自动安装程序。切勿向远程服务提供连接文件、登录凭据、配置备份或日志。

内置 Antigravity 和 Codex 各自使用原生接口，不占用自定义连接。每个自定义连接分配独立的 `agents/<随机 ID>.sqlite3`，同一时间只运行一个负责该连接的适配器。连接与 AgyPocket 共同运行在当前系统用户下，文件权限是信任边界。具备同一账户权限的代码可以直接访问本地文件。只运行你已检查且信任的适配器。SDK 不提供网络服务，也不把消息当成命令执行。

## 本地调用

SDK 在 `backend/app/agents/port.py`，仅依赖 Python 标准库。使用接入提示词里的实际路径，先展开环境变量。以参数数组调用，勿通过 shell 拼接用户输入。

```text
[python, "-I", "-S", "-X", "utf8", sdk_path, absolute_link_path]
```

每次调用向标准输入写一份 UTF-8 JSON 后关闭输入，标准输出返回一份 JSON。输入上限为 256 KiB。CLI 正常退出返回 `{"ok":true,"v":1,...}`，失败则返回非零退出码及 `{"ok":false,"error":"..."}`。也可以导入本地模块，调用 `Port(path).request(data)`，返回对象不带 CLI 的外层字段。调用失败时捕获 PortError、OSError 或 sqlite3.Error。不要直接操作数据库。

### 示例消息

下面每一行都是独立请求。示例中的 command-id 需要换成 poll 实际给出的 id。

```jsonl
{"v":1,"op":"hello","capabilities":["send","steer","interrupt"]}
{"v":1,"op":"session","thread":"thread-a","title":"文档审阅","project":"Demo","status":"idle"}
{"v":1,"op":"message","thread":"thread-a","id":"reply-1","role":"assistant","text":"准备好了。"}
{"v":1,"op":"poll","thread":"thread-a"}
{"v":1,"op":"session","thread":"thread-a","title":"文档审阅","project":"Demo","status":"running","turn":"turn-1"}
{"v":1,"op":"ack","id":"command-id","accepted":true}
```

| 操作 | 必要行为 |
| --- | --- |
| hello | 声明真实可用的能力。以返回的 capabilities 为准，空数组表示只读。活跃时每 1 至 3 秒 poll，空闲可降至每 10 秒一次。超过 45 秒没有成功请求视为离线，需重新 hello 并重新上报会话。 |
| session | 只上报用户允许的会话，使用稳定的 thread，提供 title、可选的 project 和 idle、running 或 error。running 要求真实的非空 turn。回合、标题或状态变化时立即更新。每个连接最多 500 个会话。 |
| message | 提交公开消息的 id、role 和 text。role 可为 assistant、user 或 notice。相同会话、相同 id 和相同 role 会替换全文，可用于增量显示。手机发出的指令有独立回执，勿重复镜像。 |
| poll | 可按 thread 过滤，返回 command 或 null。每次最多领取一条。检查 id、thread、turn 和 action 与真实宿主当前状态一致后再调用宿主。领走后不自动重投。 |
| ack | 用收到的 id 返回布尔 accepted。仅在宿主确认接受时设为 true，操作失败或回合改变时设为 false 并发 notice。ack 仅表示宿主接受请求，后续回复由 message 发送。 |

```json
{"command":{"id":"<uuid>","thread":"thread-a","turn":"turn-1","action":"steer","text":"请补充一个测试。"}}
```

- send 仅用于 idle，turn 为空。steer 仅对当前运行回合追加，禁止降级为排队、新开任务或接管其他会话。interrupt 仅中断指定运行回合，text 为空。没有原生支持的能力不要上报。
- thread、turn、id 最长 128 个字符，标题和项目最长各 120 个字符，消息正文最长 32000 个字符。禁止同步密钥、私有推理、原始工具日志或执行任意脚本。手机文本与普通用户输入同级，审批由对应宿主控制。
- 普通指令 90 秒内有效，尚未领取时可撤回。每个会话同一回合同一动作只能有一个待接收或待确认的请求。超时未确认的命令保留为结果未知，请在宿主核实，不自动重试。适配器仍须按 ID 去重。每会话最多保留 150 条公开消息，手机展示最近 24 小时的最多 100 条消息和回执。网关启动和运行中按小时清理，离线期间的过期数据会留到下次清理。会话标题与项目保留到删除连接。
- 手机通过已有身份认证访问 `GET /api/agents`、`GET /api/agents/{id}?thread=...`、`POST /api/agents/{id}/commands` 和 `DELETE /api/agents/{id}/commands/{mid}?thread=...`。写操作另需通过 CSRF 检查。手机不能安装插件、添加连接或授权能力。停用或更改授权会取消未领取的指令，已交给宿主的操作需到宿主核实。

## 离线回声演示

单独创建一个测试连接，按需要启用三项操作。将下面的占位路径替换为提示词中的绝对路径。示例从安装目录或仓库根目录运行。

```powershell
& "<Python 解释器>" -I -S -X utf8 .\plugin\pocket-agent-example\example.py --link "<连接文件绝对路径>" --seconds 600
```

手机进入「Agent」，选择演示连接。发送一条消息启动 45 秒演示，可在其间追加或点两次中断。只读连接只能查看。示例不请求模型、不联网、不执行任何输入。退出时可按 Ctrl+C。停用后手机会隐藏该连接。如需彻底清除该连接，先核实提示词中的文件路径，停止对应适配器和网关，然后仅删除该连接自己的数据库。不要删除内置的 `codex.sqlite3` 或其他连接。

Codex 专用的钩子安装和卸载见 [桌面追加插件](../../plugin/codex-pocket-bridge/README.md)。
