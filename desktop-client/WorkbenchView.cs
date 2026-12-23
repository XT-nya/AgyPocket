using System;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.Wpf;

namespace AgyPocket.Desktop;

public partial class WorkbenchView : UserControl, IDisposable
{
    private WebView2? _browser;
    private CancellationTokenSource? _session;
    private Task _opening = Task.CompletedTask;
    private int _port;
    private string? _externalLink;
    private bool _disposed;
    private string _theme = "dark";
    private int _themeRevision;
    private CoreWebView2? _loaded;

    public event Action<string>? ThemeChanged;

    private System.Drawing.Color CanvasColor => TryFindResource("Canvas") is System.Windows.Media.SolidColorBrush brush
        ? System.Drawing.Color.FromArgb(brush.Color.R, brush.Color.G, brush.Color.B)
        : System.Drawing.Color.FromArgb(9, 11, 16);

    public void SetTheme(string choice)
    {
        Dispatcher.VerifyAccess();
        if (_disposed || choice is not ("dark" or "mint" or "light" or "light dark")) return;
        if (_browser != null) _browser.DefaultBackgroundColor = CanvasColor;
        if (_theme == choice) return;
        _theme = choice;
        _themeRevision++;
        if (_loaded is { } core) _ = ApplyThemeAsync(core);
    }

    private async Task ApplyThemeAsync(CoreWebView2 core)
    {
        // Only the four literals from SetTheme can be interpolated here.
        try
        {
            if (core != _loaded || core.Source != $"http://127.0.0.1:{_port}/") return;
            await core.ExecuteScriptAsync($$"""
                if (window === top && location.href === 'http://127.0.0.1:{{_port}}/') {
                    window.dispatchEvent(new CustomEvent('agypocket-native-theme', { detail: '{{_theme}}' }));
                }
                """);
        }
        catch (Exception ex) when (ex is InvalidOperationException or System.Runtime.InteropServices.COMException)
        { /* The view may have been closed or replaced during navigation. */ }
    }

    private async Task ReadThemeAsync(CoreWebView2 core)
    {
        // Read the current attribute, ignoring any page-supplied payload.
        // Drop results from an obsolete view or a newer native selection.
        int revision = ++_themeRevision;
        await System.Windows.Threading.Dispatcher.Yield();
        if (core != _loaded || revision != _themeRevision) return;
        string json;
        try
        {
            if (core.Source != $"http://127.0.0.1:{_port}/") return;
            json = await core.ExecuteScriptAsync("document.documentElement.dataset.theme");
        }
        catch (Exception ex) when (ex is InvalidOperationException or System.Runtime.InteropServices.COMException)
        { return; }
        var choice = json switch
        {
            "\"dark\"" => "dark", "\"mint\"" => "mint", "\"light\"" => "light",
            "\"system\"" => "light dark", _ => null
        };
        if (choice == null || choice == _theme || core != _loaded || revision != _themeRevision) return;
        _theme = choice;
        ThemeChanged?.Invoke(choice);
    }

    // The host can request a fresh one-use desktop ticket. Never save one for retry.
    public Func<Task>? RetryAsync { get; set; }

    // This message can only select an existing session in our private local
    // preview. It cannot submit text, approve, open URLs or issue native commands.
    internal async Task<bool> SelectSessionAsync(string source, string id)
    {
        if (_loaded is not { } core || _disposed) return false;
        string payload = System.Text.Json.JsonSerializer.Serialize(new { source, id });
        try
        {
            for (int attempt = 0; attempt < 36; attempt++)
            {
                if (_loaded != core || core.Source != $"http://127.0.0.1:{_port}/" || !IsVisible) return false;
                var result = await core.ExecuteScriptAsync($$"""
                    window === top && location.href === 'http://127.0.0.1:{{_port}}/' &&
                    !window.dispatchEvent(new CustomEvent('agypocket-select-session', { cancelable: true, detail: {{payload}} }))
                    """);
                if (result == "true") return true;
                await Task.Delay(120);
            }
        }
        catch (Exception ex) when (ex is InvalidOperationException or System.Runtime.InteropServices.COMException) { }
        return false;
    }

    public WorkbenchView() => InitializeComponent();

    public Task OpenAsync(int port, string pairPath)
    {
        Dispatcher.VerifyAccess();
        ObjectDisposedException.ThrowIf(_disposed, this);
        // A tab change or a second click must preserve the React tree and unsent input.
        if (_session != null && port == _port) return _opening;
        Reset();
        _port = port;
        _session = new CancellationTokenSource();
        _opening = ConnectAsync(port, pairPath, _session.Token);
        return _opening;
    }

    private async Task ConnectAsync(int port, string path, CancellationToken cancellation)
    {
        ShowStatus("正在连接本机服务…", busy: true);
        try
        {
            if (port is < 1 or > 65535) throw new InvalidDataException();
            var origin = new Uri($"http://127.0.0.1:{port}/");
            var view = new WebView2
            {
                Visibility = Visibility.Hidden,
                AllowExternalDrop = false,
                DefaultBackgroundColor = CanvasColor,
                CreationProperties = new CoreWebView2CreationProperties
                {
                    UserDataFolder = Path.Combine(HostClient.Profile, "WebView2"),
                    AdditionalBrowserArguments = "--no-proxy-server",
                    IsInPrivateModeEnabled = true
                }
            };
            _browser = view;
            Surface.Children.Add(view);
            await view.EnsureCoreWebView2Async().WaitAsync(TimeSpan.FromSeconds(20), cancellation);
            cancellation.ThrowIfCancellationRequested();
            var core = view.CoreWebView2;
            if (!core.Profile.IsInPrivateModeEnabled) throw new InvalidOperationException();
            ConfigureBrowser(core, origin);
            // Avoid Edge speculatively connecting on a normal off-origin anchor
            // click. The native popup and navigation guards enforce the boundary.
            // Seed the private profile before the page's own first-paint script.
            // Later reloads use the current selection saved by the page.
            var initial = _theme;
            await core.AddScriptToExecuteOnDocumentCreatedAsync($$"""
                if (window === top && location.href === '{{origin.AbsoluteUri}}') {
                    try {
                        if (!sessionStorage.getItem('agypocket-theme-seeded')) {
                            localStorage.setItem('agypocket-color-scheme', '{{initial}}');
                            sessionStorage.setItem('agypocket-theme-seeded', '1');
                        }
                    } catch {}
                    new MutationObserver(changes => {
                        if (changes.some(c => c.target === document.documentElement)) {
                            window.chrome.webview.postMessage('agypocket:theme-changed');
                        }
                    }).observe(document, { subtree: true, attributes: true, attributeFilter: ['data-theme'] });
                }
                document.addEventListener('click', event => {
                    const anchor = event.target.closest?.('a[href]');
                    if (anchor && anchor.origin !== location.origin) {
                        anchor.target = '_blank';
                        anchor.rel = 'noopener noreferrer';
                    }
                }, true);
                """).WaitAsync(TimeSpan.FromSeconds(5), cancellation);
            cancellation.ThrowIfCancellationRequested();
            if (!string.IsNullOrEmpty(path)) await SignInAsync(core, origin, path, cancellation);
            cancellation.ThrowIfCancellationRequested();
            var loaded = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            void OnLoaded(object? sender, CoreWebView2NavigationCompletedEventArgs e) =>
                loaded.TrySetResult(e.IsSuccess && e.HttpStatusCode is >= 200 and < 300);
            core.NavigationCompleted += OnLoaded;
            core.Navigate(origin.AbsoluteUri);
            bool success = await loaded.Task.WaitAsync(TimeSpan.FromSeconds(15), cancellation);
            cancellation.ThrowIfCancellationRequested();
            core.NavigationCompleted -= OnLoaded;
            if (!success) throw new HttpRequestException();
            _loaded = core;
            if (initial != _theme) await ApplyThemeAsync(core);
            cancellation.ThrowIfCancellationRequested();
            StatusPanel.Visibility = Visibility.Collapsed;
            Progress.Visibility = Visibility.Collapsed;
            view.Visibility = Visibility.Visible;
        }
        catch (Exception ex)
        {
            // Never surface exception details: a failed HTTP request can include its ticket.
            if (!cancellation.IsCancellationRequested) Fail(ex switch
            {
                WebView2RuntimeNotFoundException => "请安装 Microsoft Edge WebView2 运行时，再重新连接。",
                InvalidDataException => "本机登录凭据不可用。重新连接可获取新的凭据。",
                TimeoutException or TaskCanceledException => "连接本机服务超时，请稍后重试。",
                HttpRequestException => "暂时无法访问本机服务，请检查服务是否已启动。",
                _ => "无法打开工作台，请重试。如果问题持续，请检查 WebView2 运行时。"
            });
        }
    }

    private static async Task SignInAsync(CoreWebView2 core, Uri origin, string path, CancellationToken cancellation)
    {
        // Exchange the ticket outside the browser so it never reaches history,
        // the address/status UI, a service worker or a Referer header.
        if (!Regex.IsMatch(path, @"\A/pair\?t=desktop-[A-Za-z0-9_-]{1,256}\z"))
            throw new InvalidDataException();
        var cookies = new CookieContainer();
        using var client = new HttpClient(new HttpClientHandler
        {
            UseProxy = false, AllowAutoRedirect = false, CookieContainer = cookies
        }) { Timeout = TimeSpan.FromSeconds(8) };
        using var response = await client.GetAsync(new Uri(origin, path),
            HttpCompletionOption.ResponseHeadersRead, cancellation);
        cancellation.ThrowIfCancellationRequested();
        if (response.StatusCode != HttpStatusCode.Found || response.Headers.Location?.OriginalString != "/")
            throw new InvalidDataException();
        var received = cookies.GetCookies(origin);
        foreach (string name in new[] { "agypocket_session", "agypocket_csrf" })
        {
            var value = received[name]?.Value;
            if (string.IsNullOrEmpty(value)) throw new InvalidDataException();
            var cookie = core.CookieManager.CreateCookie(name, value, origin.Host, "/");
            cookie.IsHttpOnly = name == "agypocket_session";
            cookie.SameSite = CoreWebView2CookieSameSiteKind.Lax;
            core.CookieManager.AddOrUpdateCookie(cookie);
        }
    }

    private void ConfigureBrowser(CoreWebView2 core, Uri origin)
    {
        var settings = core.Settings;
        // desktop_host supplies a loopback-only CSP for this client. WebSocket
        // handshakes are not intercepted by WebResourceRequested.
        settings.UserAgent += " AgyPocketDesktop/1.0";
        settings.AreDevToolsEnabled = false;
        settings.AreDefaultContextMenusEnabled = false;
        settings.AreBrowserAcceleratorKeysEnabled = false;
        settings.AreDefaultScriptDialogsEnabled = false;
        settings.AreHostObjectsAllowed = false;
        // Only the local top-level page can signal a theme change. No native
        // objects, arbitrary commands, URLs or file paths are exposed.
        settings.IsWebMessageEnabled = true;
        core.WebMessageReceived += (_, e) =>
        {
            if (_loaded == core && e.Source == origin.AbsoluteUri &&
                e.WebMessageAsJson == "\"agypocket:theme-changed\"") _ = ReadThemeAsync(core);
        };
        settings.IsBuiltInErrorPageEnabled = false;
        settings.IsGeneralAutofillEnabled = false;
        settings.IsPasswordAutosaveEnabled = false;
        settings.IsStatusBarEnabled = false;
        settings.IsSwipeNavigationEnabled = false;
        core.PermissionRequested += (_, e) =>
        {
            e.State = CoreWebView2PermissionState.Deny;
            e.SavesInProfile = false;
        };
        core.FrameNavigationStarting += (_, e) => e.Cancel = true;
        core.LaunchingExternalUriScheme += (_, e) => e.Cancel = true;
        core.NavigationStarting += (_, e) =>
        {
            if (Uri.TryCreate(e.Uri, UriKind.Absolute, out var url) && url == origin && url.UserInfo == "") return;
            e.Cancel = true;
            if (e.IsUserInitiated) BlockLink(e.Uri);
        };
        core.NewWindowRequested += (_, e) =>
        {
            e.Handled = true;
            if (e.IsUserInitiated) BlockLink(e.Uri);
        };
        // Cookies are scoped by host, not port. Also filter subresources and workers.
        bool Local(Uri url) => url.Host == origin.Host && url.Port == origin.Port && url.UserInfo == "";
        core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All,
            CoreWebView2WebResourceRequestSourceKinds.All);
        core.WebResourceRequested += (_, e) =>
        {
            if (Uri.TryCreate(e.Request.Uri, UriKind.Absolute, out var url) &&
                (url.Scheme is "blob" or "data" || (url.Scheme is "http" or "ws" && Local(url)))) return;
            e.Response = core.Environment.CreateWebResourceResponse(null, 403, "Forbidden", "");
        };
        core.DownloadStarting += (_, e) =>
        {
            e.Cancel = !(Uri.TryCreate(e.DownloadOperation.Uri, UriKind.Absolute, out var url)
                && url.Scheme == "http" && Local(url) && url.AbsolutePath == "/api/media");
        };
        var session = _session;
        core.ProcessFailed += (_, e) =>
        {
            if (e.ProcessFailedKind is CoreWebView2ProcessFailedKind.BrowserProcessExited
                or CoreWebView2ProcessFailedKind.RenderProcessExited)
                Dispatcher.InvokeAsync(() =>
                {
                    if (session == _session) Fail("工作台意外关闭，请重新连接。");
                });
        };
    }

    private void BlockLink(string target)
    {
        _externalLink = null;
        NoticeText.Text = "为保护本机连接，工作台已阻止打开该链接。";
        if (Uri.TryCreate(target, UriKind.Absolute, out var uri) && uri.Scheme is "https" or "http"
            && !uri.IsLoopback && uri.UserInfo == "")
        {
            _externalLink = uri.AbsoluteUri;
            NoticeText.Text = $"外部链接 • {uri.IdnHost}　可复制到浏览器中查看";
        }
        CopyButton.Visibility = _externalLink == null ? Visibility.Collapsed : Visibility.Visible;
        LinkNotice.Visibility = Visibility.Visible;
    }

    private void CopyLink(object sender, RoutedEventArgs e)
    {
        if (_externalLink == null) return;
        try
        {
            Clipboard.SetText(_externalLink);
            CloseNotice();
        }
        catch (System.Runtime.InteropServices.ExternalException)
        {
            NoticeText.Text = "剪贴板暂时不可用，请重试。";
        }
    }

    private void CloseNotice(object? sender = null, RoutedEventArgs? e = null)
    {
        _externalLink = null;
        LinkNotice.Visibility = Visibility.Collapsed;
    }

    private async void Retry(object sender, RoutedEventArgs e)
    {
        RetryButton.Visibility = Visibility.Collapsed;
        try
        {
            if (RetryAsync is { } retry) await retry();
            else await OpenAsync(_port, "");
        }
        catch
        {
            if (!_disposed && _port != 0 && _session == null)
                ShowStatus("无法获取本机登录凭据，请检查服务后重试。", retry: true);
        }
        finally
        {
            if (!_disposed && _port != 0 && _session == null)
                RetryButton.Visibility = Visibility.Visible;
        }
    }

    private void ShowStatus(string detail, bool busy = false, bool retry = false)
    {
        StatusPanel.Visibility = Visibility.Visible;
        Detail.Text = detail;
        Progress.Visibility = busy ? Visibility.Visible : Visibility.Collapsed;
        RetryButton.Visibility = retry ? Visibility.Visible : Visibility.Collapsed;
    }

    private void Fail(string message)
    {
        int port = _port;
        Reset();
        _port = port;
        ShowStatus(message, retry: true);
    }

    public void Reset()
    {
        Dispatcher.VerifyAccess();
        _port = 0;
        _loaded = null;
        _session?.Cancel();
        _session?.Dispose();
        _session = null;
        _opening = Task.CompletedTask;
        if (_browser is { } view)
        {
            _browser = null;
            Surface.Children.Remove(view);
            view.Dispose();
        }
        CloseNotice();
        ShowStatus("启动本机服务后即可使用工作台。");
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        ThemeChanged = null;
        RetryAsync = null;
        Reset();
        GC.SuppressFinalize(this);
    }
}
