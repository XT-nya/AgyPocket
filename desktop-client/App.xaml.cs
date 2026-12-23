using System;
using System.Threading;
using System.Windows;

namespace AgyPocket.Desktop;

public partial class App : Application
{
    private Mutex? single;
    private EventWaitHandle? wake;
    private RegisteredWaitHandle? listener;

    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        // An in-process host can supply its own isolated window before the
        // dispatcher starts. Never replace or activate a second window.
        if (MainWindow is not null) return;
        string key = @"Local\AgyPocket.Desktop." + Environment.UserName;
        // Tests run with their own data directory and must not focus the daily window.
        var data = Environment.GetEnvironmentVariable("AGYPOCKET_DATA_DIR");
        if (!string.IsNullOrWhiteSpace(data))
            key += "." + Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(data)))[..16];
        wake = new EventWaitHandle(false, EventResetMode.AutoReset, key + ".open");
        single = new Mutex(true, key, out var created);
        if (!created)
        {
            wake.Set();
            Shutdown();
            return;
        }
        var window = new MainWindow();
        MainWindow = window;
        listener = ThreadPool.RegisterWaitForSingleObject(wake, (_, _) =>
            Dispatcher.BeginInvoke(new Action(window.Restore)), null, Timeout.Infinite, false);
        window.Show();
    }

    protected override void OnExit(ExitEventArgs e)
    {
        listener?.Unregister(null);
        wake?.Dispose();
        single?.Dispose();
        base.OnExit(e);
    }
}
