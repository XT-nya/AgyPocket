using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace AgyPocket.Desktop;

internal sealed class AgentInfo
{
    public string Id { get; set; } = "";
    public string Name { get; set; } = "";
    public bool Enabled { get; set; }
    public bool Online { get; set; }
    public string[] Allowed { get; set; } = [];
    public string[] Capabilities { get; set; } = [];
}

internal sealed class HookReview
{
    public bool Installed { get; set; }
    public bool? Trusted { get; set; }
    public string Digest { get; set; } = "";
    public string Command { get; set; } = "";
    public string Source { get; set; } = "";
    public string File { get; set; } = "";
}

internal sealed class Status
{
    public bool Ok { get; set; }
    public string Error { get; set; } = "";
    public bool Running { get; set; }
    public bool Ready { get; set; }
    public int Port { get; set; } = 18765;
    public string Device { get; set; } = "";
    public string Mode { get; set; } = "fixed";
    public string Tunnel { get; set; } = "external";
    public string Url { get; set; } = "";
    public string SuggestedUrl { get; set; } = "";
    public string TunnelStatus { get; set; } = "";
    public bool CodexEnabled { get; set; }
    public bool CodexReady { get; set; }
    public string CodexLink { get; set; } = "stdio";
    public bool AgyReady { get; set; }
    public int Clients { get; set; }
    public string QrPng { get; set; } = "";
    public long ExpiresAt { get; set; }
    public string PairPath { get; set; } = "";
    public AgentInfo[] Agents { get; set; } = [];
    public string AgentId { get; set; } = "";
    public string AgentPrompt { get; set; } = "";
    public HookReview? Hook { get; set; }
    public BoardData? Board { get; set; }
}

internal sealed class HostClient : IAsyncDisposable
{
    private readonly JsonSerializerOptions json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
    private readonly SemaphoreSlim pipe = new(1);
    private Process? proc;
    private bool disposed;

    internal static string Profile => Environment.GetEnvironmentVariable("AGYPOCKET_DATA_DIR") is {Length: > 0} value
        ? Path.GetFullPath(value) : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "AgyPocket", "profile");

    private static string FindBackend()
    {
        // Installed layouts have a sibling backend. Source builds run under bin/Debug/...
        var current = new DirectoryInfo(AppContext.BaseDirectory);
        for (int i = 0; i < 7 && current is not null; i++, current = current.Parent)
        {
            string folder = Path.Combine(current.FullName, "backend");
            if (File.Exists(Path.Combine(folder, "app", "desktop_host.py"))
                && File.Exists(Path.Combine(current.FullName, "frontend", "dist", "index.html"))
                && File.Exists(Path.Combine(folder, ".venv", "Scripts", "python.exe"))) return folder;
            if (i == 0 && !AppContext.BaseDirectory.Contains(@"\desktop-client\bin\", StringComparison.OrdinalIgnoreCase))
                break;
        }
        throw new FileNotFoundException();
    }

    private void Connect()
    {
        if (proc is {HasExited: false}) return;
        proc?.Dispose();
        proc = null;
        string backend = FindBackend();
        var utf8 = new UTF8Encoding(false);
        var options = new ProcessStartInfo(Path.Combine(backend, ".venv", "Scripts", "python.exe"))
        {
            WorkingDirectory = backend,
            CreateNoWindow = true, UseShellExecute = false,
            RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardInputEncoding = utf8, StandardOutputEncoding = utf8, StandardErrorEncoding = utf8
        };
        foreach (string arg in new[] { "-X", "utf8", "-u", "-m", "app.desktop_host" }) options.ArgumentList.Add(arg);
        foreach (string key in new[] { "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "AGY_INIT_PASS", "AGY_PATCH_JSON" })
            options.Environment.Remove(key);
        options.Environment["AGYPOCKET_DATA_DIR"] = Profile;
        options.Environment["AGYPOCKET_DESKTOP"] = "1";
        options.Environment["AGYPOCKET_INSTANCE_ID"] = Guid.NewGuid().ToString("N");
        proc = Process.Start(options) ?? throw new IOException();
        // Drain diagnostics without persisting sensitive subprocess output.
        _ = proc.StandardError.BaseStream.CopyToAsync(Stream.Null);
    }

    internal async Task<Status> CallAsync(object command)
    {
        await pipe.WaitAsync();
        try
        {
            ObjectDisposedException.ThrowIf(disposed, this);
            Connect();
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(65));
            string line = JsonSerializer.Serialize(command, json);
            await proc!.StandardInput.WriteLineAsync(line.AsMemory(), timeout.Token);
            await proc.StandardInput.FlushAsync(timeout.Token);
            var answer = await proc.StandardOutput.ReadLineAsync(timeout.Token);
            if (answer is null) throw new EndOfStreamException();
            return JsonSerializer.Deserialize<Status>(answer, json) ?? throw new InvalidDataException();
        }
        catch (FileNotFoundException)
        {
            return new Status { Error = "缺少程序文件，请重新运行桌面版构建脚本。" };
        }
        catch (Exception)
        {
            await DisconnectAsync();
            return new Status { Error = "本地服务连接中断，请重新启动服务。未自动重发操作。" };
        }
        finally { pipe.Release(); }
    }

    private async Task DisconnectAsync()
    {
        var child = proc;
        proc = null;
        if (child is null) return;
        try
        {
            try { child.StandardInput.Close(); } catch (IOException) { }
            using var limit = new CancellationTokenSource(TimeSpan.FromSeconds(15));
            try { await child.WaitForExitAsync(limit.Token); }
            catch (OperationCanceledException) { if (!child.HasExited) child.Kill(entireProcessTree: true); }
        }
        catch (InvalidOperationException) { }
        catch (System.ComponentModel.Win32Exception) { }
        finally { child.Dispose(); }
    }

    public async ValueTask DisposeAsync()
    {
        await pipe.WaitAsync();
        try { disposed = true; await DisconnectAsync(); }
        finally { pipe.Release(); }
    }
}
