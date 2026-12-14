using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

internal static class LauncherForegroundProbe
{
    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            if (args.Length != 0 && args[0] == "window-action") return PrivateWindowAction(args);
            var executable = Path.GetFullPath(args[0]);
            var title = args[1];
            var timeout = int.Parse(args[2]);
            var url = args[3];
            var setup = args.Length == 5 && args[4] == "setup";
            var automatic = args.Length == 5 && args[4] == "auto";
            var desktopName = setup ? "ElementleyProbe-" + Guid.NewGuid().ToString("N") : null;
            var desktop = setup ? CreateDesktop(desktopName, null, IntPtr.Zero, 0, 0xC3, IntPtr.Zero) : IntPtr.Zero;
            if (setup && desktop == IntPtr.Zero) throw new Win32Exception();
            try
            {
                using (var job = new OwnedJob())
                {
                    if (setup)
                    {
                        VerifyPrivateReuse(job, executable, desktopName, desktop, title, url);
                        return 0;
                    }
                    using (var cold = job.Start(executable, null))
                        return VerifyForeground(job, executable, title, WaitForWindow(job, desktop, title, cold),
                                                timeout, automatic);
                }
            }
            finally
            {
                if (desktop != IntPtr.Zero) CloseDesktop(desktop);
            }
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            return 1;
        }
    }

    private static void VerifyPrivateReuse(OwnedJob job, string executable, string desktopName, IntPtr desktop,
                                           string title, string url)
    {
        var launcher = Assembly.LoadFile(executable).GetType("Program");
        var browser = (string)launcher.GetMethod("FindBrowser", BindingFlags.NonPublic | BindingFlags.Static).Invoke(null, null);
        var decoyProfile = Path.Combine(Path.GetDirectoryName(executable), "Unrelated browser profile");
        var arguments = "--app=" + url + "same-title --user-data-dir=\"" + decoyProfile +
                        "\" --no-first-run --no-default-browser-check --disable-background-mode";
        using (var other = job.Start(browser, desktopName, arguments))
        {
            var decoy = WaitForWindow(job, desktop, title);
            var decoyBounds = WindowBounds(decoy);
            using (var cold = job.Start(executable, desktopName))
            {
                var target = WaitForWindow(job, desktop, title, cold, decoy);
                var workArea = Screen.FromHandle(target.Handle).WorkingArea;
                var resized = new Size(Math.Min(881, workArea.Width - 100), Math.Min(619, workArea.Height - 80));
                ChangePrivateWindow(job, desktopName, target, "resize", resized);
                WaitForSize(target, resized, "after the first resize");
                if (!ShowWindowAsync(target.Handle, 7)) // SW_SHOWMINNOACTIVE
                    throw new InvalidOperationException("Could not minimize the owned private browser window.");
                WaitForMinimizedState(target, true);
                using (var warm = job.Start(executable, desktopName))
                {
                    var reused = WaitForWindow(job, desktop, title, warm, decoy);
                    if (!target.Matches(reused))
                        throw new InvalidOperationException("The launcher replaced the minimized application window.");
                    WaitForMinimizedState(target, false);
                    WaitForSize(target, resized, "after the warm launch");
                    Thread.Sleep(500);
                    var remaining = BrowserWindows(job, desktop, title);
                    if (remaining.Count != 2 || !remaining.Exists(target.Matches) || !remaining.Exists(decoy.Matches))
                        throw new InvalidOperationException("The launcher did not reuse the original application window alongside the decoy.");
                }
                var latest = new Size(Math.Min(977, workArea.Width - 20), Math.Min(671, workArea.Height - 20));
                ChangePrivateWindow(job, desktopName, target, "resize", latest);
                WaitForSize(target, latest, "before closing the browser");
                Console.WriteLine("Owned browser window DPI: " + GetDpiForWindow(target.Handle) + ".");
                ChangePrivateWindow(job, desktopName, target, "close", Size.Empty);
                WaitForBrowserExit(job, target);

                Window replacement;
                using (var reopened = job.Start(executable, desktopName))
                {
                    replacement = WaitForWindow(job, desktop, title, reopened, decoy);
                    if (target.Matches(replacement))
                        throw new InvalidOperationException("The original browser window was reused after its process exited.");
                    WaitForSize(replacement, latest, "after the fresh launch", tolerance: 1);
                }

                var normalBeforeMaximize = WindowBounds(replacement).Size;
                if (!ShowWindowAsync(replacement.Handle, 3)) // SW_MAXIMIZE
                    throw new InvalidOperationException("Could not maximize the owned private browser window.");
                WaitForMaximized(replacement, "before closing the browser");
                ChangePrivateWindow(job, desktopName, replacement, "close", Size.Empty);
                WaitForBrowserExit(job, replacement);

                using (var maximizedLaunch = job.Start(executable, desktopName))
                {
                    var maximized = WaitForWindow(job, desktop, title, maximizedLaunch, decoy);
                    WaitForMaximized(maximized, "after the fresh launch");
                    if (!ShowWindowAsync(maximized.Handle, 9)) // SW_RESTORE
                        throw new InvalidOperationException("Could not restore the owned maximized browser window.");
                    WaitForSize(maximized, normalBeforeMaximize, "after restoring the maximized window", tolerance: 1);
                    var remaining = BrowserWindows(job, desktop, title);
                    if (remaining.Count != 2 || !remaining.Exists(maximized.Matches) ||
                        !remaining.Exists(decoy.Matches) || WindowBounds(decoy) != decoyBounds)
                        throw new InvalidOperationException("The unrelated browser window changed during the size rehearsal.");
                }
            }
        }
        Console.WriteLine("Private desktop relaunch ignored a same-title browser in another profile and restored its own minimized window.");
        Console.WriteLine("The warm launch kept the same window and size. Fresh launches restored both normal size and maximized state.");
    }

    private static void ChangePrivateWindow(OwnedJob job, string desktop, Window window, string action, Size size)
    {
        var executable = Assembly.GetExecutingAssembly().Location;
        var arguments = "window-action " + window.Handle.ToInt64() + " " + window.ProcessId + " " + action;
        if (action == "resize") arguments += " " + size.Width + " " + size.Height;
        using (var child = job.Start(executable, desktop, arguments, noWindow: true))
        {
            var timer = Stopwatch.StartNew();
            while (!child.Exited && timer.Elapsed.TotalSeconds < 5) Thread.Sleep(30);
            if (!child.Exited || child.ExitCode != 0)
                throw new InvalidOperationException("Could not " + action + " the owned private browser window.");
        }
    }

    private static int PrivateWindowAction(string[] args)
    {
        var desktop = GetThreadDesktop(GetCurrentThreadId());
        var name = new StringBuilder(128);
        int needed;
        if (!GetUserObjectInformation(desktop, 2, name, name.Capacity * sizeof(char), out needed) ||
            !name.ToString().StartsWith("ElementleyProbe-", StringComparison.Ordinal))
            throw new InvalidOperationException("Window actions require the private test desktop.");
        var target = new IntPtr(long.Parse(args[1]));
        uint id;
        var expected = uint.Parse(args[2]);
        var found = false;
        EnumDesktopWindows(desktop, (handle, unused) =>
        {
            if (handle != target) return true;
            GetWindowThreadProcessId(handle, out id);
            found = id == expected;
            return false;
        }, IntPtr.Zero);
        if (!found) throw new InvalidOperationException("Could not identify the owned browser window on the private desktop.");
        if (args[3] == "close")
        {
            if (!PostMessage(target, 0x0010, IntPtr.Zero, IntPtr.Zero)) throw new Win32Exception(); // WM_CLOSE
        }
        else if (args[3] == "resize")
        {
            const uint flags = 0x0002 | 0x0004 | 0x0010; // SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE
            if (!SetWindowPos(target, IntPtr.Zero, 0, 0, int.Parse(args[4]), int.Parse(args[5]), flags))
                throw new Win32Exception();
        }
        else throw new InvalidOperationException("Unknown private window action.");
        return 0;
    }

    private static Rectangle WindowBounds(Window window)
    {
        NativeRect rect;
        if (!GetWindowRect(window.Handle, out rect)) throw new Win32Exception();
        return Rectangle.FromLTRB(rect.Left, rect.Top, rect.Right, rect.Bottom);
    }

    private static void WaitForSize(Window window, Size expected, string stage, int tolerance = 0)
    {
        var timer = Stopwatch.StartNew();
        Size actual;
        do
        {
            actual = WindowBounds(window).Size;
            if (Math.Abs(actual.Width - expected.Width) <= tolerance && Math.Abs(actual.Height - expected.Height) <= tolerance)
                return;
            Thread.Sleep(60);
        } while (timer.Elapsed.TotalSeconds < 5);
        throw new InvalidOperationException("Expected browser size " + expected + " " + stage + ", measured " + actual + ".");
    }

    private static void WaitForBrowserExit(OwnedJob job, Window window)
    {
        var timer = Stopwatch.StartNew();
        while (job.ProcessIds().Contains(window.ProcessId))
        {
            if (timer.Elapsed.TotalSeconds >= 10)
                throw new TimeoutException("The closed browser process did not exit and release its profile.");
            Thread.Sleep(60);
        }
    }

    private static void WaitForMaximized(Window window, string stage)
    {
        var timer = Stopwatch.StartNew();
        while (!IsZoomed(window.Handle))
        {
            if (timer.Elapsed.TotalSeconds >= 5)
                throw new TimeoutException("The isolated browser was not maximized " + stage + ".");
            Thread.Sleep(60);
        }
    }

    private static void WaitForMinimizedState(Window window, bool minimized)
    {
        var timer = Stopwatch.StartNew();
        while (IsIconic(window.Handle) != minimized)
        {
            if (timer.Elapsed.TotalSeconds >= 5)
                throw new TimeoutException(minimized ? "The isolated browser did not minimize."
                                                     : "The launcher did not restore the minimized browser.");
            Thread.Sleep(60);
        }
    }

    private static int VerifyForeground(OwnedJob job, string executable, string title, Window target, int timeout,
                                        bool automatic)
    {
        using (var form = new Form { Text = title + " Starter", ClientSize = new Size(460, 110),
                                     StartPosition = FormStartPosition.CenterScreen })
        using (var button = new Button { Text = "Verify foreground", Dock = DockStyle.Bottom, Height = 38 })
        using (var message = new Label { Text = "Click to bring the test browser forward.", Dock = DockStyle.Fill })
        using (var ticks = new System.Windows.Forms.Timer { Interval = 60 })
        {
            var elapsed = Stopwatch.StartNew();
            Stopwatch starterFocus = null;
            Stopwatch handoff = null;
            Stopwatch stable = null;
            Child warm = null;
            var result = 2;
            form.Controls.Add(message);
            form.Controls.Add(button);
            Action beginHandoff = () =>
            {
                if (GetForegroundWindow() != form.Handle)
                {
                    message.Text = "Focus this starter and click Verify foreground.";
                    return;
                }
                var existing = BrowserWindows(job, IntPtr.Zero, title);
                if (existing.Count != 1 || !target.Matches(existing[0]))
                {
                    Console.Error.WriteLine("The original isolated browser window is no longer available.");
                    result = 1;
                    form.Close();
                    return;
                }
                try { warm = job.Start(executable, null); }
                catch (Exception error)
                {
                    Console.Error.WriteLine(error.Message);
                    result = 1;
                    form.Close();
                    return;
                }
                button.Enabled = false;
                message.Text = "Checking which window has focus.";
                handoff = Stopwatch.StartNew();
            };
            button.Click += (sender, eventArgs) => beginHandoff();
            if (automatic) form.Shown += (sender, eventArgs) => form.Activate();
            ticks.Tick += (sender, eventArgs) =>
            {
                if (handoff == null)
                {
                    if (elapsed.Elapsed.TotalSeconds >= timeout)
                    {
                        form.Close();
                        return;
                    }
                    if (automatic && GetForegroundWindow() == form.Handle)
                    {
                        if (starterFocus == null) starterFocus = Stopwatch.StartNew();
                        if (starterFocus.ElapsedMilliseconds >= 300) beginHandoff();
                    }
                    else starterFocus = null;
                    return;
                }
                var windows = BrowserWindows(job, IntPtr.Zero, title);
                if (warm.Exited && warm.ExitCode == 0 && windows.Count == 1 && target.Matches(windows[0])
                    && GetForegroundWindow() == target.Handle)
                {
                    if (stable == null) stable = Stopwatch.StartNew();
                    if (stable.ElapsedMilliseconds >= 500)
                    {
                        Console.WriteLine("The foreground starter launched Elementley and the original browser HWND and PID took focus.");
                        result = 0;
                        form.Close();
                        return;
                    }
                }
                else stable = null;
                if (handoff.Elapsed.TotalSeconds >= 15)
                {
                    Console.Error.WriteLine("The verified foreground starter did not bring the original browser window forward.");
                    result = 1;
                    form.Close();
                }
            };
            try
            {
                ticks.Start();
                Application.Run(form);
                if (result == 2) Console.Error.WriteLine("The starter did not launch while in the foreground. Handoff remains unverified.");
                return result;
            }
            finally
            {
                if (warm != null) warm.Dispose();
            }
        }
    }

    private static Window WaitForWindow(OwnedJob job, IntPtr desktop, string title, Child launcher = null, Window exclude = null)
    {
        var timer = Stopwatch.StartNew();
        while (timer.Elapsed.TotalSeconds < 25)
        {
            if (launcher == null || launcher.Exited)
            {
                if (launcher != null && launcher.ExitCode != 0)
                    throw new InvalidOperationException("The isolated launcher exited with an error.");
                var windows = BrowserWindows(job, desktop, title);
                if (exclude != null) windows.RemoveAll(exclude.Matches);
                if (windows.Count == 1) return windows[0];
                if (windows.Count > 1) throw new InvalidOperationException("More than one isolated browser window appeared.");
            }
            Thread.Sleep(100);
        }
        throw new TimeoutException("The isolated launcher did not create its browser window in time.");
    }

    private sealed class Window
    {
        internal readonly IntPtr Handle;
        internal readonly uint ProcessId;
        internal Window(IntPtr handle, uint pid) { Handle = handle; ProcessId = pid; }
        internal bool Matches(Window other) { return Handle == other.Handle && ProcessId == other.ProcessId; }
    }

    private static List<Window> BrowserWindows(OwnedJob job, IntPtr desktop, string title)
    {
        var owned = job.ProcessIds();
        var windows = new List<Window>();
        EnumDesktopWindows(desktop, (handle, unused) =>
        {
            uint id;
            GetWindowThreadProcessId(handle, out id);
            if (!owned.Contains(id) || !IsWindowVisible(handle)) return true;
            var buffer = new StringBuilder(160);
            GetWindowText(handle, buffer, buffer.Capacity);
            var name = buffer.ToString();
            if (name == title || name == title + " - Microsoft Edge" || name == title + " - Google Chrome")
                windows.Add(new Window(handle, id));
            return true;
        }, IntPtr.Zero);
        return windows;
    }

    private sealed class Child : IDisposable
    {
        private readonly IntPtr handle;
        internal Child(IntPtr handle) { this.handle = handle; }
        internal bool Exited { get { return WaitForSingleObject(handle, 0) == 0; } }
        internal uint ExitCode
        {
            get { uint code; if (!GetExitCodeProcess(handle, out code)) throw new Win32Exception(); return code; }
        }
        public void Dispose() { CloseHandle(handle); }
    }

    private sealed class OwnedJob : IDisposable
    {
        private readonly IntPtr handle;

        internal OwnedJob()
        {
            handle = CreateJobObject(IntPtr.Zero, null);
            if (handle == IntPtr.Zero) throw new Win32Exception();
            var limits = new JobLimits();
            limits.Basic.LimitFlags = 0x2000; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if (!SetInformationJobObject(handle, 9, ref limits, (uint)Marshal.SizeOf(typeof(JobLimits))))
            {
                var error = new Win32Exception();
                CloseHandle(handle);
                throw error;
            }
        }

        internal Child Start(string executable, string desktop, string arguments = "", bool noWindow = false)
        {
            var info = new StartupInfo { Size = Marshal.SizeOf(typeof(StartupInfo)), Desktop = desktop };
            ProcessInfo launched;
            uint flags = 4 | (noWindow ? 0x08000000U : 0); // CREATE_SUSPENDED | CREATE_NO_WINDOW
            if (!CreateProcess(executable, new StringBuilder("\"" + executable + "\" " + arguments), IntPtr.Zero, IntPtr.Zero,
                               false, flags, IntPtr.Zero, Path.GetDirectoryName(executable), ref info, out launched))
                throw new Win32Exception();
            try
            {
                // The child cannot start a browser until it belongs to the test job.
                if (!AssignProcessToJobObject(handle, launched.Process) || ResumeThread(launched.Thread) == uint.MaxValue)
                    throw new Win32Exception();
                return new Child(launched.Process);
            }
            catch
            {
                TerminateProcess(launched.Process, 1);
                CloseHandle(launched.Process);
                throw;
            }
            finally { CloseHandle(launched.Thread); }
        }

        internal HashSet<uint> ProcessIds()
        {
            const int size = 8 + 512 * 8;
            var buffer = Marshal.AllocHGlobal(size);
            try
            {
                if (!QueryInformationJobObject(handle, 3, buffer, size, IntPtr.Zero)) throw new Win32Exception();
                var count = Marshal.ReadInt32(buffer, 4);
                var ids = new HashSet<uint>();
                for (int i = 0; i < count; ++i)
                    ids.Add((uint)Marshal.ReadIntPtr(buffer, 8 + i * IntPtr.Size).ToInt64());
                return ids;
            }
            finally { Marshal.FreeHGlobal(buffer); }
        }

        public void Dispose()
        {
            TerminateJobObject(handle, 0);
            var timer = Stopwatch.StartNew();
            try
            {
                while (timer.Elapsed.TotalSeconds < 3 && ProcessIds().Count != 0) Thread.Sleep(60);
            }
            finally { CloseHandle(handle); }
        }
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct StartupInfo
    {
        internal int Size;
        internal string Reserved, Desktop, Title;
        internal uint X, Y, XSize, YSize, XCount, YCount, Fill, Flags;
        internal ushort Show, ReservedSize;
        internal IntPtr ReservedData, StdInput, StdOutput, StdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ProcessInfo
    {
        internal IntPtr Process, Thread;
        internal uint ProcessId, ThreadId;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct BasicLimits
    {
        internal long PerProcessTime, PerJobTime;
        internal uint LimitFlags;
        internal UIntPtr MinWorkingSet, MaxWorkingSet;
        internal uint ActiveProcessLimit;
        internal UIntPtr Affinity;
        internal uint PriorityClass, SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JobLimits
    {
        internal BasicLimits Basic;
        internal ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes;
        internal UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemory, PeakJobMemory;
    }

    private delegate bool EnumDesktopCallback(IntPtr handle, IntPtr parameter);
    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect { internal int Left, Top, Right, Bottom; }
    [DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern IntPtr CreateDesktop(string name, string device, IntPtr mode, uint flags, uint access, IntPtr security);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll")] private static extern bool EnumDesktopWindows(IntPtr desktop, EnumDesktopCallback callback, IntPtr parameter);
    [DllImport("user32.dll")] private static extern IntPtr GetThreadDesktop(uint thread);
    [DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool GetUserObjectInformation(IntPtr handle, int index, StringBuilder data, int length, out int needed);
    [DllImport("user32.dll", SetLastError = true)] private static extern bool PostMessage(IntPtr handle, uint message, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll", SetLastError = true)] private static extern bool SetWindowPos(IntPtr handle, IntPtr after, int x, int y, int width, int height, uint flags);
    [DllImport("user32.dll", SetLastError = true)] private static extern bool GetWindowRect(IntPtr handle, out NativeRect rect);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr handle, out uint id);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr handle);
    [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr handle);
    [DllImport("user32.dll")] private static extern bool IsZoomed(IntPtr handle);
    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(IntPtr handle);
    [DllImport("user32.dll")] private static extern bool ShowWindowAsync(IntPtr handle, int command);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr handle, StringBuilder text, int length);
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(IntPtr job, int kind, ref JobLimits limits, uint length);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool QueryInformationJobObject(IntPtr job, int kind, IntPtr data, int length, IntPtr written);
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool CreateProcess(string app, StringBuilder command, IntPtr processSecurity, IntPtr threadSecurity,
                                             bool inherit, uint flags, IntPtr environment, string directory,
                                             ref StartupInfo startup, out ProcessInfo process);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern uint WaitForSingleObject(IntPtr handle, uint timeout);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool GetExitCodeProcess(IntPtr process, out uint code);
    [DllImport("kernel32.dll")] private static extern bool TerminateProcess(IntPtr process, uint code);
    [DllImport("kernel32.dll")] private static extern bool TerminateJobObject(IntPtr job, uint code);
    [DllImport("kernel32.dll")] private static extern bool CloseHandle(IntPtr handle);
}
