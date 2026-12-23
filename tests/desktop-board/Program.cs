using System;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using AgyPocket.Desktop;

// In-process WPF layout test. No desktop automation, network, model or real profile.
internal static class Program
{
    const long Now = 1797670800;
    private static BoardData Example() => new() {
        Stamp = Now,
        Sources = [
            new() { Key = "agy", Name = "Antigravity", State = "ok", Note = "桌面桥接在线" },
            new() { Key = "codex", Name = "Codex", State = "ok", Note = "本机项目与无项目会话" },
            new() { Key = "echo", Name = "Studio Lab", State = "offline", Note = "等待本机适配器重新连接" }
        ],
        Rows = [
            new() { Id = "0ac018fe-2837-45e7-8289-c0b1eaabe366", Title = "移动端消息同步与离线重连", Project = "Pocket Studio",
                Source = "codex", Status = "external", Model = "GPT-5", Updated = Now - 12, Started = Now - 722, Hooked = true,
                Delivered = Now - 150, Folder = Environment.GetFolderPath(Environment.SpecialFolder.Windows), Who = "上次回复",
                Preview = "已恢复跨设备的会话同步。正在检查网络切换后，手机是否会重复提交同一条消息。" },
            new() { Id = "second", Title = "整理画面导出和预览流程", Project = "剪辑工具", Source = "agy",
                Status = "running", Updated = Now - 127, Approvals = 1, Steps = 9, Who = "上次回复", Preview = "请核对导出目录的写入操作。" },
            new() { Id = "third", Title = "修复窄屏导航栏的文字溢出", Project = "Pocket Studio", Source = "agy",
                Status = "idle", Updated = Now - 320 },
            new() { Id = "fourth", Title = "快速检查资源文件", Project = "素材工作区", Source = "echo",
                Status = "offline", Updated = Now - 990 },
            new() { Id = "fifth", Title = "周报草稿与数据检查", Project = "无项目", Source = "codex", Status = "idle", Updated = Now - 1280 },
            new() { Id = "sixth", Title = "排查 Windows 构建问题", Project = "桌面应用", Source = "codex",
                Status = "idle", Updated = Now - 9450 },
            new() { Id = "seventh", Title = "验证多项目切换时的权限边界 / 非常长的标题应该自动省略，不能覆盖状态和标签",
                Project = "多端协作", Source = "agy", Status = "idle", Updated = Now - 87000 }
        ]
    };

    private static void Check(bool condition, string hint)
    {
        if (!condition) throw new InvalidOperationException(hint);
    }
    private static void Click(Button b) => b.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));

    [STAThread]
    private static void Main(string[] args)
    {
        string scratch = Directory.CreateTempSubdirectory("pocket-board-").FullName;
        Environment.SetEnvironmentVariable("AGYPOCKET_DATA_DIR", scratch);
        Environment.SetEnvironmentVariable("CODEX_HOME", Path.Combine(scratch, "codex"));
        if (args.Length > 0 && args[0] == "--flow")
        {
            Flow.Run(scratch, args.Length > 1 ? args[1] : null);
            return;
        }
        var app = new App();
        app.InitializeComponent();
        var window = new MainWindow();
        try
        {
            var board = window.WorkPage;
            var frame = window.Frame;
            var data = Example();
            typeof(MainWindow).GetMethod("SetBusy", BindingFlags.NonPublic | BindingFlags.Instance)!.Invoke(window, [false]);
            window.HomePage.Visibility = Visibility.Collapsed;
            board.Visibility = Visibility.Visible;
            window.WorkTab.SetResourceReference(Control.BackgroundProperty, "Soft");
            window.WorkTab.SetResourceReference(Control.ForegroundProperty, "Accent");
            window.HomeTab.ClearValue(Control.BackgroundProperty);
            window.HomeTab.SetResourceReference(Control.ForegroundProperty, "Muted");
            window.Feedback.Text = "Ctrl+F 搜索    ·    Enter 打开    ·    Ctrl+D 固定    ·    F5 刷新";
            board.Update(data, "");
            void Layout(string filename, int width, int height)
            {
                frame.Measure(new Size(width, height));
                frame.Arrange(new Rect(0, 0, width, height));
                frame.UpdateLayout();
                frame.Measure(new Size(width, height));
                frame.Arrange(new Rect(0, 0, width, height));
                frame.UpdateLayout();
                Check(frame.ActualWidth <= width && frame.ActualHeight <= height, "unexpected overflow");
                Check(board.Tasks.ActualWidth > 300 && board.Tasks.ActualHeight > 180, "empty list viewport");
                Check(board.Tasks.ItemContainerGenerator.ContainerFromIndex(0) is ListBoxItem first &&
                      first.ActualWidth <= board.Tasks.ActualWidth - SystemParameters.VerticalScrollBarWidth,
                      "status column clipped after resize");
                Check(board.OpenPrimary.ActualWidth > 165 && board.CopySummary.ActualWidth > 90, "clipped actions");
                Check(board.OpenPrimary.IsEnabled, "actions not available");
                Check(window.WebSurface.Content == null, "loading the native board must not start a web view");
                Check(window.PairImage.Source == null, "no pairing data in captures");
                if (args.Length != 1) return;
                var bmp = new RenderTargetBitmap(width, height, 96, 96, PixelFormats.Pbgra32);
                bmp.Render(frame);
                var png = new PngBitmapEncoder();
                png.Frames.Add(BitmapFrame.Create(bmp));
                Directory.CreateDirectory(args[0]);
                using var file = File.Create(Path.Combine(args[0], filename + ".png"));
                png.Save(file);
            }
            Check(board.Tasks.Items.Count == 7 && board.Selected?.Id == "second", "action-first sorting");
            board.Tasks.SelectedIndex = 1;
            Check(board.Selected?.Hooked == true, "hook binding");
            Click(board.PinButton);
            Check(board.Selected?.Pinned == true && BoardPins.Has(BoardPins.Load(), board.Selected.Key), "local pin");
            Check(!File.ReadAllText(Path.Combine(scratch, "desktop-pins.json")).Contains("Studio"), "no title persisted");
            Layout("desktop-board", 1080, 728);
            Layout("desktop-board-small", 868, 608);
            foreach (RadioButton tile in window.ThemeTiles.Children)
                if (tile.Tag as string == "mint") tile.IsChecked = true;
            Layout("desktop-board-mint", 1080, 728);
            foreach (RadioButton tile in window.ThemeTiles.Children)
                if (tile.Tag as string == "light") tile.IsChecked = true;
            Click(board.ProjectButton);
            Check(board.Tasks.Items.Count == 1 && board.Selected?.Source == "codex", "same project label across agents");
            Click(board.ProjectButton);
            Click((Button)board.Scopes.Children[2]);
            Check(board.Tasks.Items.Count == 1 && board.Selected?.Approvals == 1, "pending approvals");
            Layout("desktop-board-light", 990, 676);
            Click((Button)board.Scopes.Children[1]);
            Check(board.Tasks.Items.Count == 2, "running filter");
            Click((Button)board.Scopes.Children[3]);
            Check(board.Tasks.Items.Count == 1 && board.Selected?.Pinned == true, "pinned filter");
            Click(board.PinButton);
            Check(board.Tasks.Items.Count == 0 && board.Inspector.Visibility == Visibility.Collapsed, "empty state");
            Click(board.ResetFilters);
            board.Search.Text = "构建问题";
            Check(board.Tasks.Items.Count == 1 && board.Selected?.Id == "sixth", "search");
            board.Search.Clear();
            board.Update(data with { Rows = data.Rows.Reverse().ToArray() }, "");
            Check(board.Selected?.Id == "sixth", "retain selection across refresh");
            Click((Button)board.Sources.Children[2]);
            Check(board.Tasks.Items.Count == 1 && board.Selected?.Source == "echo", "custom agent");
            Check(!TaskBoard.SafeFolder(@"\\not-a-host\share") && !TaskBoard.SafeFolder(@"C:\Windows\..\bin")
                && !TaskBoard.SafeFolder(@"C:\Windows\system.ini") && !TaskBoard.SafeFolder("https://example.invalid"),
                "folder guards");
            Console.WriteLine("PASS WPF native layout, 3 palettes, search, source/project filters, pinning, approvals, keyboard target, folder guards, no web startup");
        }
        finally
        {
            (typeof(MainWindow).GetField("tray", BindingFlags.NonPublic | BindingFlags.Instance)?.GetValue(window) as IDisposable)?.Dispose();
            app.Shutdown();
        }
    }
}
