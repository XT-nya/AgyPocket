using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Net.WebSockets;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.Json;

// Desktop starts this executable as its CLI. Only adapt its local app-server
// transport. Desktop owns the lifetime, arguments, config and first connection.
internal static class Program
{
    const string BinEnv = "AGYPOCKET_DESKTOP_BINARY";
    const string DirEnv = "AGYPOCKET_DIRECT_DIR";
    const int Limit = 64 * 1024 * 1024;

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int MessageBox(IntPtr window, string text, string title, uint flags);

    static int Notice(string text)
    {
        MessageBox(IntPtr.Zero, text, "AgyPocket · Codex", 0x40);
        return 1;
    }

    static ProcessStartInfo StartInfo(string file, params string[] args)
    {
        var info = new ProcessStartInfo(file) { UseShellExecute = false, CreateNoWindow = true };
        foreach (var arg in args) info.ArgumentList.Add(arg);
        return info;
    }

    static int Launch()
    {
        // Resolve the current Store installation every time. Do not pin a
        // particular build, edit the package, or set machine/user variables.
        var ps = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
        var query = StartInfo(ps, "-NoProfile", "-NonInteractive", "-Command",
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " +
            "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation");
        query.RedirectStandardOutput = true;
        query.StandardOutputEncoding = Encoding.UTF8;
        using var lookup = Process.Start(query)!;
        string root = lookup.StandardOutput.ReadToEnd().Trim();
        lookup.WaitForExit();
        if (lookup.ExitCode != 0 || !Path.IsPathFullyQualified(root))
            return Notice("没有找到已安装的 Codex，请从原入口打开。");
        var app = Path.Combine(root, "app");
        var desktop = new[] { "ChatGPT.exe", "Codex.exe" }.Select(n => Path.Combine(app, n)).FirstOrDefault(File.Exists);
        var bin = Path.Combine(app, "resources", "codex.exe");
        if (desktop == null || !File.Exists(bin))
            return Notice("当前桌面版本的目录结构已变化，请从原入口打开。");
        var dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                               "AgyPocket", "codex-direct");
        Directory.CreateDirectory(dir);
        foreach (var item in Process.GetProcessesByName(Path.GetFileNameWithoutExtension(desktop)))
        {
            using (item)
            {
                try
                {
                    if (!string.Equals(item.MainModule?.FileName, desktop, StringComparison.OrdinalIgnoreCase)) continue;
                }
                catch (Exception e) when (e is InvalidOperationException or System.ComponentModel.Win32Exception)
                { continue; }
                if (!File.Exists(Path.Combine(dir, "owner.json")))
                    return Notice("桌面应用已在运行，当前会话不会中断。请在方便时正常退出桌面应用，再由此入口打开。");
                break; // the single-instance application will focus its existing window
            }
        }
        var info = StartInfo(desktop);
        info.WorkingDirectory = app;
        info.Environment[BinEnv] = bin;
        info.Environment[DirEnv] = dir;
        info.Environment["CODEX_CLI_PATH"] = Environment.ProcessPath!;
        if (!string.IsNullOrEmpty(Environment.GetEnvironmentVariable("CODEX_APP_SERVER_WS_URL")))
            return Notice("已有自定义 Codex 服务地址，未覆盖它。请使用原入口。");
        Process.Start(info)!.Dispose();
        return 0;
    }

    static async Task<int> Main(string[] args)
    {
        bool launch = args is ["--launch"] || (args.Length == 0 && Environment.GetEnvironmentVariable(BinEnv) == null);
        try
        {
            if (launch) return Launch();
            var bin = Environment.GetEnvironmentVariable(BinEnv);
            var dir = Environment.GetEnvironmentVariable(DirEnv);
            if (bin == null || dir == null || !Path.IsPathFullyQualified(bin) || !Path.IsPathFullyQualified(dir))
                return 2;
            var info = StartInfo(bin, args);
            info.Environment.Remove(BinEnv);
            info.Environment.Remove(DirEnv);
            info.Environment.Remove("CODEX_CLI_PATH");
            int cmd = Array.IndexOf(args, "app-server");
            if (cmd < 0 || args.Any(a => a is "--startup-oauth" or "--startup-sign-out"
                or "--print-startup-config") || args.Skip(cmd + 1).Any(a => a is "daemon" or "proxy" or "generate-ts"
                or "generate-json-schema" or "help" or "--help" or "--stdio"
                || a.StartsWith("--listen") || a.StartsWith("--ws-")))
            {
                return await ForwardNative(info);
            }
            return await Serve(info, dir);
        }
        catch
        {
            // Never echo native args, RPC frames, headers or exception details.
            if (launch) return Notice("未能打开共享模式，原入口仍可用。");
            Console.Error.WriteLine("AgyPocket could not start the local Codex connection.");
            return 1;
        }
    }

    // WinExe has no console. A nested Process.Start without explicit redirection
    // can discard the native policy helper's stdout even when it exits with 0.
    // Forward bytes unchanged including OAuth requests, errors and policy replies.
    static async Task<int> ForwardNative(ProcessStartInfo info)
    {
        info.RedirectStandardInput = info.RedirectStandardOutput = info.RedirectStandardError = true;
        using var child = Process.Start(info)!;
        var stdout = child.StandardOutput.BaseStream.CopyToAsync(Console.OpenStandardOutput());
        var stderr = child.StandardError.BaseStream.CopyToAsync(Console.OpenStandardError());
        // Desktop can keep the pipe open until after the one-shot helper exits.
        // Do not wait for an EOF on the parent pipe to return its exit status.
        var stdin = child.StandardInput.BaseStream;
        _ = Task.Run(async () =>
        {
            try
            {
                using (stdin) await Console.OpenStandardInput().CopyToAsync(stdin);
            }
            catch (Exception ex) when (ex is IOException or ObjectDisposedException) { }
        });
        await Task.WhenAll(stdout, stderr, child.WaitForExitAsync());
        return child.ExitCode;
    }

    static async Task<int> Serve(ProcessStartInfo info, string dir)
    {
        var session = Guid.NewGuid().ToString("N");
        var file = Path.Combine(dir, session + ".token");
        var owner = Path.Combine(dir, "owner.json");
        var temp = Path.Combine(dir, session + ".tmp");
        var secret = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        var acl = new FileSecurity();
        acl.SetAccessRuleProtection(true, false);
        acl.AddAccessRule(new FileSystemAccessRule(WindowsIdentity.GetCurrent().User!,
            FileSystemRights.FullControl, AccessControlType.Allow));
        using (var stream = new FileInfo(file).Create(FileMode.CreateNew, FileSystemRights.FullControl,
                   FileShare.None, 4096, FileOptions.None, acl))
            stream.Write(Encoding.ASCII.GetBytes(secret));
        string? descriptor = null;
        Process? child = null;
        try
        {
            using var reservation = new TcpListener(IPAddress.Loopback, 0);
            reservation.Start();
            int port = ((IPEndPoint)reservation.LocalEndpoint).Port;
            var url = $"ws://127.0.0.1:{port}";
            foreach (var arg in new[] { "--listen", url, "--ws-auth", "capability-token", "--ws-token-file", file })
                info.ArgumentList.Add(arg);
            info.RedirectStandardInput = info.RedirectStandardOutput = true;
            reservation.Stop();
            child = Process.Start(info)!;
            _ = child.StandardOutput.BaseStream.CopyToAsync(Stream.Null);
            using var ws = await LocalSocket.Connect(child, port, secret);
            descriptor = JsonSerializer.Serialize(new { pid = child.Id, port, session });
            File.WriteAllText(temp, descriptor);
            File.Move(temp, owner, true);
            var uplink = Task.Run(() => ToServer(ws));
            var downlink = ToDesktop(ws);
            var exit = child.WaitForExitAsync();
            var finished = await Task.WhenAny(uplink, downlink, exit);
            await finished;
            if (finished == uplink && ws.State == WebSocketState.Open)
                await ws.CloseOutputAsync(WebSocketCloseStatus.NormalClosure, "", new CancellationTokenSource(1000).Token);
            return child.HasExited ? child.ExitCode : 0;
        }
        finally
        {
            if (child != null)
            {
                using (child)
                {
                    try { if (!child.HasExited) { child.StandardInput.Close(); if (!child.WaitForExit(1500)) child.Kill(); } }
                    catch (InvalidOperationException) { }
                }
            }
            File.Delete(file);
            File.Delete(temp);
            if (descriptor != null && File.Exists(owner) && File.ReadAllText(owner) == descriptor) File.Delete(owner);
        }
    }

    static async Task ToServer(ClientWebSocket ws)
    {
        using var input = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false, true));
        while (await input.ReadLineAsync() is string line)
        {
            if (line.Length == 0) continue;
            var bytes = Encoding.UTF8.GetBytes(line);
            if (bytes.Length > Limit) throw new InvalidDataException();
            await ws.SendAsync(bytes.AsMemory(), WebSocketMessageType.Text, true, CancellationToken.None);
        }
    }

    static async Task ToDesktop(ClientWebSocket ws)
    {
        using var output = Console.OpenStandardOutput();
        var buffer = new byte[65536];
        using var frame = new MemoryStream();
        while (true)
        {
            var part = await ws.ReceiveAsync(buffer.AsMemory(), CancellationToken.None);
            if (part.MessageType == WebSocketMessageType.Close) return;
            if (part.MessageType != WebSocketMessageType.Text || frame.Length + part.Count > Limit)
                throw new InvalidDataException();
            frame.Write(buffer, 0, part.Count);
            if (!part.EndOfMessage) continue;
            frame.WriteByte(10);
            await output.WriteAsync(frame.GetBuffer().AsMemory(0, (int)frame.Length));
            await output.FlushAsync();
            frame.SetLength(0);
        }
    }
}
