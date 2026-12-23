using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Shapes;
using System.Windows.Threading;
using Path = System.IO.Path;

namespace AgyPocket.Desktop;

public partial class TaskBoard : UserControl
{
    private readonly HashSet<string> pins = BoardPins.Load();
    private readonly DispatcherTimer focusDelay = new() { Interval = TimeSpan.FromMilliseconds(220) };
    private readonly Dictionary<string, (Button Button, TextBlock Count)> filters = new();
    private string scope = "all", source = "", project = "", lastDetail = "";
    private bool applying, recent;
    private BoardData data = new();
    private BoardRow[] rows = [];
    internal event Action<bool>? RefreshRequested;
    internal event Action<BoardRow?, bool>? OpenRequested;
    internal event Action<string, bool>? Feedback;
    internal event Action? ManageRequested;
    internal BoardRow? Selected => Tasks.SelectedItem as BoardRow;
    internal bool NeedsPreview { get; private set; }

    public TaskBoard()
    {
        InitializeComponent();
        foreach (var (id, text, icon) in new[] {
            ("all", "全部会话", "\uE8A9"), ("active", "运行中", "\uE945"),
            ("inbox", "待处理", "\uE715"), ("pins", "已固定", "\uE840")
        })
        {
            var (button, number) = MakeFilter(text, icon, "");
            button.Click += (_, _) => { scope = id; project = ""; ShowRows(); };
            button.Tag = id;
            Scopes.Children.Add(button);
            filters[id] = (button, number);
        }
        focusDelay.Tick += (_, _) => {
            focusDelay.Stop();
            if (IsVisible && Selected != null) RefreshRequested?.Invoke(false);
        };
        IsVisibleChanged += (_, _) => { if (!IsVisible) focusDelay.Stop(); };
        ShowRows();
    }

    private static Visibility Show(bool condition) => condition ? Visibility.Visible : Visibility.Collapsed;

    private (Button, TextBlock) MakeFilter(string label, string icon, string state)
    {
        var body = new DockPanel();
        var button = new Button { Style = (Style)FindResource("Filter"), Content = body };
        System.Windows.Automation.AutomationProperties.SetName(button, label);
        var number = new TextBlock { FontSize = 12, Margin = new Thickness(5, 0, 0, 0) };
        number.SetResourceReference(ForegroundProperty, "Muted");
        DockPanel.SetDock(number, Dock.Right);
        body.Children.Add(number);
        if (icon != "")
        {
            var glyph = new TextBlock { Text = icon, FontFamily = (FontFamily)FindResource("Symbols"),
                FontSize = 15, Width = 24 };
            body.Children.Add(glyph);
        }
        else
        {
            var led = new Ellipse { Height = 7, Width = 7, VerticalAlignment = VerticalAlignment.Center,
                Margin = new Thickness(3, 0, 10, 0) };
            led.SetResourceReference(Shape.FillProperty, state switch {
                "ok" => "Accent", "error" => "Danger", "warning" or "offline" => "Warning", _ => "Muted" });
            body.Children.Add(led);
        }
        body.Children.Add(new TextBlock { Text = label, FontSize = 13, TextTrimming = TextTrimming.CharacterEllipsis });
        return (button, number);
    }

    private static void Paint(Button b, bool active)
    {
        if (active) b.SetResourceReference(BackgroundProperty, "Soft");
        else b.ClearValue(BackgroundProperty);
        b.SetResourceReference(ForegroundProperty, active ? "Accent" : "Ink");
        b.FontWeight = active ? FontWeights.SemiBold : FontWeights.Normal;
    }

    internal void Reading(bool active)
    {
        RefreshBoard.IsEnabled = !active;
        if (active && data.Stamp == 0)
        {
            Overview.Text = "正在读取本机任务…";
            Synced.Text = "连接本机服务中";
            EmptyLabel.Text = "正在汇总会话…";
        }
    }

    internal void Failed()
    {
        Synced.Text = "刷新失败，当前显示上次结果";
        if (data.Stamp == 0) EmptyLabel.Text = "未能读取会话，请重新刷新";
    }

    internal void Reset()
    {
        scope = "all";
        source = project = lastDetail = "";
        Search.Clear();
        data = new();
        rows = [];
        Sources.Children.Clear();
        ShowRows();
        focusDelay.Stop();
    }

    internal void Update(BoardData next, string requestKey)
    {
        var before = data.Sources;
        data = next;
        var names = next.Sources.ToDictionary(x => x.Key, x => x.Name);
        if (!names.ContainsKey(source)) source = project = "";
        if (!before.SequenceEqual(next.Sources))
        {
            Sources.Children.Clear();
            foreach (var item in next.Sources)
            {
                var (button, count) = MakeFilter(item.Name, "", item.State);
                button.Tag = item.Key;
                button.ToolTip = item.Note;
                button.Click += (_, _) => {
                    source = item.Key == source ? "" : item.Key;
                    project = "";
                    ShowRows();
                };
                Sources.Children.Add(button);
            }
        }
        var current = Selected;
        rows = next.Rows.Select(item => {
            var row = item with { SourceName = names.GetValueOrDefault(item.Source, "Agent"),
                Age = BoardRow.Relative(item.Updated, next.Stamp), Pinned = BoardPins.Has(pins, item.Key) };
            if (current?.Key == row.Key && requestKey != row.Key && current.Updated == row.Updated)
                row = row with { Preview = current.Preview, Who = current.Who };
            return row;
        }).ToArray();
        NeedsPreview = false;
        ShowRows();
        if (Selected is { } selected && requestKey != selected.Key)
        {
            NeedsPreview = true;
            ScheduleDetail();
        }
        Overview.Text = $"{rows.Count(r => r.Running)} 个运行中     ·     {rows.Count(r => r.Attention)} 个待处理";
        Synced.Text = $"更新于 {DateTimeOffset.FromUnixTimeSeconds(next.Stamp).ToLocalTime():HH:mm:ss}    ·    当前页面自动刷新";
    }

    private void ShowRows()
    {
        if (applying || !IsInitialized) return;
        string query = Search.Text.Trim();
        var scoped = rows.Where(r => (source == "" || source == r.Source) &&
            (project == "" || r.ProjectKey == project)).ToList();
        bool Match(BoardRow row, string filter) => filter switch {
            "active" => row.Running, "inbox" => row.Attention, "pins" => row.Pinned, _ => true
        };
        foreach (var (key, controls) in filters)
        {
            Paint(controls.Button, scope == key);
            controls.Count.Text = scoped.Count(row => Match(row, key)).ToString();
        }
        foreach (Button button in Sources.Children)
        {
            string key = (string)button.Tag;
            Paint(button, key == source);
            ((TextBlock)((DockPanel)button.Content).Children[0]).Text = rows.Count(r => r.Source == key).ToString();
        }
        AllSources.SetResourceReference(ForegroundProperty, source.Length == 0 ? "Accent" : "Muted");
        var filtered = scoped.Where(r => Match(r, scope) && (query.Length == 0 ||
            (r.Title + " " + r.Caption + " " + r.Model + " " + r.Folder).Contains(query, StringComparison.OrdinalIgnoreCase)));
        var shown = filtered.OrderByDescending(r => !recent && r.Pinned)
            .ThenByDescending(r => !recent && r.Attention).ThenByDescending(r => !recent && r.Running)
            .ThenByDescending(r => r.Updated).ThenBy(r => r.Key, StringComparer.Ordinal).ToArray();
        string label = project.Length > 0 ? scoped.FirstOrDefault()?.Project ?? "指定项目" : scope switch {
            "active" => "运行中", "inbox" => "待处理", "pins" => "已固定", _ => "全部会话" };
        Collection.Text = $"{label}   {shown.Length}";
        Collection.ToolTip = project.Length == 0 ? null : "单击右侧项目名或按 Esc 取消筛选";
        string? previous = Selected?.Key;
        if (Tasks.ItemsSource is not BoardRow[] old || !old.SequenceEqual(shown))
        {
            applying = true;
            bool wasFocused = Tasks.IsKeyboardFocusWithin;
            try
            {
                Tasks.ItemsSource = shown;
                Tasks.SelectedItem = shown.FirstOrDefault(r => r.Key == previous) ?? shown.FirstOrDefault();
                if (Selected is { } found && (found.Key != previous || wasFocused)) Tasks.ScrollIntoView(found);
                if (wasFocused && Selected != null)
                {
                    Tasks.UpdateLayout();
                    (Tasks.ItemContainerGenerator.ContainerFromItem(Selected) as ListBoxItem)?.Focus();
                }
            }
            finally { applying = false; }
        }
        var chosenSource = data.Sources.FirstOrDefault(s => s.Key == source);
        bool empty = shown.Length == 0;
        Empty.Visibility = Show(empty);
        EmptyLabel.Text = data.Stamp == 0 ? "正在汇总会话…" : query.Length != 0 ? "没有匹配的会话" :
            scope switch {
                "inbox" => "当前没有待处理事项", "active" => "当前没有运行中的任务", "pins" => "点击会话详情中的「固定」，即可在这里快速找到它。",
                _ => "此范围还没有会话"
            };
        ResetFilters.Visibility = Show(scope != "all" || query.Length != 0 || source.Length != 0);
        NoSelection.Visibility = Show(empty);
        EmptySideTitle.Text = chosenSource?.Name ?? "会话详情";
        EmptySideText.Text = chosenSource?.Note ?? "选择一段会话查看进度";
        Inspect();
        if (Selected != null && previous != Selected.Key) ScheduleDetail();
    }

    private void Inspect()
    {
        var row = Selected;
        Inspector.Visibility = Show(row != null);
        Inspector.DataContext = row;
        if (row == null) { lastDetail = ""; return; }
        if (lastDetail != row.Key) RightScroll.ScrollToTop();
        lastDetail = row.Key;
        var info = data.Sources.FirstOrDefault(x => x.Key == row.Source);
        Endpoint.Text = info?.Note ?? "";
        Endpoint.SetResourceReference(ForegroundProperty, info?.State == "ok" ? "Muted" : "Warning");
        PinLabel.Text = row.Pinned ? "取消固定" : "固定";
        PinButton.SetResourceReference(ForegroundProperty, row.Pinned ? "Accent" : "Muted");
        StateValue.Text = row.StateText + (row.Running && row.Started > 0 ? "  ·  " + Duration(data.Stamp - row.Started) : "");
        StateValue.SetResourceReference(ForegroundProperty, row.Tone);
        UpdatedValue.Text = BoardRow.Local(row.Updated);
        ProjectButton.ToolTip = row.ProjectKey == project ? "取消项目筛选" : "筛选项目  " + row.Project;
        ModelLine.Visibility = Show(row.Model != "");
        ActionNotice.Visibility = Show(row.Cue != "");
        ReceiptLine.Visibility = Show(row.Delivered > 0);
        Receipt.Text = "已交付  " + BoardRow.Local(row.Delivered);
        var counts = new[] { (row.Approvals, "待审批"), (row.Questions, "待回答"),
            (row.Pending, "待接收"), (row.Queued, "排队") };
        Counts.Text = string.Join("   ·   ", counts.Where(x => x.Item1 > 0).Select(x => $"{x.Item2} {x.Item1}"));
        Counts.Visibility = Show(Counts.Text.Length != 0);
        Excerpt.Visibility = Show(row.Preview.Length > 0);
        OpenFolder.Visibility = Show(row.Folder.Length > 0 && row.Source is "agy" or "codex");
        OpenDetail.Visibility = Show(row.Source == "codex");
    }

    private static string Duration(long n)
    {
        n = Math.Max(0, n);
        return n < 60 ? "不足 1 分钟" : n < 3600 ? $"{n / 60} 分钟" : $"{n / 3600} 小时 {n / 60 % 60} 分";
    }

    private void ScheduleDetail()
    {
        focusDelay.Stop();
        if (Selected != null && IsVisible) focusDelay.Start();
    }

    private void Task_Selected(object sender, SelectionChangedEventArgs e)
    {
        if (applying || !IsInitialized) return;
        Inspect();
        ScheduleDetail();
    }

    // A recycling VirtualizingStackPanel may keep the old widest row when
    // the desktop is resized. Reflow each realized item to the new viewport.
    private void ListSizeChanged(object sender, SizeChangedEventArgs e)
    {
        if (e.WidthChanged) Tasks.Tag = Math.Max(1, e.NewSize.Width - 10 - SystemParameters.VerticalScrollBarWidth);
    }

    private void Search_Changed(object sender, TextChangedEventArgs e)
    {
        if (!IsInitialized) return;
        bool clear = Search.Text.Length == 0;
        SearchHint.Visibility = FindKey.Visibility = Show(clear);
        ClearSearch.Visibility = Show(!clear);
        ShowRows();
    }

    private void ClearSearch_Click(object sender, RoutedEventArgs e) { Search.Clear(); Search.Focus(); }
    private void ClearSource(object sender, RoutedEventArgs e) { source = project = ""; ShowRows(); }
    private void Reset_Click(object sender, RoutedEventArgs e)
    {
        source = project = "";
        scope = "all";
        Search.Clear();
        ShowRows();
    }

    private void FilterProject_Click(object sender, RoutedEventArgs e)
    {
        if (Selected is not { } item) return;
        if (project == item.ProjectKey && source == item.Source) project = source = "";
        else { source = item.Source; project = item.ProjectKey; scope = "all"; Search.Clear(); }
        ShowRows();
    }

    private void Sort_Click(object sender, RoutedEventArgs e)
    {
        recent = !recent;
        OrderButton.Content = recent ? "最近更新  ↓" : "任务优先  ↓";
        ShowRows();
        if (Selected != null) Tasks.ScrollIntoView(Selected);
    }

    private void Pin_Click(object sender, RoutedEventArgs e)
    {
        if (Selected is not { } item) return;
        try
        {
            BoardPins.Toggle(pins, item.Key);
            rows = rows.Select(r => r.Key == item.Key ? r with { Pinned = !item.Pinned } : r).ToArray();
            ShowRows();
            if (Selected != null) Tasks.ScrollIntoView(Selected);
            Feedback?.Invoke(item.Pinned ? "已取消固定。" : "会话已固定到本机工作台。", false);
        }
        catch (Exception) { Feedback?.Invoke("无法保存固定列表，请检查本机目录权限。", true); }
    }

    private void Copy_Click(object sender, RoutedEventArgs e)
    {
        if (Selected is not { } row) return;
        try
        {
            Clipboard.SetText(row.Summary);
            Feedback?.Invoke("会话摘要已复制。分享前请核对其中的项目名和消息内容。", false);
        }
        catch (System.Runtime.InteropServices.ExternalException) { Feedback?.Invoke("剪贴板被占用，请重试。", true); }
    }

    internal static bool SafeFolder(string raw)
    {
        if (raw.Length < 3 || !char.IsAsciiLetter(raw[0]) || raw[1] != ':' || raw[2] != '\\'
            || raw.AsSpan(2).Contains(':') || raw.IndexOfAny(['"', '%', '\r', '\n', '\0']) >= 0
            || !Path.IsPathFullyQualified(raw) || !string.Equals(Path.GetFullPath(raw), raw, StringComparison.OrdinalIgnoreCase)
            || new DriveInfo(raw.Substring(0, 3)).DriveType != DriveType.Fixed) return false;
        var path = raw.Substring(0, 3);
        foreach (var segment in raw[3..].Split('\\', StringSplitOptions.RemoveEmptyEntries))
        {
            if (segment.EndsWith('.') || segment.EndsWith(' ')) return false;
            path = Path.Combine(path, segment);
            var directory = new DirectoryInfo(path);
            if (!directory.Exists || directory.Attributes.HasFlag(FileAttributes.ReparsePoint)) return false;
        }
        return true;
    }

    private void Folder_Click(object sender, RoutedEventArgs e)
    {
        if (Selected is not { Source: "codex" or "agy" } item) return;
        try
        {
            if (!SafeFolder(item.Folder)) throw new IOException();
            var open = new ProcessStartInfo(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "explorer.exe"))
                { UseShellExecute = false };
            open.ArgumentList.Add(item.Folder);
            Process.Start(open)?.Dispose();
        }
        catch (Exception) { Feedback?.Invoke("无法打开目录。仅支持存在的本机固定磁盘目录。", true); }
    }

    private void OnKeys(object sender, KeyEventArgs e)
    {
        if (e.Key == Key.F5) RefreshRequested?.Invoke(true);
        else if (e.Key == Key.Escape && Search.Text.Length != 0) Search.Clear();
        else if (e.Key == Key.Escape && (source.Length > 0 || scope != "all")) Reset_Click(this, e);
        else if (Keyboard.Modifiers == ModifierKeys.Control && e.Key == Key.F) { Search.Focus(); Search.SelectAll(); }
        else if (Keyboard.Modifiers == ModifierKeys.Control && e.Key == Key.D) Pin_Click(this, e);
        else if (Search.IsKeyboardFocusWithin && e.Key is Key.Down or Key.Enter && Selected is { } selected)
        {
            Tasks.ScrollIntoView(selected);
            Tasks.UpdateLayout();
            (Tasks.ItemContainerGenerator.ContainerFromItem(selected) as ListBoxItem)?.Focus();
        }
        else if (Tasks.IsKeyboardFocusWithin && e.Key == Key.Enter) Open_Click(this, e);
        else return;
        e.Handled = true;
    }

    private void Task_DoubleClick(object sender, MouseButtonEventArgs e)
    {
        if (e.OriginalSource is DependencyObject child && ItemsControl.ContainerFromElement(Tasks, child) is ListBoxItem item &&
            item.DataContext is BoardRow row && row.Key == Selected?.Key) OpenRequested?.Invoke(row, false);
    }
    private void Refresh_Click(object sender, RoutedEventArgs e) => RefreshRequested?.Invoke(true);
    private void Manage_Click(object sender, RoutedEventArgs e) => ManageRequested?.Invoke();
    private void Preview_Click(object sender, RoutedEventArgs e) => OpenRequested?.Invoke(null, true);
    private void Open_Click(object sender, RoutedEventArgs e)
    {
        if (Selected != null) OpenRequested?.Invoke(Selected, false);
    }
    private void OpenDetail_Click(object sender, RoutedEventArgs e)
    {
        if (Selected != null) OpenRequested?.Invoke(Selected, true);
    }
}
