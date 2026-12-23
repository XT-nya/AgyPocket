using System;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using AgyPocket.Desktop;
using Microsoft.Web.WebView2.Wpf;

// Exercise the actual private pipe and WebView2 with a disposable, loopback-only
// profile. The app window is invisible and never requests activation.
internal static class Flow
{
    private const BindingFlags Private = BindingFlags.Instance | BindingFlags.NonPublic;
    private static void Invoke(Button b) => b.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
    private static async Task Wait(Func<bool> done, string label)
    {
        for (int i = 0; i < 250; ++i)
        {
            if (done()) { Console.WriteLine("PASS " + label); return; }
            await Task.Delay(80);
        }
        throw new TimeoutException(label);
    }

    public static void Run(string dir, string? output)
    {
        Environment.SetEnvironmentVariable("AGYPOCKET_RUNTIME_DIR", Path.Combine(dir, "runtime"));
        Environment.SetEnvironmentVariable("USERPROFILE", dir);
        Environment.SetEnvironmentVariable("HOME", dir);
        var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        int port = ((IPEndPoint)listener.LocalEndpoint).Port;
        listener.Stop();
        File.WriteAllText(Path.Combine(dir, "settings.json"), JsonSerializer.Serialize(new {
            device_name = "Studio", prevent_sleep = false, codex_enabled = false, port,
            external_public_url = "http://127.0.0.1:" + port
        }));
        File.WriteAllText(Path.Combine(dir, "sessions.json"), JsonSerializer.Serialize(new[] {
            new { id = "ff110077aabb", title = "Fixture One", updated_at = 100 },
            new { id = "ff220088aacc", title = "Fixture Two", updated_at = 90 }
        }));
        var app = new App();
        app.InitializeComponent();
        var win = new MainWindow {
            WindowStartupLocation = WindowStartupLocation.Manual, Left = -6000, Top = -5000,
            ShowActivated = false, ShowInTaskbar = false, Opacity = 0
        };
        void Capture(string name)
        {
            if (output == null || win.PairImage.Source != null) return;
            var frame = win.Frame;
            frame.UpdateLayout();
            var bitmap = new RenderTargetBitmap((int)frame.ActualWidth, (int)frame.ActualHeight, 96, 96, PixelFormats.Pbgra32);
            bitmap.Render(frame);
            var png = new PngBitmapEncoder();
            png.Frames.Add(BitmapFrame.Create(bitmap));
            using var stream = File.Create(Path.Combine(output, name + ".png"));
            png.Save(stream);
        }
        var host = (HostClient)typeof(MainWindow).GetField("host", Private)!.GetValue(win)!;
        int result = 1;
        app.MainWindow = win;
        win.Show();
        app.Dispatcher.BeginInvoke(DispatcherPriority.ApplicationIdle, new Action(async () => {
            try
            {
                await Wait(() => win.SettingsPage.IsVisible && win.SaveButton.IsEnabled, "isolated first launch");
                if (win.LinkStdio.IsChecked != true || win.FollowDesktop.IsEnabled ||
                    win.FollowDesktop.IsChecked == true) throw new Exception("initial link permissions");
                win.LinkDirect.IsChecked = true;
                await Wait(() => win.FollowDesktop.IsEnabled, "desktop opt-in selectable");
                win.Frame.UpdateLayout();
                Capture("windows-themes");
                win.FollowDesktop.IsChecked = true;
                win.LinkStdio.IsChecked = true;
                await Wait(() => !win.FollowDesktop.IsEnabled, "independent mode disables elevated permissions");
                win.NewPassword.Password = win.RepeatPassword.Password = Guid.NewGuid().ToString("N");
                Invoke(win.SaveButton);
                await Wait(() => win.Headline.Text == "服务运行中" && win.HomePage.IsVisible && win.WorkTab.IsEnabled, "local gateway");
                Capture("windows");
                if (win.FollowDesktop.IsChecked == true || win.LinkStdio.IsChecked != true)
                    throw new Exception("independent mode stored elevated permissions");
                Invoke(win.WorkTab);
                var board = win.WorkPage;
                await Wait(() => board.IsVisible && board.Tasks.Items.Count == 2 && board.RefreshBoard.IsEnabled, "native task board from desktop pipe");
                if (win.WebSurface.Content != null) throw new Exception("Unexpected WebView startup");
                board.Tasks.SelectedIndex = 1;
                if (board.Selected?.Title != "Fixture Two") throw new Exception("wrong selection");
                Invoke(board.OpenPrimary);
                await Wait(() => win.PreviewPage.IsVisible && win.WorkTab.IsEnabled, "on-demand preview");
                var view = win.WebSurface.Content as WorkbenchView ?? throw new Exception("missing preview");
                var web = (WebView2)typeof(WorkbenchView).GetField("_browser", Private)!.GetValue(view)!;
                async Task VisibleSession(string title)
                {
                    for (int i = 0; i < 75; i++)
                    {
                        var label = await web.CoreWebView2.ExecuteScriptAsync("document.querySelector('#workspace-chat button[aria-label^=\"打开会话列表\"]')?.getAttribute('aria-label')");
                        if (label.Contains(title)) { Console.WriteLine("PASS local preview selection " + title); return; }
                        await Task.Delay(90);
                    }
                    throw new Exception("unmatched preview " + title);
                }
                await VisibleSession("Fixture Two");
                var draft = await web.CoreWebView2.ExecuteScriptAsync("""
                    (() => {
                      const el = document.querySelector('#workspace-chat textarea');
                      if (!el) return false;
                      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(el, 'second draft');
                      el.dispatchEvent(new Event('input', { bubbles: true }));
                      return true;
                    })()
                    """);
                if (draft != "true") throw new Exception("missing test composer");
                Invoke(win.BackToBoard);
                await Wait(() => board.IsVisible && board.RefreshBoard.IsEnabled, "return to native board");
                board.Tasks.SelectedIndex = 0;
                Invoke(board.OpenPrimary);
                await Wait(() => win.PreviewPage.IsVisible && win.WorkTab.IsEnabled, "reuse preview");
                await VisibleSession("Fixture One");
                const string readDraft = "document.querySelector('#workspace-chat textarea')?.value";
                if (await web.CoreWebView2.ExecuteScriptAsync(readDraft) != "\"\"")
                    throw new Exception("draft leaked to other session");
                Invoke(win.BackToBoard);
                await Wait(() => board.IsVisible && board.RefreshBoard.IsEnabled, "return to task list");
                board.Tasks.SelectedIndex = 1;
                Invoke(board.OpenPrimary);
                await Wait(() => win.PreviewPage.IsVisible && win.WorkTab.IsEnabled, "restore first draft");
                await VisibleSession("Fixture Two");
                if (await web.CoreWebView2.ExecuteScriptAsync(readDraft) != "\"second draft\"")
                    throw new Exception("draft not retained");
                Console.WriteLine("PASS session-specific draft recovery");
                Invoke(win.AgentsTab);
                await Wait(() => win.AgentsPage.IsVisible && win.AgentsTab.IsEnabled, "desktop agent center");
                Capture("desktop-agent-center");
                var saved = await host.CallAsync(new { op = "agents_save", id = "", name = "Studio Demo", allowed = new[] { "steer" } });
                if (!saved.Ok || !saved.AgentPrompt.Contains("PROTOCOL.md") || !saved.AgentPrompt.Contains(saved.AgentId))
                    throw new Exception("prompt registration failed");
                Invoke(win.AgentsTab);
                await Wait(() => win.AgentRows.Children.Count == 1 && win.AgentsTab.IsEnabled, "private prompt enrollment");
                Invoke((Button)win.AgentRows.Children[0]);
                if (win.GrantSend.IsChecked != false || win.GrantSteer.IsChecked != true || win.GrantStop.IsChecked != false)
                    throw new Exception("wrong grants");
                Capture("desktop-agent-settings");
                var popup = win.CreateAgentDocument("接入提示词", "测试", saved.AgentPrompt, false);
                if (popup.TryFindResource("FieldFill") == null || popup.Content is not DockPanel doc ||
                    !doc.Children.OfType<TextBox>().Any(t => t.IsReadOnly && t.Text == saved.AgentPrompt))
                    throw new Exception("prompt dialog");
                popup.Close();
                Console.WriteLine("PASS prompt dialog, no installation");
                if (File.Exists(Path.Combine(dir, "codex", "hooks.json"))) throw new Exception("unexpected hook");
                result = 0;
            }
            catch (Exception ex) { Console.Error.WriteLine(ex.GetType().Name + " " + ex.Message + " " + ex.StackTrace); }
            finally
            {
                ((DispatcherTimer)typeof(MainWindow).GetField("clock", Private)!.GetValue(win)!).Stop();
                (win.WebSurface.Content as IDisposable)?.Dispose();
                (typeof(MainWindow).GetField("tray", Private)!.GetValue(win) as IDisposable)?.Dispose();
                await host.DisposeAsync();
                app.Dispatcher.BeginInvokeShutdown(DispatcherPriority.Background);
            }
        }));
        Dispatcher.Run();
        Environment.ExitCode = result;
    }
}
