using System;
using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using Microsoft.Win32;

namespace AgyPocket.Desktop;

public partial class MainWindow
{
    private string themeChoice = "";
    private string? activePalette;
    private static string ThemeFile => Path.Combine(HostClient.Profile, "desktop-theme.txt");
    private static bool IsTheme(string value) => value is "dark" or "mint" or "light" or "light dark";

    // The four persisted values are shared with the web settings. Only the palette
    // is resolved at runtime, so switching the OS mode never overwrites "follow".
    private void InitializeTheme()
    {
        string choice = "dark";
        try
        {
            var file = new FileInfo(ThemeFile);
            if (file is { Exists: true, Length: <= 64 })
            {
                var saved = File.ReadAllText(file.FullName).Trim();
                if (IsTheme(saved)) choice = saved;
            }
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { }
        SelectTheme(choice, save: false);
        SourceInitialized += (_, _) => (PresentationSource.FromVisual(this) as HwndSource)?.AddHook(OnSystemTheme);
    }

    private IntPtr OnSystemTheme(IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        const int WM_SETTINGCHANGE = 0x001A;
        if (message == WM_SETTINGCHANGE && themeChoice == "light dark" && !quitting)
            Dispatcher.BeginInvoke(new Action(ApplyPalette));
        return IntPtr.Zero;
    }

    private static string SystemPalette()
    {
        try
        {
            return Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                "AppsUseLightTheme", 1) is 0 ? "dark" : "light";
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or System.Security.SecurityException)
        {
            return "dark";
        }
    }

    private void Theme_Checked(object sender, RoutedEventArgs e)
    {
        if (sender is RadioButton { Tag: string choice }) SelectTheme(choice);
    }

    private void SelectTheme(string choice, bool save = true)
    {
        if (choice == themeChoice || !IsTheme(choice) || quitting) return;
        themeChoice = choice;
        ApplyPalette();
        foreach (RadioButton tile in ThemeTiles.Children)
            if (Equals(tile.Tag, choice)) tile.IsChecked = true;
        work?.SetTheme(choice);
        if (!save) return;

        try
        {
            Directory.CreateDirectory(HostClient.Profile);
            var pending = ThemeFile + ".tmp";
            File.WriteAllText(pending, choice);
            File.Move(pending, ThemeFile, overwrite: true);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            Note("主题已生效，但无法保存。请检查本机数据目录。", true);
        }
    }

    // Brush resources cover the shell, embedded view, form controls and illustration.
    private static readonly (string Key, string Dark, string Mint, string Light)[] ColorsByTheme =
    {
        ("Canvas",     "#090B10", "#0A121B", "#EEF2F8"),
        ("Surface",    "#121620", "#111D28", "#FFFFFF"),
        ("Ink",        "#EEF2FF", "#EDF4F8", "#0F172A"),
        ("Muted",      "#94A3B8", "#99AFBE", "#475569"),
        ("Line",       "#2C303B", "#253440", "#DAE1ED"),
        ("Accent",     "#60A5FA", "#58E2C5", "#235DCC"),
        ("Soft",       "#192B47", "#163136", "#E0ECFF"),
        ("ActionInk",  "#061A34", "#062A25", "#FFFFFF"),
        ("ButtonFill", "#1C2230", "#192A38", "#F0F4FC"),
        ("ButtonLine", "#323D52", "#304353", "#C8D4E5"),
        ("FieldFill",  "#0D1019", "#0B141E", "#F7F9FE"),
        ("FieldLine",  "#364259", "#334658", "#B3C2D8"),
        ("Warning",    "#FFD494", "#FFD494", "#A75F0B"),
        ("Danger",     "#FF9EAC", "#FFB4AF", "#AA2040"),
        ("Hover",      "#13FFFFFF", "#13FFFFFF", "#125588D1"),
        ("Footer",     "#8997B1", "#728A9C", "#536682"),
        ("HeroLine",   "#303E60", "#245052", "#BCD2F4"),
        ("HeroLabel",  "#B4CFFF", "#A1D3D1", "#2E538C"),
        ("DeviceText", "#A9B6D1", "#ADC1CC", "#41567B"),
        ("Orbit",      "#425685", "#236269", "#9DBAE5"),
        ("Monitor",    "#0D1526", "#0A1D29", "#F6FAFF"),
        ("MonitorLine","#5778AF", "#579CAA", "#688CC7"),
        ("Keyboard",   "#324B78", "#255063", "#A9C3F4"),
        ("KeyLine",    "#799BE0", "#72ABB0", "#7094CB"),
        ("Code",       "#3F5483", "#345B69", "#A4BDE2"),
        ("Phone",      "#27234C", "#12383F", "#F5F0FF"),
        ("PhoneLine",  "#A78BFA", "#71E0CF", "#765AC5"),
        ("PhoneDetail","#8A79CA", "#69C7BA", "#846ACD"),
        ("Check",      "#BBA5FF", "#6CF1CF", "#6B46B9"),
        ("Sky",        "#76C6FA", "#77BAFF", "#0B64B2"),
        ("SkySoft",    "#142D45", "#172F44", "#E0F3FE"),
        ("AccentSoft", "#1D2942", "#153633", "#E1EBFE"),
        ("Violet",     "#B8A2FF", "#BBADFF", "#6D49BC"),
        ("VioletSoft", "#2A2144", "#292940", "#F0EAFE"),
        ("TagBackground", "#1B2A44", "#19343A", "#E3ECFF"),
        ("TagInk",     "#98C2FF", "#85DBCD", "#2557AD"),
        ("QrCover",    "#1A2840", "#182F3B", "#E8F1FF"),
        ("QrIcon",     "#9EC6FF", "#94D6D2", "#3665B6"),
    };

    private void ApplyPalette()
    {
        var palette = themeChoice == "light dark" ? SystemPalette() : themeChoice;
        if (palette == activePalette || quitting) return;
        activePalette = palette;
        static Color Parse(string value) => (Color)ColorConverter.ConvertFromString(value);
        void Set(string key, Brush brush)
        {
            brush.Freeze();
            Resources[key] = brush;
        }
        foreach (var (key, dark, mint, light) in ColorsByTheme)
            Set(key, new SolidColorBrush(Parse(palette switch { "mint" => mint, "light" => light, _ => dark })));

        var (start, middle, end, glow) = palette switch
        {
            "mint" => ("#133337", "#10242F", "#10212C", "#2427F4CD"),
            "light" => ("#E0EDFF", "#F2F6FF", "#EAE5FF", "#344686FA"),
            _ => ("#172947", "#121D32", "#221C3B", "#365C82F9")
        };
        var hero = new LinearGradientBrush { StartPoint = new Point(0, 0), EndPoint = new Point(1, 1) };
        hero.GradientStops.Add(new GradientStop(Parse(start), 0));
        hero.GradientStops.Add(new GradientStop(Parse(middle), .65));
        hero.GradientStops.Add(new GradientStop(Parse(end), 1));
        Set("Hero", hero);
        Color edge = Parse(glow);
        edge.A = 0;
        Set("Glow", new RadialGradientBrush(Parse(glow), edge));
    }
}
