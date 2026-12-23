# AgyPocket · 电脑上开工，手机上接着做

在 Windows 工作台集中查看 **Codex、Antigravity 和自定义 Agent** 的任务。离开电脑后，用手机继续对话、补充文件、回答方案题，或下载电脑刚生成的成果。

[下载 v3.0.0-beta.1 预发布版](https://github.com/XT-nya/AgyPocket/releases/tag/v3.0.0-beta.1) · [稳定版 v2.3.0](https://github.com/XT-nya/AgyPocket/releases/tag/v2.3.0) · [界面预览](docs/screenshots/README.md) · [Codex 连接指南](CODEX_CHANGES_REPORT.md)

![Windows 工作台按项目和状态显示任务，右侧显示最近回复和操作入口](docs/screenshots/desktop-board.png)

## 快速开始

1. 在 Windows x64 上下载并完整解压 `AgyPocket-v3.0.0-beta.1-Windows-x64.zip`，打开 `AgyPocket.exe`。便携包已包含 .NET、Python 及编译好的网页。电脑内嵌的手机预览需要 WebView2。
2. 在「设置」里创建口令。只在电脑上用可留空访问地址，手机在同一可信网络可点「填入局域网地址」。外网请使用自己的 HTTPS 地址或配置隧道。点「保存并启动」。
3. 在电脑上登录所需的 AI 应用。在「连接中心」显示配对码，手机用 Android 客户端扫码，或用浏览器打开配置的地址登录。已有 [v2.3.0 Android 客户端](https://github.com/XT-nya/AgyPocket/releases/download/v2.3.0/AgyPocket.apk) 可继续加载新版网关。
4. 在「工作台」查看待处理任务、搜索或固定会话。手机打开同一会话后，可以跟进任务、发消息、上传附件和下载文件。关闭窗口后服务驻留托盘，右键选择「退出 AgyPocket」可完全退出。

### 手机给 Codex 发消息一直等待？

已进入待发队列的消息先点「撤回到草稿」，确认撤回成功再换连接。切换或重启前，先把重要草稿另存一份。

- 在电脑上等任务结束并正常退出 Codex。打开 AgyPocket「设置 → Codex 连接」，点 **启动共享 Codex**。待桌面打开后，点「检查直连」，选中「桌面直连」并保存。
- 以后从这个按钮或 `codex-host\AgyPocket.CodexHost.exe` 打开 Codex。原快捷方式、系统启动项和应用安装目录保持不变。
- 「直连时允许手机沿用电脑权限」默认关闭。开启后，所有已配对设备都可能沿用电脑上的完全访问和免审批权限。请选择可信设备，按需开启。
- 桌面直连属于试验功能，依赖 Windows 商店版 Codex 的本机接口。若不兼容，切回「独立连接」并保存，下次从原入口启动 Codex。

[查看不同连接方式和常见问题](CODEX_CHANGES_REPORT.md)

### 迁移和回退

- 从旧源码版迁移时，先完全退出旧网关，私下备份原 `config`。新桌面端默认把个人数据保存在 `%LOCALAPPDATA%\AgyPocket\profile`。确认新目录为空后，再按需迁入 `settings.json`、`auth.json`、`device_sessions.json`、`sessions.json`、`internal_hook_secret.json` 和 `models_cache.json`。切勿上传这些文件。
- 升级便携包时把新版解压到单独目录，不要覆盖个人配置。变更安装路径后，请检查已启用插件的解释器和脚本路径。两个网关不要同时运行。若需回退，完全退出新版后再用原入口启动。
- 使用 Antigravity 时请安装 Node.js，按下方说明注册桥接插件。仅使用 Codex 时可跳过反重力插件。Codex 工作台显示本机桌面会话，ChatGPT 云对话可用「电脑遥控」查看。
- 手机和 Windows 分别保存主题偏好，支持黑曜深色、薄荷绿、霜白浅色或跟随系统。Windows 工作台可用 Ctrl+F 搜索、Ctrl+D 固定、F5 刷新。

## ✨ 核心特性

- **Antigravity 双向联动工作台**
  - 通过官方插件机制（`agy-pocket-bridge` v1.2 Sidecar + Hooks）无缝接管桌面版 Antigravity（适配 **v2.39+**），支持新建对话、已有对话续聊、实时工具审批（`remote_smart` / `remote_all` / `desktop_only`）以及多级容错模型列表拉取（CLI → Sidecar → 缓存 → 本地配置）。
  - **Antigravity v2.39+ 原生 `--as-user` 与原地切模型**：已有对话续聊自动走官方 Sidecar `agentapi send-message --as-user [--model=...]`，电脑桌面原生显示真实用户气泡、支持**同会话原地切换模型与思考强度**（同时也保留同项目 Fork 新开续聊），锁屏或窗口最小化期间无需抢占焦点和剪贴板；旧版桌面自动兼容回退。
  - **桌面级工作时间轴、全屏图片灯箱与表情包渲染**：`local_sync` v6 按阶段折叠呈现每轮工作耗时、思考过程、可读化工具指令明细与过程截图；支持点击图片打开全屏可缩放灯箱与原图下载，并原生兼容 `agy-meme` v2 贴纸包与内联过程图。
  - **共享项目会话分组折叠与精准状态同步**：左侧抽屉按 Antigravity 项目分组折叠/展开并支持关键词实时搜索；WebSocket 新增 20 秒双向心跳、会话快照对账与息屏唤醒自动校对，减少已完成任务仍显示运行中的情况。

- **Codex 工作台**
  - 打开本机桌面会话，按项目查看或搜索。新建时未选择项目会在用户目录的 `Documents/Codex` 中建立独立工作区。ChatGPT 云端对话可通过电脑遥控查看。
  - 打开过的会话会缓存在当前设备。点「会话」中的「已缓存」可筛选，点「缓存最近」可分批保存最近消息，每批最多 10 个会话。重新打开页面时先核验登录和会话范围，待电脑同步时可以只读回看。
  - 在「控制中心与设置 → Codex 会话缓存」或「连接与会话」中查看占用、设置数量和天数，点「保存缓存设置」生效。默认 40 个、7 天。时间从最近同步起算。选「永久保留」后仍按数量清理，如果希望两项都不设限，再选「不限数量」。浏览器可用空间、退出登录、手动清除和会话权限变化仍会影响本机副本。缩略图单独限制为 180 张、合计 32 MiB。
  - 点输入框旁的回形针选择普通文件，支持单独发、配文字或图片发、给正在运行的回合追加。每批最多 6 个文件，合计 64 MiB。选中后只有点发送才会上传。电脑暂存约 24 小时，Codex 通过本机路径按权限读取。要长期保存请让它将文件复制到当前项目。
  - 电脑上的文档、表格、压缩包、音视频等成果可在回复下方显示为文件卡片。卡片只显示名称和大小，点「下载」才传输所选文件。可以直接对 Codex 说「把报告保存到当前项目的 out 目录，并在回复中附上本地文件链接。」支持的格式见 [outputs.py](backend/app/codex/outputs.py)。已删除、变更、目录外或敏感文件无法用旧卡片下载。[手机界面预览](docs/screenshots/README.md)
  - 发送区可选图或粘贴，支持每次最多 4 张合计 8 MiB 的 PNG、JPEG 或 WebP。点缩略图查看原图。手机发起的任务使用原生图片输入，给桌面插件追加图片时会在本机暂存，撤回或到期后清理。只有云端文件号、文件已删除且没有副本、仅有外部链接的图片可能无法预览。[图片与缓存预览](docs/screenshots/README.md)
  - 空闲时点发送，运行中点「追加」。Ctrl / ⌘ 加回车与主按钮一致。电脑已答完但仍持有会话时，独立连接会短暂等待写入权释放，仍被占用时交给原生队列。点「排队」仍可主动留给下一轮。继续支持流式回复、中断和逐项审批。
  - 独立连接要给正在运行的桌面任务追加消息时，可在电脑「Agent → Codex」中按[插件说明](plugin/codex-pocket-bridge/README.md)审核接入。手机进入正在运行的原会话，看到「桌面插件在线」后点「追加」。在工具返回时或本轮结束前读取，长工具运行中需要等待。等待读取时可撤回。「已交付」表示插件已转交给 Codex。
  - 在手机打开 Codex 工作台后，结构化方案题会弹出选项，支持多题、自填和「稍后」。点浮动提醒可继续回答。电脑遥控或正在输入时只显示提醒。手机任务和插件已连接的桌面任务可点「提交回答」。插件未连接时按界面提示选择「排队回复」或电脑遥控。未提交内容仅保存在当前页面内。答案与操作审批分开。
  - 运行中尚未接入插件时，点发送后可能等到本轮完成。显示「等待桌面接收」时可以撤回。桌面接手时沿用**该会话的权限和模型**。若主动另选了模型，工作台会保留选择和草稿。已接收的队列消息和插件补充按交付位置回到聊天中，气泡时间表示桌面记录或插件交付时间。
  - 桌面与手机共享落盘历史。电脑已打开的窗口可能需要重新进入会话才能看见更新。在会话详情点「在电脑上打开」可定位原会话。
  - 独立连接按需启动本机 Codex 服务。直连只连接已验证的本地桌面进程。请勿向网络开放 Codex 的本机端口。更多说明见[连接指南](CODEX_CHANGES_REPORT.md)。

- **接入其他 Agent**
  - 打开电脑「Agent → 接入其他 Agent」，填写名称。默认只读，按需分别允许空闲发送、运行中追加和中断任务。点「保存并生成提示词」，将提示词交给目标 Agent，让它按照自己的正式接口实现本地适配器。审核后运行，回到客户端查看连接状态。
  - 连接使用同一系统账户下的本地文件。每个 Agent 有独立的会话和指令，手机从已登录的原网关访问。可在电脑随时停用。[接入协议](docs/agents/PROTOCOL.md) · [示例适配器](plugin/pocket-agent-example/example.py) · [桌面预览](docs/screenshots/desktop-agent-settings.png)

- **电脑遥控与鼠标高阶操控**
  - **自由留白拖动（`free_margin`）与自动边缘对齐（`edge_snap`）**：默认 1.0x 下即可拖动画布，手指在暗色点阵留白区起手也能将准星精确推到屏幕 `0.0 / 1.0` 边角（任务栏、关闭按钮、开始菜单）。
  - **双指捏合缩放与一键居中**：支持 1.0x–3.5x 缩放、横屏全屏与 90° 顺时针虚拟横屏旋转。
  - **鼠标高阶动作与可定制工具栏**：支持左/右键按住（`left_hold` / `right_hold`）、带起点锚环与虚线引导的交互式拖动（`drag`）、短按/长按连点（`rapid_click`），以及 `Esc` 急停自动防卡键释放。
  - **UIA 按钮编号模式**：自动扫描前台窗口可点击控件并编号，小屏一指直点中心。

- **原生 Android 扫码端（`android-app/`）**
  - 内置 Camera2 + ZXing 原生二维码扫描器，**无个人默认地址**，开箱即用。
  - **智能探活路由**：支持 **固定模式（Fixed）** 与 **临时模式（Temp）**。临时模式下若检测到旧隧道失效（2.5 秒探活超时），自动唤醒扫码页换新地址；固定模式下停留离线重试页。
  - **TOFU 自签证书自动信任 + 30 天长效登录**：扫码自动提取目标域名 TLS SHA-256 指纹并记住，支持 30 天滑动续期设备令牌（服务重启不掉登录）及多台电脑在三指菜单内快速切换。
  - **Android 13+ 预测性返回与离线说明书**：返回手势按层级优先关闭灯箱/抽屉/浮层/全屏，最后双击无感退出且保持登录；Web 端与原生 Android 端均内置完整离线使用说明。

---

## 🖼️ 界面预览

下图使用演示数据，在 Chrome 手机尺寸下截取。更多界面见[预览图集](docs/screenshots/README.md)。

<img width="240" alt="反重力工作台" src="docs/screenshots/antigravity.png" />
<img width="240" alt="Codex 首页" src="docs/screenshots/codex-home.png" />
<img width="240" alt="Codex 时间线" src="docs/screenshots/codex-timeline.png" />

---

## 从源码构建 Windows 客户端

需要 Windows x64、.NET 10 SDK、WebView2、Python 3.11+ 与 Node.js，建议 Python 3.13 和 Node.js 24。升级前先完全退出桌面端，在仓库根目录执行以下命令。

```powershell
.\build-desktop.ps1 -CreateShortcut
```

默认安装到 `%LOCALAPPDATA%\Programs\AgyPocket`。脚本构建前端、Python 环境、Windows 工作台和共享启动器。客户端的设置和访问口令需在本机创建。

## 🛠️ 开发者手动安装指南

### 1. 环境准备
- Windows 10 / 11
- Python 3.11+（已验证 Python 3.13.14）
- Node.js 24
- 按需安装 Antigravity Desktop 与 `agy` CLI，或登录 Codex 桌面版

### 2. 安装后端与前端
```powershell
python -m venv backend\.venv
.\backend\.venv\Scripts\pip.exe install -r backend\requirements.txt

cd frontend
npm ci
npm run build
cd ..
```

### 3. 注册官方联动插件（首次执行）
```powershell
powershell -ExecutionPolicy Bypass -File .\install-bridge-plugin.ps1
```
执行后重启一次桌面版 Antigravity，使 `agy-pocket-bridge` Sidecar 与 Hooks 生效。

### 4. 从源码启动服务并扫码配对
双击 `start.bat`（非中文系统推荐）或 `启动反重力远程终端.bat`，也可直接运行：
```powershell
powershell -ExecutionPolicy Bypass -File .\start-agy-pocket.ps1
```
（若需单独登录 Antigravity CLI，可运行 `login-agy.bat` 或 `一键登录agy.bat`。）
首次运行会引导设置访问口令，并探测局域网 IP / 外部穿透地址 / 已安装的 `cloudflared`，随后生成 2 分钟有效的一次性二合一配对二维码。

启动器交互快捷键：
- `[R]` 刷新 2 分钟一次性配对二维码
- `[O]` 打开二维码图片 `pair_qr.png`
- `[M]` 在 `fixed`（固定模式）与 `temp`（临时模式）间切换
- `[U]` 更新外部接入地址（`external` 模式）
- `[N]` 重建隧道
- `[K]` 注销全部已登录手机会话
- `[Q]` 彻底停止后台服务与隧道（直接关闭窗口 `[×]` 则保持后台常驻）

---

## 📱 原生 Android APK 自编译指引

项目提供零 Gradle、零 Google Play Services 的纯命令行 Android APK 构建脚本 `android-app\build-apk.ps1`：

1. 安装 **JDK 17**（`JAVA_HOME` 或 `C:\Program Files\Java\jdk-17`）与 **Android SDK**（`platforms\android-35`、`build-tools\35.0.0`）。
2. 在本地通过环境变量提供签名口令，`AGYPOCKET_KS_PASS` 为必填项。请勿提交真实签名材料：
   ```powershell
   $env:AGYPOCKET_KS_PASS = "your-keystore-password"
   $env:AGYPOCKET_KEY_PASS = "your-key-password"
   $env:AGYPOCKET_KS_ALIAS = "agypocket"
   ```
3. 执行编译（首次会自动从 Maven Central 下载纯 Java 依赖 `zxing-core-3.5.3.jar` 到 `android-app\libs\`）：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\android-app\build-apk.ps1
   ```
4. 指定已有密钥库时用 `-KeystorePath`，省略时使用项目内本地开发库。自签名包不能覆盖其他签名的安装。输出签名后的安装包位于 `android-app\dist\AgyPocket.apk`。

> **分发说明**：成品 `AgyPocket.apk` 仅通过 **GitHub Releases** 分发，不随源码提交进 Git 仓库。

---

## 🔒 安全架构说明

手机访问权限可能涉及本机文件、工具调用和桌面控制，请仅向可信设备展示配对码。外网请使用 HTTPS，确认首次信任的证书与服务地址。聊天、文件和遥控数据没有独立的应用层端到端加密，使用第三方代理时请确认 TLS 在何处终止。

- **口令加盐 scrypt 哈希**：访问口令仅保存盐值与哈希，不存明文；首次口令初始化仅允许本机环回（Loopback）或启动器终端执行。
- **防爆破锁定 + HttpOnly Cookie + CSRF + TOTP**：连续输错 5 次触发 15 分钟 IP 锁定；WebSocket 强制校验 Origin 防御 CSWSH；可选绑定 Google / Microsoft Authenticator 6 位动态验证码。
- **内部 Hook 环回隔离**：`/api/internal/hook/*` 仅放行本机直连并校验 64 位随机密钥 `X-AgyPocket-Hook-Secret`，拒绝任何带代理转发头的请求。
- **30 天滑动设备令牌 + 分模式配对码**：已登录设备持久化于 `config/device_sessions.json` 并支持单设备注销与一键全撤；固定模式（Fixed）下配对二维码可复用直至主动重置，临时模式（Temp）保持 2 分钟单次消费即作废；后端访问日志自动脱敏配对与会话令牌；Android 客户端仅对扫码确认的目标域名存储 TOFU 证书 SHA-256 指纹。
- **公网暴露务必走 HTTPS**：任何公网穿透访问入口（如 Cloudflare Tunnel、SakuraFrp、frp + 反向代理等）必须启用 HTTPS 加密传输；明文 HTTP 仅限可信局域网直连或 Tailscale / WireGuard 等端到端加密组网环境。
- **Windows 锁屏状态下桌面交互受限**：Windows 锁屏或进入 UAC 安全桌面时，系统会拦截桌面 UI 自动化（UIA）、抓屏与鼠标/键盘注入（同时影响桌面输入框原生同步 `native_first`），远程桌面操控需保持系统处于解锁状态（建议仅熄屏、不自动锁屏/休眠）。

---

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。
