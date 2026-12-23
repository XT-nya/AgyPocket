using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using System.Threading.Tasks;
using Forms = System.Windows.Forms;

namespace AgyPocket.Desktop;

public partial class MainWindow : Window
{
    private readonly HostClient host = new();
    private readonly Forms.NotifyIcon tray;
    private readonly Forms.ToolStripItem trayToggle;
    private readonly DispatcherTimer clock = new() { Interval = TimeSpan.FromSeconds(1) };
    private Status state = new();
    private WorkbenchView? work;
    private bool busy, polling, quitting, canClose, trayTip, workOpened;
    private bool readingBoard, refreshAfterRead;
    private long hideAt, nextPoll;
    private const string DefaultHint = "关闭窗口后驻留托盘，右键托盘图标可退出。";
    private static long Now => DateTimeOffset.UtcNow.ToUnixTimeSeconds();

    public MainWindow()
    {
        InitializeComponent();
        InitializeTheme();
        WorkPage.RefreshRequested += async force => await RefreshBoardAsync(force);
        WorkPage.OpenRequested += async (row, preview) => await OpenFromBoardAsync(row, preview);
        WorkPage.ManageRequested += () => Agents_Click(this, new RoutedEventArgs());
        WorkPage.Feedback += Note;
        var menu = new Forms.ContextMenuStrip();
        menu.Items.Add("连接中心", null, (_, _) => { Restore(); Navigate(HomePage); });
        menu.Items.Add("打开工作台", null, async (_, _) => { Restore(); await ShowWorkAsync(); });
        menu.Items.Add(new Forms.ToolStripSeparator());
        trayToggle = menu.Items.Add("启动服务", null, async (_, _) => { Restore(); await ToggleAsync(); });
        menu.Items.Add("退出 AgyPocket", null, async (_, _) => { Restore(); await QuitAsync(); });
        tray = new Forms.NotifyIcon {
            Icon = System.Drawing.Icon.ExtractAssociatedIcon(Environment.ProcessPath!) ?? System.Drawing.SystemIcons.Application,
            Text = "AgyPocket", ContextMenuStrip = menu, Visible = true
        };
        tray.MouseClick += (_, args) => { if (args.Button == Forms.MouseButtons.Left) Restore(); };
        Navigate(HomePage);
        SetBusy(true);
        Loaded += OnFirstShow;
        StateChanged += (_, _) => {
            Frame.Margin = WindowState == WindowState.Maximized ? new Thickness(8) : new Thickness();
            MaximizeButton.Content = WindowState == WindowState.Maximized ? "\uE923" : "\uE922";
            if (WindowState == WindowState.Minimized) Conceal();
        };
        clock.Tick += Tick;
    }

    private async void OnFirstShow(object sender, RoutedEventArgs e)
    {
        Loaded -= OnFirstShow;
        SetBusy(false);
        await RunAsync(async () => {
            if (!await Request(new { op = "status" })) return;
            FillSettings();
            if (state.Ready) await StartAsync();
            else { Navigate(SettingsPage); Note("首次使用，请设置访问口令和连接方式。"); }
        });
        if (!quitting) clock.Start();
    }

    private void Navigate(FrameworkElement page)
    {
        if (quitting) return;
        if (page != HomePage) Conceal();
        PreviewPage.Visibility = page == PreviewPage ? Visibility.Visible : Visibility.Collapsed;
        foreach (var (body, tab) in new (FrameworkElement,Button)[] {
            (HomePage, HomeTab), (WorkPage, WorkTab), (AgentsPage, AgentsTab), (SettingsPage, SettingsTab)
        })
        {
            bool active = body == page || (body == WorkPage && page == PreviewPage);
            body.Visibility = body == page ? Visibility.Visible : Visibility.Collapsed;
            tab.SetResourceReference(ForegroundProperty, active ? "Accent" : "Muted");
            if (active) tab.SetResourceReference(BackgroundProperty, "Soft");
            else tab.ClearValue(BackgroundProperty);
        }
    }

    private async void Tick(object? sender, EventArgs e)
    {
        if (quitting) return;
        if (hideAt != 0 && Now >= hideAt) Conceal();
        if (busy || polling || Now < nextPoll) return;
        nextPoll = Now + (IsVisible && WindowState != WindowState.Minimized ? 5 : 20);
        if (WorkPage.IsVisible && WindowState != WindowState.Minimized && state.Running)
        {
            await RefreshBoardAsync(false);
            return;
        }
        polling = true;
        try
        {
            var updated = await host.CallAsync(new { op = "status" });
            if (busy || quitting) return;
            if (state.Running && !updated.Running) Note("网关已停止。请检查设置后重新启动。", true);
            Apply(updated);
        }
        finally { polling = false; }
    }

    private void Note(string message = DefaultHint, bool error = false)
    {
        Feedback.Text = message;
        Feedback.ToolTip = message;
        Feedback.SetResourceReference(ForegroundProperty, error ? "Danger" : "Muted");
    }

    private void SetBusy(bool active)
    {
        busy = active;
        HomePage.IsEnabled = WorkPage.IsEnabled = SettingsPage.IsEnabled = AgentsTab.IsEnabled = AgentsPage.IsEnabled = HomeTab.IsEnabled =
            WorkTab.IsEnabled = SettingsTab.IsEnabled = trayToggle.Enabled = !active;
    }

    private async Task RunAsync(Func<Task> operation)
    {
        if (busy || quitting) return;
        SetBusy(true);
        Note();
        try { await operation(); }
        catch (Exception) { Note("操作未完成。请检查本机服务和数据目录后重试。", true); }
        finally { if (!quitting) SetBusy(false); }
    }

    private async Task<bool> Request(object command)
    {
        var updated = await host.CallAsync(command);
        if (quitting) return false;
        Apply(updated);
        return updated.Ok;
    }

    private void Apply(Status info)
    {
        if (info.Url != state.Url || info.Mode != state.Mode || !info.Running) Conceal();
        if (!info.Running && state.Running) ResetWorkbench();
        state = info;
        if (!info.Ok) Note(info.Error, true);
        Headline.Text = info.Running ? "服务运行中" : !info.Ok ? "请检查服务" : info.Ready ? "服务已停止" : "等待设置";
        Indicator.SetResourceReference(System.Windows.Shapes.Shape.FillProperty, info.Running ? "Accent" : "Warning");
        DeviceLabel.Text = $"{info.Device}   ·   端口 {info.Port}";
        DeviceLabel.ToolTip = DeviceLabel.Text;
        ToggleService.Content = trayToggle.Text = info.Running ? "停止服务" : info.Ready ? "启动服务" : "前往设置";
        RestartService.IsEnabled = info.Running;
        tray.Text = "AgyPocket  ·  " + Headline.Text;
        AgyState.Text = info.AgyReady ? "已检测到桥接插件" : "未检测到桥接插件";
        CodexState.Text = !info.CodexEnabled ? "已在本机停用" : info.CodexLink switch {
            "desktop" => "直连 · 跟随电脑权限", "direct" => "桌面直连", "proxy" => "已有代理",
            _ => info.CodexReady ? "独立连接" : "未找到本机程序"
        };
        RemoteState.Text = info.Running ? "随网关启用" : "等待网关启动";
        ModeLabel.Text = info.Mode == "fixed" ? "固定码" : "一次性";
        bool hasAddress = info.Url.Length > 0;
        string channel = info.Tunnel switch { "quick" => "临时隧道", "named" => "命名隧道", _ => "外部地址" };
        AddressLabel.Text = channel + "   ·   " + (info.TunnelStatus == "error" ? "请检查配置" :
            !info.Running ? "网关已停止" : info.Tunnel == "external" ? hasAddress ? "已配置" : "仅本机" :
            info.TunnelStatus == "running" ? "已启动" : "等待就绪");
        Address.Text = hasAddress ? info.Url : "暂无手机访问地址";
        Address.ToolTip = hasAddress ? info.Url : null;
        CopyButton.IsEnabled = hasAddress;
        RotateButton.Content = info.Mode == "fixed" ? "重置配对码" : "重新生成";
        if (hideAt == 0) PairButton.Content = hasAddress ? "显示配对码" : "设置连接方式";
        PairButton.IsEnabled = !hasAddress || info.Running;
        PairTitle.Text = !info.Running ? "网关尚未启动" : hasAddress ? "扫码连接这台电脑" : "配置手机访问地址";
        PairCaption.Text = !info.Running ? "服务启动后可在这里配对" : hasAddress ? "配对码默认隐藏，仅向自己的设备展示" : "也可直接使用本机工作台";
        SaveButton.Content = info.Running ? "保存并重启" : "保存并启动";
        Setup.Visibility = info.Ready ? Visibility.Collapsed : Visibility.Visible;
        ReconnectButton.IsEnabled = info.Running && info.Tunnel != "external";
        RevokeButton.IsEnabled = info.Ready;
        LanButton.IsEnabled = info.SuggestedUrl.Length > 0;
        LoginCount.Text = $"当前有效登录  ·  {info.Clients}";
    }

    private void FillSettings()
    {
        LinkStdio.IsChecked = state.CodexLink == "stdio";
        LinkDirect.IsChecked = state.CodexLink is "direct" or "desktop";
        LinkProxy.Visibility = state.CodexLink == "proxy" ? Visibility.Visible : Visibility.Collapsed;
        LinkProxy.IsChecked = state.CodexLink == "proxy";
        FollowDesktop.IsChecked = state.CodexLink == "desktop";
        LinkResult.Text = "";
        DeviceInput.Text = state.Device;
        PortInput.Text = state.Port.ToString();
        Fixed.IsChecked = state.Mode == "fixed";
        Temporary.IsChecked = !Fixed.IsChecked;
        UrlInput.Text = state.Tunnel == "quick" ? "" : state.Url;
        External.IsChecked = state.Tunnel == "external";
        Quick.IsChecked = state.Tunnel == "quick";
        Named.IsChecked = state.Tunnel == "named";
        UpdateLinkHint();
    }

    private void UpdateLinkHint()
    {
        UrlGroup.Visibility = Quick.IsChecked == true ? Visibility.Collapsed : Visibility.Visible;
        LanButton.Visibility = External.IsChecked == true ? Visibility.Visible : Visibility.Collapsed;
        LinkHint.Text = Quick.IsChecked == true ? "需要 cloudflared。每次启动会获取新的公开地址，手机需更新连接。" :
            Named.IsChecked == true ? "请填写 HTTPS 根地址。需事先在本机配置命名隧道令牌。" :
            "留空仅本机使用。填入局域网 IP 将允许其他设备访问网关，请仅在可信网络使用。公网请配置 HTTPS。";
    }

    private void Link_Changed(object sender, RoutedEventArgs e) => UpdateLinkHint();
    private void Lan_Click(object sender, RoutedEventArgs e)
    {
        if (Uri.TryCreate(state.SuggestedUrl, UriKind.Absolute, out var local)
            && int.TryParse(PortInput.Text, out int port) && port is >= 1024 and <= 65535)
            UrlInput.Text = new UriBuilder(local) { Port = port }.Uri.GetLeftPart(UriPartial.Authority);
        else Note("请检查网关端口和本机网络。", true);
    }

    private async Task<bool> StartAsync()
    {
        Headline.Text = "正在启动";
        Note("正在启动网关并检查本机环境…");
        if (!await Request(new { op = "start" })) return false;
        Note();
        return true;
    }

    private bool Confirm(string question) => MessageBox.Show(this, question, "AgyPocket",
        MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) == MessageBoxResult.Yes;

    private async Task ToggleAsync()
    {
        if (busy || quitting) return;
        if (!state.Ready) { Navigate(SettingsPage); return; }
        if (state.Running && !Confirm("停止服务会断开手机连接，并可能中断正在执行的任务和未发送的草稿。继续吗？")) return;
        await RunAsync(async () => {
            if (state.Running) await Request(new { op = "stop" });
            else await StartAsync();
        });
    }

    private async void Restart_Click(object sender, RoutedEventArgs e)
    {
        if (!Confirm("重启会短暂断开手机连接，可能中断任务并清空工作台草稿。继续吗？")) return;
        await RunAsync(async () => {
            Conceal();
            ResetWorkbench();
            Headline.Text = "正在重启";
            if (await Request(new { op = "restart" })) Note("网关已重新启动。");
        });
    }

    private void LaunchShared_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            var folder = Path.Combine(AppContext.BaseDirectory, "codex-host");
            var path = Path.Combine(folder, "AgyPocket.CodexHost.exe");
            if (!File.Exists(path)) { LinkResult.Text = "缺少启动器，请完整解压 Windows 包或重新构建。"; return; }
            var start = new ProcessStartInfo(path, "--launch") { WorkingDirectory = folder, UseShellExecute = false };
            Process.Start(start)?.Dispose();
            LinkDirect.IsChecked = true;
            LinkResult.Text = "已请求启动。打开后点「检查直连」，确认成功再保存设置。";
        }
        catch (Exception) { LinkResult.Text = "无法启动共享 Codex。请检查本机桌面版和启动器。"; }
    }

    private async void ProbeShared_Click(object sender, RoutedEventArgs e)
    {
        await RunAsync(async () => {
            LinkResult.Text = "正在检查本机共享进程…";
            if (await Request(new { op = "codex_probe" }))
            {
                LinkResult.Text = state.CodexLink is "direct" or "desktop"
                    ? "共享连接正常。" : "共享连接正常。选中「桌面直连」后保存即可生效。";
            }
            else LinkResult.Text = state.Error;
        });
    }

    private string SelectedCodexLink() => LinkDirect.IsChecked == true
        ? (FollowDesktop.IsChecked == true ? "desktop" : "direct")
        : LinkProxy.IsChecked == true ? "proxy" : "stdio";

    private async void Save_Click(object sender, RoutedEventArgs e)
    {
        if (!int.TryParse(PortInput.Text, out int port) || port is < 1024 or > 65535)
        { Note("请输入 1024 到 65535 之间的端口号。", true); return; }
        if (!state.Ready && (NewPassword.Password.Length is < 6 or > 128 || NewPassword.Password != RepeatPassword.Password))
        { Note("两次输入的口令需要一致，长度为 6–128 个字符。", true); return; }
        string codexLink = SelectedCodexLink();
        bool elevate = codexLink == "desktop" && state.CodexLink != "desktop";
        if (elevate && !Confirm("所有已配对设备都能以桌面会话的权限向 Codex 发送消息。若电脑允许完全访问或免审批，手机也会沿用。确认只授权了可信设备并开启？")) return;
        if (state.Running && !Confirm("应用设置时需要重启网关。手机会暂时断开，任务和草稿也可能中断。继续吗？")) return;
        await RunAsync(async () => {
            bool wasRunning = state.Running;
            if (wasRunning && !await Request(new { op = "stop" })) return;
            string tunnel = Quick.IsChecked == true ? "quick" : Named.IsChecked == true ? "named" : "external";
            var command = new { op = "configure", device = DeviceInput.Text.Trim(), port, tunnel,
                codex_link = codexLink, confirm_desktop_permissions = elevate,
                mode = Fixed.IsChecked == true ? "fixed" : "temp", url = UrlInput.Text.Trim(),
                passphrase = state.Ready ? "" : NewPassword.Password };
            NewPassword.Clear();
            RepeatPassword.Clear();
            if (!await Request(command))
            {
                var error = state.Error;
                if (wasRunning && await StartAsync()) Note(error + " 已按原配置重新启动。", true);
                return;
            }
            FillSettings();
            if (await StartAsync()) Navigate(HomePage);
        });
    }

    private async Task RevealAsync(bool reset)
    {
        await RunAsync(async () => {
            Conceal();
            if (!await Request(new { op = "pair", reset })) return;
            string png = state.QrPng;
            state.QrPng = "";
            if (!IsVisible || WindowState == WindowState.Minimized || !HomePage.IsVisible) return;
            using var data = new MemoryStream(Convert.FromBase64String(png));
            var bitmap = new BitmapImage();
            bitmap.BeginInit();
            bitmap.CacheOption = BitmapCacheOption.OnLoad;
            bitmap.StreamSource = data;
            bitmap.EndInit();
            bitmap.Freeze();
            PairImage.Source = bitmap;
            PairImage.Visibility = RotateButton.Visibility = Visibility.Visible;
            PairCover.Visibility = Visibility.Collapsed;
            PairButton.Content = "隐藏配对码";
            hideAt = state.ExpiresAt > 0 ? Math.Min(Now + 120, state.ExpiresAt) : Now + 120;
            Note("请用自己的手机扫码，二维码将在两分钟内自动隐藏。");
        });
    }

    private void Conceal()
    {
        if (hideAt == 0) return;
        hideAt = 0;
        PairImage.Source = null;
        PairImage.Visibility = RotateButton.Visibility = Visibility.Collapsed;
        PairCover.Visibility = Visibility.Visible;
        PairButton.Content = "显示配对码";
        Note();
    }

    private async void Pair_Click(object sender, RoutedEventArgs e)
    {
        if (hideAt != 0) { Conceal(); return; }
        if (state.Url.Length == 0) Navigate(SettingsPage);
        else await RevealAsync(false);
    }

    private async void Rotate_Click(object sender, RoutedEventArgs e)
    {
        if (state.Mode == "fixed" && !Confirm("旧的固定配对码将失效，已登录的设备仍可使用。确定重置吗？")) return;
        await RevealAsync(true);
    }

    private async void Revoke_Click(object sender, RoutedEventArgs e)
    {
        if (!Confirm("所有手机和工作台会退出登录，固定配对码也会失效。继续吗？")) return;
        await RunAsync(async () => {
            if (await Request(new { op = "revoke" }))
            {
                ResetWorkbench();
                Note("已注销所有设备，请重新配对。");
            }
        });
    }

    private async void Reconnect_Click(object sender, RoutedEventArgs e)
    {
        if (!Confirm("重连会暂时断开手机连接，临时隧道的访问地址会变化。继续吗？")) return;
        await RunAsync(async () => {
            if (await Request(new { op = "tunnel_restart" })) Note("已请求重连，请在连接中心查看最新地址。");
        });
    }

    private void Copy_Click(object sender, RoutedEventArgs e)
    {
        try { Clipboard.SetText(state.Url); Note("已复制访问地址，不含配对码。"); }
        catch (System.Runtime.InteropServices.ExternalException) { Note("剪贴板被占用，请重试。", true); }
    }

    private void Folder_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            Directory.CreateDirectory(HostClient.Profile);
            Process.Start(new ProcessStartInfo(HostClient.Profile) { UseShellExecute = true });
        }
        catch (Exception) { Note("无法打开本地数据目录。", true); }
    }

    private void ResetWorkbench()
    {
        if (WorkPage.Visibility == Visibility.Visible || PreviewPage.Visibility == Visibility.Visible) Navigate(HomePage);
        WorkPage.Reset();
        work?.Reset();
        workOpened = false;
    }

    private async Task ShowWorkAsync()
    {
        if (busy || quitting) return;
        if (!state.Ready) { Navigate(SettingsPage); return; }
        if (!state.Running) await RunAsync(async () => { await StartAsync(); });
        if (!state.Running || quitting) return;
        Navigate(WorkPage);
        Note("Ctrl+F 搜索    ·    Enter 打开    ·    Ctrl+D 固定    ·    F5 刷新");
        nextPoll = Now + 5;
        await RefreshBoardAsync(false);
    }

    private async Task RefreshBoardAsync(bool force)
    {
        if (busy || quitting || !state.Running || !WorkPage.IsVisible || WindowState == WindowState.Minimized) return;
        if (readingBoard) { refreshAfterRead |= force; return; }
        readingBoard = true;
        WorkPage.Reading(true);
        try
        {
            var target = WorkPage.Selected;
            var reply = await host.CallAsync(new { op = "board", source = target?.Source ?? "", id = target?.Id ?? "", refresh = force });
            if (quitting || busy || !WorkPage.IsVisible) return;
            Apply(reply);
            if (reply.Ok && reply.Board is not null && reply.Running)
                WorkPage.Update(reply.Board, target?.Key ?? "");
            else WorkPage.Failed();
        }
        catch (Exception) { WorkPage.Failed(); Note("未能刷新工作台，保留上次结果。", true); }
        finally { readingBoard = false; WorkPage.Reading(false); }
        if (refreshAfterRead) { refreshAfterRead = false; await RefreshBoardAsync(true); }
    }

    private async Task OpenFromBoardAsync(BoardRow? row, bool preview)
    {
        if (busy || quitting || !state.Running) return;
        if (!preview && row?.Source == "codex")
        {
            await RunAsync(async () => {
                if (await Request(new { op = "board_open", source = row.Source, id = row.Id }))
                    Note("已请求 Codex 打开原会话。");
            });
            return;
        }
        await ShowPreviewAsync(row);
    }

    private async Task ShowPreviewAsync(BoardRow? target, bool retry = false)
    {
        if (busy || quitting || !state.Running) return;
        PreviewTitle.Text = target == null ? "手机预览   ·   本机网关" : target.SourceName + "   ·   " + target.Title;
        WebSurface.MaxWidth = target == null ? 480 : double.PositiveInfinity;
        WebSurface.HorizontalAlignment = target == null ? HorizontalAlignment.Center : HorizontalAlignment.Stretch;
        WebSurface.Width = target == null ? 460 : double.NaN;
        Navigate(PreviewPage);
        await RunAsync(async () => {
            if (work == null)
            {
                work = new WorkbenchView();
                WebSurface.Content = work;
                work.ThemeChanged += choice => SelectTheme(choice);
                work.SetTheme(themeChoice);
            }
            work.RetryAsync = () => ShowPreviewAsync(target, true);
            if (!workOpened || retry)
            {
                if (!await Request(new { op = "local_pair" })) { Navigate(WorkPage); return; }
                string ticket = state.PairPath;
                state.PairPath = "";
                await work.OpenAsync(state.Port, ticket);
                workOpened = true;
            }
            if (target is not null && !await work.SelectSessionAsync(target.Source, target.Id))
            {
                PreviewTitle.Text = "未能定位目标会话，请返回工作台后重试。";
                Note("目标会话尚未载入，请确认会话标题后再操作。", true);
            }
        });
    }

    public void Restore()
    {
        if (quitting) return;
        if (!IsVisible) Show();
        if (WindowState == WindowState.Minimized) WindowState = WindowState.Normal;
        Activate();
        nextPoll = 0;
    }

    private void CloseToTray()
    {
        Conceal();
        NewPassword.Clear();
        RepeatPassword.Clear();
        Hide();
        if (trayTip) return;
        trayTip = true;
        tray.ShowBalloonTip(2000, "AgyPocket 已收起", "双击桌面图标或单击托盘图标即可打开。", Forms.ToolTipIcon.Info);
    }

    protected override void OnClosing(CancelEventArgs e)
    {
        if (!canClose)
        {
            e.Cancel = true;
            if (!quitting) CloseToTray();
        }
        base.OnClosing(e);
    }

    private async Task QuitAsync()
    {
        if (quitting || !Confirm("退出 AgyPocket 会关闭网关、断开手机连接，可能中断正在执行的任务。退出吗？")) return;
        quitting = true;
        clock.Stop();
        Conceal();
        SetBusy(true);
        Note("正在关闭本机网关…");
        work?.Dispose();
        await host.DisposeAsync();
        tray.Visible = false;
        tray.ContextMenuStrip?.Dispose();
        tray.Icon?.Dispose();
        tray.Dispose();
        canClose = true;
        Close();
    }

    private void Minimize_Click(object sender, RoutedEventArgs e) => WindowState = WindowState.Minimized;
    private void Maximize_Click(object sender, RoutedEventArgs e) =>
        WindowState = WindowState == WindowState.Maximized ? WindowState.Normal : WindowState.Maximized;
    private void Hide_Click(object sender, RoutedEventArgs e) => CloseToTray();
    private void Home_Click(object sender, RoutedEventArgs e) => Navigate(HomePage);
    private void Settings_Click(object sender, RoutedEventArgs e) => Navigate(SettingsPage);
    private async void Work_Click(object sender, RoutedEventArgs e) => await ShowWorkAsync();
    private async void Toggle_Click(object sender, RoutedEventArgs e) => await ToggleAsync();
    private async void Exit_Click(object sender, RoutedEventArgs e) => await QuitAsync();
}
