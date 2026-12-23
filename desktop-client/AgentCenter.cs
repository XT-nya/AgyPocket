using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;

namespace AgyPocket.Desktop;

public partial class MainWindow
{
    private AgentInfo? chosen;
    private HookReview? hookReview;
    private const string NewLinkNote = "不勾选任何操作时仅接收公开消息。手机只显示双方都支持的操作。生成提示词不会自动安装或运行对方的代码。";

    private async void Agents_Click(object sender, RoutedEventArgs e)
    {
        Navigate(AgentsPage);
        await RunAsync(async () => await LoadAgentsAsync(new { op = "agents_list" }));
    }

    private async void AgentsReload_Click(object sender, RoutedEventArgs e)
    {
        string? previous = chosen?.Id;
        await RunAsync(async () => await LoadAgentsAsync(new { op = "agents_list" }, previous));
    }

    private async Task LoadAgentsAsync(object payload, string? preferred = null)
    {
        var reply = await host.CallAsync(payload);
        if (quitting) return;
        Apply(reply);
        if (!reply.Ok) return;
        hookReview = reply.Hook;
        NativeAgyLabel.Text = reply.AgyReady ? "已检测到桥接插件" : "尚未检测到插件";
        HookShort.Text = hookReview?.Installed == true ? "已配置追加插件" : "查看追加插件";
        AgentEmpty.Visibility = reply.Agents.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
        AgentRows.Children.Clear();
        foreach (var item in reply.Agents)
        {
            var name = new TextBlock { Text = item.Name, FontWeight = FontWeights.SemiBold, TextTrimming = TextTrimming.CharacterEllipsis, MaxWidth = 210 };
            var note = new TextBlock { Text = !item.Enabled ? "已停用" : item.Online ? "已连接" : "等待适配器",
                Style = (Style)FindResource("Hint"), Margin = new Thickness(0, 3, 0, 0) };
            var body = new StackPanel { HorizontalAlignment = HorizontalAlignment.Left };
            body.Children.Add(name);
            body.Children.Add(note);
            var button = new Button { Content = body, HorizontalContentAlignment = HorizontalAlignment.Left,
                ToolTip = item.Name, Margin = new Thickness(0, 0, 0, 6) };
            button.Click += (_, _) => EditAgent(item);
            AgentRows.Children.Add(button);
        }
        string? id = reply.AgentId.Length > 0 ? reply.AgentId : preferred;
        if (reply.Agents.FirstOrDefault(a => a.Id == id) is { } selected) EditAgent(selected);
        else ViewNative(true);
        if (reply.AgentPrompt.Length > 0)
            ShowAgentDocument("接入提示词", "复制给目标 Agent。提示词包含本机连接路径，请核对后再分享。", reply.AgentPrompt, false);
    }

    private void ViewNative(bool codex)
    {
        chosen = null;
        CustomPane.Visibility = Visibility.Collapsed;
        NativeAgentPane.Visibility = Visibility.Visible;
        ReviewPanel.Visibility = codex ? Visibility.Visible : Visibility.Collapsed;
        NativeTitle.Text = codex ? "Codex 桌面追加" : "Antigravity 桌面桥接";
        NativeDescription.Text = codex
            ? "手机发送经常等待时，可到「设置 → Codex 连接」启用桌面直连。直连无需追加插件。下方插件仅用于独立连接时给运行中的任务追加消息。"
            : "沿用现有反重力连接。手机端可以切换项目和会话，查看进展、发送消息并进行审批。管理其他 Agent 不会更改这条连接。";
        NativeStatus.Text = !codex ? NativeAgyLabel.Text :
            !state.CodexEnabled ? "已在网关设置中停用 Codex。" :
            hookReview is null ? "无法读取本机钩子配置。请检查程序和配置文件。" :
            hookReview.Trusted == true ? "Codex 已确认信任这三项。已打开的会话可能需要重新加载，是否接入以手机当前回合的状态为准。" :
            hookReview.Installed ? "已配置。点「检查状态」核对信任。手机出现「桌面插件在线」即可直接追加。" :
            "未接入追加插件。新建与空闲会话仍可使用。";
        HookDetail.Text = hookReview == null ? "" :
            "脚本指纹  " + hookReview.Digest[..Math.Min(12, hookReview.Digest.Length)] + "   ·   安装前自动备份";
        InstallHook.IsEnabled = state.CodexEnabled && hookReview is not null;
        InstallHook.Content = hookReview?.Installed == true ? "查看并审核" : "审核并接入";
        RemoveHook.Visibility = hookReview?.Installed == true ? Visibility.Visible : Visibility.Collapsed;
    }

    private static string CapName(string value) => value switch { "send" => "空闲发送", "steer" => "运行中追加",
        "interrupt" => "中断任务", _ => "未识别" };

    private void EditAgent(AgentInfo? info)
    {
        chosen = info;
        NativeAgentPane.Visibility = Visibility.Collapsed;
        CustomPane.Visibility = Visibility.Visible;
        AgentFormTitle.Text = info == null ? "接入其他 Agent" : "管理接入";
        AgentName.Text = info?.Name ?? "";
        GrantSend.IsChecked = info?.Allowed.Contains("send") ?? false;
        GrantSteer.IsChecked = info?.Allowed.Contains("steer") ?? false;
        GrantStop.IsChecked = info?.Allowed.Contains("interrupt") ?? false;
        AgentStatus.Text = info == null ? NewLinkNote : !info.Enabled ? "此接入已停用，手机端不可见。"
            : !info.Online ? "等待本机适配器接入。把提示词发送给对应 Agent，完成后点「刷新」。"
            : "当前已连接。可用操作为 " + (info.Capabilities.Length == 0 ? "只读" : string.Join("、", info.Capabilities.Select(CapName))) + "。";
        GeneratePrompt.Content = info == null ? "生成接入提示词" : "保存并生成提示词";
        ShowPrompt.Visibility = ToggleAgent.Visibility = info == null ? Visibility.Collapsed : Visibility.Visible;
        ToggleAgent.Content = info?.Enabled == true ? "停用" : "启用";
    }

    private void NewAgent_Click(object sender, RoutedEventArgs e) { EditAgent(null); AgentName.Focus(); }
    private void CodexAgent_Click(object sender, RoutedEventArgs e) => ViewNative(true);
    private void AgyAgent_Click(object sender, RoutedEventArgs e) => ViewNative(false);

    private async void AgentSave_Click(object sender, RoutedEventArgs e)
    {
        string name = AgentName.Text.Trim();
        if (name.Length == 0) { Note("请先填写 Agent 名称。", true); AgentName.Focus(); return; }
        var allowed = new List<string>();
        if (GrantSend.IsChecked == true) allowed.Add("send");
        if (GrantSteer.IsChecked == true) allowed.Add("steer");
        if (GrantStop.IsChecked == true) allowed.Add("interrupt");
        if (chosen != null && !chosen.Allowed.SequenceEqual(allowed)
            && !Confirm("更改能力会撤销尚未取走的消息，适配器需要重新连接。继续吗？")) return;
        await RunAsync(async () => await LoadAgentsAsync(new { op = "agents_save", id = chosen?.Id ?? "", name, allowed }));
    }

    private async void AgentPrompt_Click(object sender, RoutedEventArgs e) =>
        await RunAsync(async () => await LoadAgentsAsync(new { op = "agents_prompt", id = chosen?.Id }));

    private async void AgentToggle_Click(object sender, RoutedEventArgs e)
    {
        if (chosen is null || (chosen.Enabled && !Confirm("停用后手机将隐藏此 Agent，并撤销未取走的消息。继续吗？"))) return;
        await RunAsync(async () => await LoadAgentsAsync(new { op = "agents_enable", id = chosen.Id, enabled = !chosen.Enabled }));
    }

    private async void HookCheck_Click(object sender, RoutedEventArgs e) =>
        await RunAsync(async () => await LoadAgentsAsync(new { op = "agents_verify" }));

    private async void HookInstall_Click(object sender, RoutedEventArgs e)
    {
        if (hookReview is not { } hook) return;
        var detail = "UserPromptSubmit    登记会话与回合 ID\nPostToolUse    工具完成后读取手机补充\nStop    结束前补收并在原回合继续\n\n" +
            "脚本只读写 AgyPocket 的本地消息库。Codex 会向脚本提供事件数据，脚本不保存工具输入、输出或电脑提示词。手机记录展示 24 小时，在网关运行时定期清理。内容进入 Codex 后也可能保存在会话记录中。\n\n" +
            $"脚本文件\n{hook.Source}\n\nSHA-256\n{hook.Digest}\n\n执行命令\n{hook.Command}\n\n钩子配置\n{hook.File}\n\n" +
            "安装前备份 hooks.json 和 config.toml。仅为上述三个精确定义登记信任，不改动其他钩子。";
        if (!ShowAgentDocument("审核 Codex 插件", "请核对三项钩子、脚本和命令后再决定是否信任。", detail, true)) return;
        await RunAsync(async () => await LoadAgentsAsync(new { op = "agents_codex", enable = true, reviewed = true, digest = hook.Digest }));
    }

    private async void HookRemove_Click(object sender, RoutedEventArgs e)
    {
        if (hookReview is not { } hook || !Confirm("移除本版的三个钩子，停止接收补充消息。其他插件保留，继续吗？")) return;
        await RunAsync(async () => await LoadAgentsAsync(new { op = "agents_codex", enable = false, reviewed = true, digest = hook.Digest }));
    }

    private bool ShowAgentDocument(string title, string intro, string text, bool review) =>
        CreateAgentDocument(title, intro, text, review).ShowDialog() == true;

    internal Window CreateAgentDocument(string title, string intro, string text, bool review)
    {
        var dialog = new Window {
            Owner = this, WindowStartupLocation = WindowStartupLocation.CenterOwner, Title = "AgyPocket · " + title,
            Width = Math.Min(690, SystemParameters.WorkArea.Width - 28), Height = Math.Min(605, SystemParameters.WorkArea.Height - 28),
            Background = Background, Foreground = Foreground, FontFamily = FontFamily, FontSize = 14, ShowInTaskbar = false
        };
        dialog.Resources.MergedDictionaries.Add(Resources);
        var content = new DockPanel { Margin = new Thickness(22) };
        var heading = new TextBlock { Text = title, Style = (Style)FindResource("Title") };
        DockPanel.SetDock(heading, Dock.Top);
        content.Children.Add(heading);
        var tip = new TextBlock { Text = intro, TextWrapping = TextWrapping.Wrap, Style = (Style)FindResource("Hint"),
            Margin = new Thickness(0, 8, 0, 16) };
        DockPanel.SetDock(tip, Dock.Top);
        content.Children.Add(tip);
        var actions = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right,
            Margin = new Thickness(0, 16, 0, 0) };
        var close = new Button { IsCancel = true, Content = review ? "取消" : "关闭", MinWidth = 78, Margin = new Thickness(0, 0, 10, 0) };
        var apply = new Button { Content = review ? "备份并信任这三项" : "复制提示词", Style = (Style)FindResource("Primary") };
        apply.Click += (_, _) => {
            if (review) { dialog.DialogResult = true; return; }
            try { Clipboard.SetText(text); apply.Content = "已复制"; }
            catch (Exception) { tip.Text = "剪贴板暂不可用。请选中文本后按 Ctrl+C。"; }
        };
        actions.Children.Add(close);
        actions.Children.Add(apply);
        DockPanel.SetDock(actions, Dock.Bottom);
        content.Children.Add(actions);
        content.Children.Add(new TextBox { IsReadOnly = true, Text = text, TextWrapping = TextWrapping.Wrap, AcceptsReturn = true,
            VerticalContentAlignment = VerticalAlignment.Top, VerticalScrollBarVisibility = ScrollBarVisibility.Auto });
        dialog.Content = content;
        return dialog;
    }
}
