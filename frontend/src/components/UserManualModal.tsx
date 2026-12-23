import { useEffect, useRef } from 'react';
import { BookOpen, Globe, Hand, HelpCircle, QrCode, Shield, Smartphone, X } from 'lucide-react';

interface UserManualModalProps {
  open: boolean;
  onClose: () => void;
}

export function UserManualModal({ open, onClose }: UserManualModalProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  // Fallback for browsers without native closedby="any" support (per modern-web-guidance light-dismiss-a-dialog)
  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg || 'closedBy' in HTMLDialogElement.prototype) return;

    let pressedOutside = false;
    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    const onDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e)) {
        onClose();
      }
      pressedOutside = false;
    };
    dlg.addEventListener('pointerdown', onDown);
    dlg.addEventListener('pointerup', onUp);
    return () => {
      dlg.removeEventListener('pointerdown', onDown);
      dlg.removeEventListener('pointerup', onUp);
    };
  }, [onClose]);

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby="user-manual-title"
      {...({ closedby: 'any' } as Record<string, string>)}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      onClose={() => {
        if (open) onClose();
      }}
      className="m-auto w-[min(36rem,94dvw)] max-h-[88dvh] rounded-3xl"
    >
      <div className="glass-elevated prism-border rounded-3xl flex flex-col max-h-[88dvh] overflow-hidden shadow-2xl">
        <div className="px-4 py-3.5 border-b border-white/10 flex items-center justify-between gap-2 shrink-0">
          <div className="flex items-center gap-2">
            <BookOpen className="w-5 h-5 text-sky-400" />
            <h1 id="user-manual-title" className="text-base font-bold">
              AgyPocket 使用说明书
            </h1>
          </div>
          <button
            type="button"
            onClick={onClose}
            autoFocus
            className="w-9 h-9 rounded-xl hover:bg-white/10 flex items-center justify-center"
            aria-label="关闭说明书"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto obsidian-scroll p-4 space-y-4 text-xs leading-relaxed">
          <section className="glass-panel rounded-2xl p-3.5 space-y-1.5">
            <div className="font-semibold text-sm flex items-center gap-1.5 text-sky-300">
              <QrCode className="w-4 h-4" />
              <span>1. 快速上手与首次配对</span>
            </div>
            <p className="opacity-85">
              在电脑上运行 <code className="font-mono">start.bat</code>，设置访问口令并确认接入地址。请只用自己的手机扫描配对二维码。临时码两分钟内有效，固定码可以重复使用，请妥善保管。
            </p>
            <p className="opacity-80">
              使用原生 Android App 扫码可自动记住设备名称、连接模式（固定/临时）与自签 HTTPS 指纹，并自动完成免密登录；也可直接在手机浏览器打开配对链接。
            </p>
            <p className="opacity-80">
              <strong>工作台效率技巧（v2.2+）</strong>：左上角抽屉支持<strong>按项目折叠/展开会话</strong>（记住折叠状态、支持一键全折/全展与关键词搜索），并适配 Antigravity v2.39+ 官方 Sidecar <code className="font-mono">--as-user --model</code>，锁屏后台也可原生续聊与原地切换模型。
            </p>
          </section>

          <section className="glass-panel rounded-2xl p-3.5 space-y-1.5">
            <div className="font-semibold text-sm flex items-center gap-1.5 text-violet-300">
              <Shield className="w-4 h-4" />
              <span>2. 固定模式（Fixed）与临时模式（Temp）</span>
            </div>
            <ul className="list-disc pl-4 space-y-1 opacity-85">
              <li>
                <strong>固定模式（Fixed）</strong>：适合局域网固定 IP、SakuraFrp、Tailscale、自建 frp 或 Cloudflare Named Tunnel。启动 App 时若暂未连上，会停留在离线重试页，不会盲目跳扫码。
              </li>
              <li>
                <strong>临时模式（Temp）</strong>：适合 Cloudflare 免费临时隧道（每次启动都会变新域名）。启动 App 若检测到旧临时地址已失效（2.5 秒探活超时），将自动打开扫码页面提示扫描电脑新二维码。
              </li>
            </ul>
          </section>

          <section className="glass-panel rounded-2xl p-3.5 space-y-1.5">
            <div className="font-semibold text-sm flex items-center gap-1.5 text-emerald-300">
              <Globe className="w-4 h-4" />
              <span>3. 自选内网穿透方案</span>
            </div>
            <ul className="list-disc pl-4 space-y-1 opacity-85">
              <li>
                <strong>Cloudflare 免费隧道</strong>：无需公网 IP。自行安装 <code className="font-mono">cloudflared</code> 到系统 PATH 后即可使用零配置临时链接（Quick）或绑定自己域名的固定链接（Named）。
              </li>
              <li>
                <strong>SakuraFrp / 自建 frp / Tailscale</strong>：保持 <code className="font-mono">tunnel_mode = external</code>，在设置或启动器 <code className="font-mono">[U]</code> 中填入公网/内网穿透地址即可。
              </li>
              <li>
                <strong>纯局域网直连</strong>：手机与电脑在同一 Wi-Fi 下时，直接使用启动器自动探测的 <code className="font-mono">http://&lt;局域网IP&gt;:18765</code>。
              </li>
            </ul>
          </section>

          <section className="glass-panel rounded-2xl p-3.5 space-y-1.5">
            <div className="font-semibold text-sm flex items-center gap-1.5 text-amber-300">
              <Hand className="w-4 h-4" />
              <span>4. 桌面遥控台手势与鼠标高阶动作</span>
            </div>
            <ul className="list-disc pl-4 space-y-1 opacity-85">
              <li>
                <strong>自由留白拖动（默认）</strong>：即使 1.0x 倍率也可拖动画面，支持把桌面边缘拖入屏幕中央；在暗色点阵留白区滑动手指，一样能将准星精准推到 0.0 / 1.0 屏幕边角（关闭按钮、任务栏、开始菜单）。
              </li>
              <li>
                <strong>自动边缘对齐</strong>：可在设置抽屉切换，1.0x 严格居中、放大后不露黑边。
              </li>
              <li>
                <strong>双指捏合与一键复位</strong>：双指捏合可在 1.0x–3.5x 间缩放并跟随双指中点平移；点击倍率数字（如 <code className="font-mono">1.5x</code>）一键居中复位。
              </li>
              <li>
                <strong>按住拖动 / 按住 / 连点</strong>：支持左键按住、右键按住、起点锚点+虚线预览的「按住拖动」，以及「连点」（短按连点指定次数，长按超过 280ms 持续连点）。快捷按钮可在设置中自由增减。
              </li>
              <li>
                <strong>按钮编号 / 横屏全屏 / 画质记忆</strong>：点击「按钮编号」可用 UIA 自动给前台窗口按钮标号直点；「横屏全屏」支持自动或手动旋转 90°；所选画质（流畅/均衡/高清）会自动持久化记忆，切换页面或重新打开即保持上次画质。
              </li>
            </ul>
          </section>

          <section className="glass-panel rounded-2xl p-3.5 space-y-1.5">
            <div className="font-semibold text-sm flex items-center gap-1.5 text-sky-300">
              <Smartphone className="w-4 h-4" />
              <span>5. 原生 Android App 三指快捷菜单</span>
            </div>
            <p className="opacity-85">
              在原生安卓客户端任意页面<strong>三指同时轻触屏幕</strong>，即可呼出原生控制面板：一键打开扫码连接、切换固定/临时模式、在多台已保存电脑间快速切换、开启聊天极致沉浸全屏、或离线查看本说明书。
            </p>
          </section>

          <section className="glass-panel rounded-2xl p-3.5 space-y-1.5">
            <div className="font-semibold text-sm flex items-center gap-1.5 text-rose-300">
              <HelpCircle className="w-4 h-4" />
              <span>6. 手机与桌面 Codex 接续</span>
            </div>
            <p>在电脑上打开并登录 Codex。手机切换到 Codex，点左上角选择项目或无项目会话。要开新对话，点右上角的新建图标，核对目录、模型和思考强度后发送。</p>
            <p>空闲时点箭头直接发送。手机发起的任务正在执行时，点「追加」补充当前指令，点「排队」留到下一轮。连接键盘时 Ctrl 或 ⌘ 加回车执行主按钮操作。</p>
            <p>如果消息总在等待，先在电脑端正常退出 Codex，到 AgyPocket 设置中点「启动共享 Codex」，检查直连后保存。沿用电脑权限需要在电脑上单独确认。要恢复独立连接，切回原模式再保存即可。</p>
            <p>独立连接可在电脑客户端「Agent」里审核并安装 Codex 追加插件。已打开的会话需要重新加载插件。看到「桌面插件在线」后直接点「追加」，消息会在工具执行完或本轮准备结束时交给 Codex。未读取的消息可撤回，10 分钟后失效，不会转投下一轮。</p>
            <p>桌面保留会话时，照常点发送，工作台会自动交给桌面。显示「等待桌面接收」时可以撤回到草稿。请先确认撤回成功，再切换连接或重新发送。未接入插件的任务可能等到本轮结束才接收。桌面接手会沿用该会话的模型和权限。</p>
            <p>手机补充交付后会回到对应的聊天位置。气泡上的时间表示桌面记录或插件交付的时间，不能确认模型读完了内容。</p>
            <p>打开过的会话会自动缓存。会话列表可筛选「已缓存」或批量保存最近消息，同步前仅供阅读。</p>
            <p>在「设置 → Codex 会话缓存」里输入会话数量和保留天数，点「保存缓存设置」。想一直保留所有已缓存的会话，可同时选「不限数量」和「永久保留」。清除缓存、退出登录或系统回收空间会移除本机副本，电脑记录仍保留。</p>
            <p>回复下方的文件卡片显示名称和大小，点「下载」后才会传输。文件必须仍在这段会话的工作目录内。如果没有卡片，可让 Codex 把成果保存到当前项目，并在回复中附上本地文件链接。</p>
            <p>点图片图标选图，或把图片粘贴到输入框。每次最多 4 张 PNG、JPEG、WebP，合计不超过 8 MB。点缩略图可以放大。桌面插件通过临时文件接收图片，电脑保留约 24 小时。原图已删除且没有保存副本时无法恢复。</p>
            <p>电脑窗口可能需要重新进入会话才能看到更新。电脑端发起的操作仍由电脑端审批。要使用 ChatGPT，请切换到「电脑遥控」。</p>
          </section>

          <section className="glass-panel rounded-2xl p-3.5 space-y-1.5">
            <div className="font-semibold text-sm flex items-center gap-1.5 text-rose-300">
              <HelpCircle className="w-4 h-4" />
              <span>7. 常见问题排查</span>
            </div>
            <ul className="list-disc pl-4 space-y-1 opacity-85">
              <li>
                <strong>电脑处于锁屏状态时</strong>，Windows 会隔离普通截图与鼠标输入。可以继续使用后台对话，解锁后再操作屏幕。
              </li>
              <li>
                <strong>提示 Sidecar 尚未在线</strong>：在电脑端运行一次 <code className="font-mono">install-bridge-plugin.ps1</code> 并重启桌面版 Antigravity 即可。
              </li>
              <li>
                <strong>自签 HTTPS 证书提示</strong>：通过 App 扫码接入时会自动以 TOFU 机制绑定该域名的 SHA-256 指纹；更换新证书后，可在三指菜单清除证书记录后重新扫码绑定。
              </li>
            </ul>
          </section>
        </div>
      </div>
    </dialog>
  );
}
