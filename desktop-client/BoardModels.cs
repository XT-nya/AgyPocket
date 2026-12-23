using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace AgyPocket.Desktop;

internal sealed record BoardData
{
    public BoardSource[] Sources { get; init; } = [];
    public BoardRow[] Rows { get; init; } = [];
    public long Stamp { get; init; }
}

internal sealed record BoardSource
{
    public string Key { get; init; } = "";
    public string Name { get; init; } = "";
    public string State { get; init; } = "";
    public string Note { get; init; } = "";
}

internal sealed record BoardRow
{
    public string Id { get; init; } = "";
    public string Source { get; init; } = "";
    public string Title { get; init; } = "";
    public string Project { get; init; } = "";
    public string ProjectId { get; init; } = "";
    public string ProjectKey => ProjectId != "" ? "id/" + ProjectId : Folder != "" && Source == "agy" ? "folder/" + Folder : "name/" + Project;
    public string Folder { get; init; } = "";
    public string Model { get; init; } = "";
    public string Preview { get; init; } = "";
    public string Who { get; init; } = "";
    public string Status { get; init; } = "";
    public long Started { get; init; }
    public long Updated { get; init; }
    public long Delivered { get; init; }
    public long Steps { get; init; }
    public int Approvals { get; init; }
    public int Questions { get; init; }
    public int Queued { get; init; }
    public int Pending { get; init; }
    public bool Hooked { get; init; }
    public bool Pinned { get; init; }
    public string SourceName { get; init; } = "";
    public string Age { get; init; } = "";
    public string Key => Source + "/" + Id;
    public bool Running => Status is "running" or "external";
    public bool Attention => Approvals > 0 || Questions > 0 || Queued > 0 || Pending > 0 || Status is "error" or "paused" or "unknown";
    public string Icon => Source switch { "agy" => "\uE7C1", "codex" => "\uE756", _ => "\uE774" };
    public string Caption => SourceName + "   ·   " + Project;
    public string StateText => Status switch {
        "running" => "运行中", "external" => "桌面运行中", "paused" => "已暂停", "error" => "出错",
        "unknown" => "待核实", "offline" => "离线", _ => "空闲"
    };
    public string Badge => Approvals > 0 ? $"待审批 {Approvals}" : Questions > 0 ? $"待回答 {Questions}" :
        Pending > 0 ? $"待接收 {Pending}" : Queued > 0 ? $"排队 {Queued}" : StateText;
    public string Tone => Status == "error" ? "Danger" : Attention ? "Warning" : Running ? "Accent" : "Muted";
    public string OpenText => Source == "codex" ? "打开 Codex 原会话" : "查看完整会话";
    public string Cue => Approvals > 0 ? "有操作等待确认，请核对内容和权限。" :
        Questions > 0 ? "有问题等待回答，打开会话查看选项。" :
        Pending > 0 ? "手机消息正在等待当前任务接收。" :
        Queued > 0 ? "有消息将在下一轮开始时发出。" :
        Status == "paused" ? "任务已暂停，打开会话确认后再继续。" :
        Status == "unknown" ? "暂时无法确认最新进度，可刷新或打开原会话核对。" :
        Status == "error" ? "任务遇到错误，请在原会话检查原因。" : "";
    public string Transfer => Source == "codex"
        ? (Status == "external" ? Hooked ? "桌面插件已连接本轮" : "本轮未确认插件连接" :
           Status == "running" ? "网关正在执行本轮" : "无活动回合")
        : Source == "agy" ? Steps > 0 ? $"已记录 {Steps} 步" : "本地会话" :
          Status == "offline" ? "等待适配器连接" : "适配器已连接";
    public static string Local(long value) => value <= 0 ? "暂无记录" :
        DateTimeOffset.FromUnixTimeSeconds(value).ToLocalTime().ToString("MM/dd  HH:mm", CultureInfo.InvariantCulture);
    public static string Relative(long value, long now)
    {
        if (value <= 0) return "—";
        long seconds = Math.Max(0, now - value);
        return seconds switch { < 60 => "刚刚", < 3600 => $"{seconds / 60} 分钟前",
            < 86400 => $"{seconds / 3600} 小时前", < 604800 => $"{seconds / 86400} 天前",
            _ => DateTimeOffset.FromUnixTimeSeconds(value).ToLocalTime().ToString("MM/dd", CultureInfo.InvariantCulture) };
    }
    public string Summary => string.Join(Environment.NewLine, new[] {
        Title, Caption, $"{StateText}   ·   {Local(Updated)}", Cue, Preview.Length > 0 ? Who + "  " + Preview : "",
        Source == "codex" && Guid.TryParse(Id, out var id) ? "codex://threads/" + id.ToString("D") : ""
    }.Where(s => !string.IsNullOrWhiteSpace(s)));
}

internal static class BoardPins
{
    // Bookmarks are local to the profile. No titles, paths or chat content on disk.
    private static string Target => Path.Combine(HostClient.Profile, "desktop-pins.json");
    private static string Hash(string key) => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(key)));
    internal static bool Has(HashSet<string> pins, string key) => pins.Contains(Hash(key));
    internal static HashSet<string> Load()
    {
        try
        {
            if (new FileInfo(Target) is { Exists: true, Length: <= 262144 })
                return (JsonSerializer.Deserialize<string[]>(File.ReadAllText(Target)) ?? [])
                    .Where(v => v is { Length: 64 } && v.All(Uri.IsHexDigit)).ToHashSet(StringComparer.Ordinal);
        }
        catch (Exception e) when (e is IOException or JsonException or UnauthorizedAccessException) { }
        return new HashSet<string>(StringComparer.Ordinal);
    }

    internal static void Toggle(HashSet<string> pins, string key)
    {
        var next = new HashSet<string>(pins);
        string value = Hash(key);
        if (!next.Remove(value)) next.Add(value);
        Directory.CreateDirectory(HostClient.Profile);
        string pending = Target + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllText(pending, JsonSerializer.Serialize(next.OrderBy(p => p)));
            File.Move(pending, Target, overwrite: true);
            pins.Clear();
            pins.UnionWith(next);
        }
        finally { if (File.Exists(pending)) File.Delete(pending); }
    }
}
