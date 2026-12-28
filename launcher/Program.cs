using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Management;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;
using Microsoft.Win32.SafeHandles;

[assembly: AssemblyTitle("Elementley")]
[assembly: AssemblyProduct("Elementley")]
[assembly: AssemblyDescription("Launch or activate the local Elementley library")]
[assembly: AssemblyVersion("0.1.0.0")]

internal static class Program
{
    private const int Port = 8765;
    private const string ApplicationUrl = "http://127.0.0.1:8765/";
    private const string AppName = "Elementley";
    private const string LauncherMutex = @"Local\Didairot.Elementley.Launcher";
    private static readonly string AppDirectory = AppDomain.CurrentDomain.BaseDirectory;

    private enum BackendState { Unavailable, MatchingLibrary, DifferentLibrary, LegacyService }

    [STAThread]
    private static int Main()
    {
        try
        {
            using (var mutex = new Mutex(false, LauncherMutex))
            {
                var acquired = false;
                try
                {
                    try { acquired = mutex.WaitOne(TimeSpan.FromSeconds(75)); }
                    catch (AbandonedMutexException) { acquired = true; }
                    if (!acquired)
                        throw new InvalidOperationException("Elementley is still starting. Give it a moment before trying again.");

                    var dataDirectory = AppDataDirectory();
                    EnsureBackend(dataDirectory);
                    ShowLibrary(dataDirectory);
                    return 0;
                }
                finally
                {
                    if (acquired) mutex.ReleaseMutex();
                }
            }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static string AppDataDirectory()
    {
        var configured = Environment.GetEnvironmentVariable("PAPER_LIBRARY_HOME");
        if (!String.IsNullOrWhiteSpace(configured))
            return Path.GetFullPath(Path.IsPathRooted(configured) ? configured : Path.Combine(AppDirectory, configured));
        var local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        if (String.IsNullOrWhiteSpace(local))
            throw new InvalidOperationException("Windows could not locate your local application data folder.");
        return Path.Combine(local, AppName);
    }

    private static Dictionary<string, object> GetJson(string endpoint, int limit, out HttpStatusCode? status)
    {
        status = null;
        try
        {
            var request = (HttpWebRequest)WebRequest.Create(ApplicationUrl + endpoint);
            request.Proxy = null;
            request.AllowAutoRedirect = false;
            request.KeepAlive = false;
            request.Timeout = 900;
            request.ReadWriteTimeout = 900;
            request.Accept = "application/json";
            using (var response = (HttpWebResponse)request.GetResponse())
            {
                status = response.StatusCode;
                if (response.StatusCode != HttpStatusCode.OK || response.ContentLength > limit ||
                    String.IsNullOrEmpty(response.ContentType) ||
                    !response.ContentType.StartsWith("application/json", StringComparison.OrdinalIgnoreCase))
                    return null;
                using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
                {
                    var text = new StringBuilder();
                    var buffer = new char[2048];
                    int count;
                    while ((count = reader.Read(buffer, 0, buffer.Length)) > 0)
                    {
                        if (text.Length + count > limit) return null;
                        text.Append(buffer, 0, count);
                    }
                    return new JavaScriptSerializer { MaxJsonLength = limit }.DeserializeObject(text.ToString())
                        as Dictionary<string, object>;
                }
            }
        }
        catch (WebException error)
        {
            using (var response = error.Response as HttpWebResponse)
                if (response != null) status = response.StatusCode;
        }
        catch (IOException) { }
        catch (ArgumentException) { }
        catch (InvalidOperationException) { }
        return null;
    }

    private static string NormalizeDirectory(object value)
    {
        var path = value as string;
        if (String.IsNullOrWhiteSpace(path)) return null;
        try
        {
            // A drive-relative path such as C:papers is not a backend identity.
            if (!Path.IsPathRooted(path) || Path.GetPathRoot(path).Length < 3) return null;
            var fullPath = Path.GetFullPath(path);
            return fullPath.Length == Path.GetPathRoot(fullPath).Length ? fullPath
                : fullPath.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        }
        catch (ArgumentException) { return null; }
        catch (NotSupportedException) { return null; }
        catch (IOException) { return null; }
    }

    private static bool SameDirectory(string first, string second)
    {
        if (first == null || second == null) return false;
        if (String.Equals(first, second, StringComparison.Ordinal)) return true;

        DirectoryIdentity firstIdentity, secondIdentity;
        var haveFirstIdentity = TryDirectoryIdentity(first, out firstIdentity);
        var haveSecondIdentity = TryDirectoryIdentity(second, out secondIdentity);
        if (!haveFirstIdentity && !haveSecondIdentity)
            return String.Equals(first, second, StringComparison.OrdinalIgnoreCase);
        return haveFirstIdentity && haveSecondIdentity && firstIdentity.Volume == secondIdentity.Volume &&
            firstIdentity.IdLow == secondIdentity.IdLow && firstIdentity.IdHigh == secondIdentity.IdHigh;
    }

    private static bool TryDirectoryIdentity(string path, out DirectoryIdentity identity)
    {
        identity = new DirectoryIdentity();
        if (!Directory.Exists(path)) return false;

        const uint directoryHandle = 0x02000000; // FILE_FLAG_BACKUP_SEMANTICS
        const int fileIdInfo = 18;
        // Request metadata only and follow reparse points to their target.
        using (var handle = CreateFile(path, 0, FileShare.Read | FileShare.Write | FileShare.Delete,
                                       IntPtr.Zero, FileMode.Open, directoryHandle, IntPtr.Zero))
        {
            return !handle.IsInvalid && GetFileInformationByHandleEx(handle, fileIdInfo, out identity,
                       (uint)Marshal.SizeOf(typeof(DirectoryIdentity))) &&
                (identity.IdLow != 0 || identity.IdHigh != 0);
        }
    }

    private static BackendState CheckBackend(string dataDirectory)
    {
        HttpStatusCode? status;
        var health = GetJson("api/v1/health", 4096, out status);
        object service, ready;
        if (health != null && health.TryGetValue("service", out service) &&
            Equals(service, "didairot-paper-library") && health.TryGetValue("ready", out ready) && Equals(ready, true))
        {
            object root;
            if (!health.TryGetValue("data_root", out root)) return BackendState.LegacyService;
            var actual = NormalizeDirectory(root);
            var expected = NormalizeDirectory(dataDirectory);
            if (actual == null || expected == null) return BackendState.Unavailable;
            return SameDirectory(actual, expected) ? BackendState.MatchingLibrary : BackendState.DifferentLibrary;
        }

        if (status != HttpStatusCode.NotFound) return BackendState.Unavailable;
        var previous = GetJson("api/v1/status", 2 * 1024 * 1024, out status);
        object device;
        return previous != null && previous.ContainsKey("library_id") && previous.ContainsKey("sync_state") &&
            previous.ContainsKey("imports") && previous.TryGetValue("device_id", out device) &&
            device is string && Regex.IsMatch((string)device, @"\A[0-9a-f]{32}\z")
            ? BackendState.LegacyService : BackendState.Unavailable;
    }

    private static bool PortOccupied()
    {
        using (var client = new TcpClient(AddressFamily.InterNetwork))
        {
            try { return client.ConnectAsync(IPAddress.Loopback, Port).Wait(500) && client.Connected; }
            catch (AggregateException error)
            {
                if (error.GetBaseException() is SocketException) return false;
                throw;
            }
        }
    }

    private static void CheckLibraryIdentity(BackendState state)
    {
        if (state == BackendState.DifferentLibrary)
            throw new InvalidOperationException("Port 8765 is already serving a different Elementley library. Close that backend before opening this library.");
        if (state == BackendState.LegacyService)
            throw new InvalidOperationException("An older Elementley backend is still running. Close it and launch Elementley again to open this library.");
    }

    private static void EnsureBackend(string dataDirectory)
    {
        var state = CheckBackend(dataDirectory);
        if (state == BackendState.MatchingLibrary) return;
        CheckLibraryIdentity(state);
        if (PortOccupied())
        {
            // Give an independently started Elementley a chance to finish startup.
            for (var attempt = 0; attempt < 4; attempt++)
            {
                Thread.Sleep(250);
                state = CheckBackend(dataDirectory);
                if (state == BackendState.MatchingLibrary) return;
                CheckLibraryIdentity(state);
            }
            throw new InvalidOperationException("Port 8765 is already in use, but it did not identify itself as Elementley.");
        }

        var bundledPython = Path.Combine(AppDirectory, @"runtime\pythonw.exe");
        var python = File.Exists(bundledPython) ? bundledPython : Path.Combine(AppDirectory, @".venv\Scripts\pythonw.exe");
        var bootstrap = Path.Combine(AppDirectory, @"launcher\start_backend.py");
        var assets = Path.Combine(AppDirectory, @"paper_library\static\vendor\pdf.mjs");
        if (!File.Exists(python) || !File.Exists(bootstrap) || !File.Exists(assets))
            throw new InvalidOperationException("Repair the Elementley installation or run Install Elementley.cmd in a source checkout.");

        var startInfo = HiddenStartInfo(python, "-I -B " + Quote(bootstrap));
        startInfo.EnvironmentVariables["PAPER_LIBRARY_HOME"] = dataDirectory;
        using (var backend = Process.Start(startInfo))
        {
            if (backend == null) throw new InvalidOperationException("Windows could not start the Elementley service.");
            var timer = Stopwatch.StartNew();
            while (timer.Elapsed < TimeSpan.FromSeconds(40) && !backend.HasExited)
            {
                state = CheckBackend(dataDirectory);
                if (state == BackendState.MatchingLibrary) return;
                if (state != BackendState.Unavailable) break;
                Thread.Sleep(180);
            }
            state = CheckBackend(dataDirectory);
            if (state == BackendState.MatchingLibrary) return;
            if (!backend.HasExited)
            {
                try { backend.Kill(); }
                catch (InvalidOperationException) { }
            }
        }
        CheckLibraryIdentity(state);
        throw new InvalidOperationException("Elementley could not start. See the startup log at\n" +
            Path.Combine(dataDirectory, "launcher-service.log"));
    }

    private static ProcessStartInfo HiddenStartInfo(string program, string arguments)
    {
        return new ProcessStartInfo(program, arguments) {
            WorkingDirectory = AppDirectory, UseShellExecute = false,
            CreateNoWindow = true, WindowStyle = ProcessWindowStyle.Hidden
        };
    }

    private static string Quote(string value)
    {
        // These arguments are URLs or file paths. Double trailing backslashes before the closing quote.
        var trimmed = value.TrimEnd('\\');
        return "\"" + trimmed + new String('\\', 2 * (value.Length - trimmed.Length)) + "\"";
    }

    private static Dictionary<string, object> PreferenceObject(Dictionary<string, object> parent, string key)
    {
        object entry;
        return parent != null && parent.TryGetValue(key, out entry) ? entry as Dictionary<string, object> : null;
    }

    private static BrowserWindowSize ReadBrowserWindowSize(string profile)
    {
        const int preferencesLimit = 4 * 1024 * 1024;
        try
        {
            var path = Path.Combine(profile, "Default", "Preferences");
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            using (var reader = new StreamReader(stream, Encoding.UTF8))
            {
                if (stream.Length > preferencesLimit) return null;
                var preferences = new JavaScriptSerializer { MaxJsonLength = preferencesLimit }
                    .DeserializeObject(reader.ReadToEnd()) as Dictionary<string, object>;
                var placements = PreferenceObject(PreferenceObject(preferences, "browser"), "app_window_placement");
                var uri = new Uri(ApplicationUrl);
                var name = uri.Host + "_" + uri.AbsolutePath;
                // Chromium can save the dots in the IPv4 app name as nested preference keys.
                var nested = placements;
                foreach (var part in name.Split('.')) nested = PreferenceObject(nested, part);
                return BrowserWindowSize.FromPreferences(nested) ??
                    BrowserWindowSize.FromPreferences(PreferenceObject(placements, name));
            }
        }
        catch (IOException) { return null; }
        catch (UnauthorizedAccessException) { return null; }
        catch (ArgumentException) { return null; }
        catch (InvalidOperationException) { return null; }
    }

    private sealed class BrowserWindowSize
    {
        public readonly int Width;
        public readonly int Height;
        public readonly bool Maximized;
        public readonly int WorkWidth;
        public readonly int WorkHeight;

        private BrowserWindowSize(int width, int height, bool maximized, int workWidth, int workHeight)
        {
            Width = width;
            Height = height;
            Maximized = maximized;
            WorkWidth = workWidth;
            WorkHeight = workHeight;
        }

        private static bool TrySize(Dictionary<string, object> bounds, string prefix, out int width, out int height)
        {
            width = height = 0;
            object left, top, right, bottom;
            if (bounds == null || !bounds.TryGetValue(prefix + "left", out left) || !(left is int) ||
                !bounds.TryGetValue(prefix + "top", out top) || !(top is int) ||
                !bounds.TryGetValue(prefix + "right", out right) || !(right is int) ||
                !bounds.TryGetValue(prefix + "bottom", out bottom) || !(bottom is int)) return false;
            var wide = (long)(int)right - (int)left;
            var high = (long)(int)bottom - (int)top;
            if (wide <= 0 || wide > Int32.MaxValue || high <= 0 || high > Int32.MaxValue) return false;
            width = (int)wide;
            height = (int)high;
            return true;
        }

        public static BrowserWindowSize FromPreferences(Dictionary<string, object> bounds)
        {
            int width, height, workWidth, workHeight;
            if (!TrySize(bounds, "", out width, out height)) return null;
            TrySize(bounds, "work_area_", out workWidth, out workHeight);
            object maximized;
            return new BrowserWindowSize(width, height,
                bounds.TryGetValue("maximized", out maximized) && Equals(maximized, true), workWidth, workHeight);
        }

        public BrowserWindowSize Fit(Screen screen)
        {
            var area = screen.WorkingArea;
            return new BrowserWindowSize(Math.Min(Width, area.Width), Math.Min(Height, area.Height),
                Maximized, WorkWidth, WorkHeight);
        }
    }

    private static void RestoreHandedOffWindowSize(IntPtr handle, BrowserWindowSize saved)
    {
        // A running browser can ignore forwarded size arguments. Convert Chromium DIPs before sizing its HWND.
        IntPtr previousDpi;
        try { previousDpi = SetThreadDpiAwarenessContext(new IntPtr(-4)); } // PER_MONITOR_AWARE_V2
        catch (EntryPointNotFoundException) { return; }
        if (previousDpi == IntPtr.Zero) return;
        try
        {
            var monitor = MonitorFromWindow(handle, 2); // MONITOR_DEFAULTTONEAREST
            var info = new MonitorInfo { Size = (uint)Marshal.SizeOf(typeof(MonitorInfo)) };
            var dpi = GetDpiForWindow(handle);
            if (monitor == IntPtr.Zero || dpi == 0 || !GetMonitorInfo(monitor, ref info)) return;
            var workWidth = info.Work.Right - info.Work.Left;
            var workHeight = info.Work.Bottom - info.Work.Top;
            var scale = dpi / 96.0;
            // Some Chromium windows report 96 DPI while using a scaled work area internally.
            if (dpi == 96 && saved.WorkWidth > 0 && saved.WorkHeight > 0)
            {
                var workScale = workWidth / (double)saved.WorkWidth;
                if (workScale > 1 && workScale <= 4 && Math.Abs(saved.WorkHeight * workScale - workHeight) <= 2)
                    scale = workScale;
            }
            var width = (int)Math.Min(workWidth, Math.Round(saved.Width * scale));
            var height = (int)Math.Min(workHeight, Math.Round(saved.Height * scale));
            if (width <= 0 || height <= 0) return;

            if (IsZoomed(handle)) ShowWindowAsync(handle, 9); // SW_RESTORE
            WindowRect current;
            if (!GetWindowRect(handle, out current) || Math.Abs(current.Right - current.Left - width) > 1 ||
                Math.Abs(current.Bottom - current.Top - height) > 1)
            {
                const uint keepPosition = 0x0002, keepZOrder = 0x0004, noActivation = 0x0010, asyncPlacement = 0x4000;
                SetWindowPos(handle, IntPtr.Zero, 0, 0, width, height,
                    keepPosition | keepZOrder | noActivation | asyncPlacement);
            }
        }
        finally { SetThreadDpiAwarenessContext(previousDpi); }
    }

    private static void ShowLibrary(string dataDirectory)
    {
        var profile = Path.Combine(dataDirectory, "launcher-browser");
        var existing = FindLibraryWindow(profile);
        if (existing != IntPtr.Zero)
        {
            ActivateWindow(existing);
            return;
        }

        var browser = FindBrowser();
        if (browser == null)
        {
            using (Process.Start(new ProcessStartInfo(ApplicationUrl) { UseShellExecute = true })) { }
            return;
        }
        Directory.CreateDirectory(profile);
        var savedSize = ReadBrowserWindowSize(profile);
        var initialSize = savedSize == null ? null : savedSize.Fit(Screen.PrimaryScreen);
        var sizeArgument = initialSize == null || initialSize.Width <= 0 || initialSize.Height <= 0 ? ""
            : String.Format(CultureInfo.InvariantCulture, " --window-size={0},{1}", initialSize.Width, initialSize.Height);
        var startInfo = new ProcessStartInfo(browser,
            "--app=" + Quote(ApplicationUrl) + " --user-data-dir=" + Quote(profile) +
            " --no-first-run --no-default-browser-check --disable-background-mode" + sizeArgument) {
            WorkingDirectory = AppDirectory, UseShellExecute = false,
        };
        uint launchedProcess;
        using (var started = Process.Start(startInfo)) { launchedProcess = (uint)started.Id; }
        // Keep the launch mutex until the browser has a chance to identify its first window.
        var timer = Stopwatch.StartNew();
        while (timer.Elapsed < TimeSpan.FromSeconds(12))
        {
            existing = FindLibraryWindow(profile);
            if (existing != IntPtr.Zero)
            {
                if (savedSize != null)
                {
                    uint windowProcess;
                    GetWindowThreadProcessId(existing, out windowProcess);
                    if (windowProcess != launchedProcess && !(savedSize.Maximized && IsZoomed(existing)))
                        RestoreHandedOffWindowSize(existing, savedSize);
                    if (savedSize.Maximized && !IsZoomed(existing)) ShowWindowAsync(existing, 3); // SW_MAXIMIZE
                }
                ActivateWindow(existing);
                return;
            }
            Thread.Sleep(150);
        }
        throw new InvalidOperationException("Elementley could not open its browser window. Open " + ApplicationUrl + " in your browser.");
    }

    private static string FindBrowser()
    {
        foreach (var executable in new[] { "msedge.exe", "chrome.exe" })
        {
            foreach (var root in new[] { Registry.CurrentUser, Registry.LocalMachine })
            {
                using (var key = root.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\App Paths\" + executable))
                {
                    var registered = key == null ? null : key.GetValue(null) as string;
                    if (!String.IsNullOrWhiteSpace(registered) && File.Exists(registered.Trim('"')))
                        return registered.Trim('"');
                }
            }
            var relative = executable == "msedge.exe" ? @"Microsoft\Edge\Application\msedge.exe" : @"Google\Chrome\Application\chrome.exe";
            foreach (var folder in new[] { Environment.SpecialFolder.ProgramFilesX86,
                                          Environment.SpecialFolder.ProgramFiles, Environment.SpecialFolder.LocalApplicationData })
            {
                var directory = Environment.GetFolderPath(folder);
                if (!String.IsNullOrWhiteSpace(directory))
                {
                    var path = Path.Combine(directory, relative);
                    if (File.Exists(path)) return path;
                }
            }
        }
        return null;
    }

    private static IntPtr FindLibraryWindow(string profile)
    {
        var match = IntPtr.Zero;
        var inspected = new Dictionary<uint, bool>();
        EnumWindows((handle, _) =>
        {
            if (!IsWindowVisible(handle)) return true;
            var title = new StringBuilder(256);
            GetWindowText(handle, title, title.Capacity);
            var name = title.ToString();
            if (name != AppName && name != AppName + " - Microsoft Edge" && name != AppName + " - Google Chrome")
                return true;

            uint id;
            GetWindowThreadProcessId(handle, out id);
            if (id == 0) return true;
            bool matchesProfile;
            if (!inspected.TryGetValue(id, out matchesProfile))
            {
                matchesProfile = IsLibraryBrowser(id, profile);
                inspected.Add(id, matchesProfile);
            }
            if (!matchesProfile) return true;
            match = handle;
            return false;
        }, IntPtr.Zero);
        return match;
    }

    private static bool IsLibraryBrowser(uint id, string profile)
    {
        try
        {
            using (var process = new ManagementObject("Win32_Process.Handle='" + id + "'"))
            {
                var name = process["Name"] as string;
                if (!String.Equals(name, "msedge.exe", StringComparison.OrdinalIgnoreCase) &&
                    !String.Equals(name, "chrome.exe", StringComparison.OrdinalIgnoreCase)) return false;
                var commandLine = process["CommandLine"] as string;
                if (String.IsNullOrEmpty(commandLine)) return false;
                int count;
                var arguments = CommandLineToArgvW(commandLine, out count);
                if (arguments == IntPtr.Zero) return false;
                try
                {
                    var ownsProfile = false;
                    var appMode = false;
                    for (int i = 1; i < count; ++i)
                    {
                        var argument = Marshal.PtrToStringUni(Marshal.ReadIntPtr(arguments, i * IntPtr.Size));
                        if (argument.StartsWith("--user-data-dir=", StringComparison.Ordinal))
                        {
                            var directory = argument.Substring("--user-data-dir=".Length);
                            ownsProfile = SameDirectory(NormalizeDirectory(directory), NormalizeDirectory(profile));
                        }
                        else if (argument.StartsWith("--app=", StringComparison.Ordinal))
                            appMode = String.Equals(argument, "--app=" + ApplicationUrl, StringComparison.Ordinal);
                    }
                    return ownsProfile && appMode;
                }
                finally { LocalFree(arguments); }
            }
        }
        catch (ManagementException) { return false; }
        catch (UnauthorizedAccessException) { return false; }
        catch (COMException) { return false; }
    }

    private static void ActivateWindow(IntPtr handle)
    {
        if (IsIconic(handle)) ShowWindowAsync(handle, 9); // SW_RESTORE
        if (!SetForegroundWindow(handle))
        {
            var flash = new FlashWindowInfo {
                Size = (uint)Marshal.SizeOf(typeof(FlashWindowInfo)),
                Window = handle, Flags = 3, Count = 3, // FLASHW_ALL
            };
            FlashWindowEx(ref flash);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FlashWindowInfo
    {
        public uint Size;
        public IntPtr Window;
        public uint Flags;
        public uint Count;
        public uint Timeout;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct DirectoryIdentity // FILE_ID_INFO
    {
        public ulong Volume;
        public ulong IdLow;
        public ulong IdHigh;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct WindowRect
    {
        public int Left, Top, Right, Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MonitorInfo
    {
        public uint Size;
        public WindowRect Monitor, Work;
        public uint Flags;
    }

    private delegate bool EnumWindowsProc(IntPtr handle, IntPtr context);
    [DllImport("user32.dll")] private static extern bool EnumWindows(EnumWindowsProc callback, IntPtr context);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr handle);
    [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr handle);
    [DllImport("user32.dll")] private static extern bool IsZoomed(IntPtr handle);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(IntPtr handle, out WindowRect rect);
    [DllImport("user32.dll")] private static extern bool SetWindowPos(IntPtr handle, IntPtr after, int x, int y,
                                                                      int width, int height, uint flags);
    [DllImport("user32.dll")] private static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(IntPtr handle);
    [DllImport("user32.dll")] private static extern IntPtr MonitorFromWindow(IntPtr handle, uint flags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool GetMonitorInfo(IntPtr monitor, ref MonitorInfo info);
    [DllImport("user32.dll")] private static extern bool ShowWindowAsync(IntPtr handle, int command);
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(IntPtr handle);
    [DllImport("user32.dll")] private static extern bool FlashWindowEx(ref FlashWindowInfo info);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr handle, out uint id);
    [DllImport("shell32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern IntPtr CommandLineToArgvW(string commandLine, out int count);
    [DllImport("kernel32.dll")] private static extern IntPtr LocalFree(IntPtr memory);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFile(string path, uint access, FileShare share, IntPtr security,
                                                    FileMode mode, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetFileInformationByHandleEx(SafeFileHandle handle, int informationClass,
                                                            out DirectoryIdentity info, uint size);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr handle, StringBuilder text, int maxCount);
}
