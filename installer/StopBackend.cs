// Embedded in the MSI. Runs as the installing user before Windows checks for files in use.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Management;
using System.Net;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal static class StopBackend
{
    private const int Port = 8765;
    private const int StopTimeoutMs = 90000;

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CommandLineToArgvW(string commandLine, out int argc);
    [DllImport("kernel32.dll")]
    private static extern IntPtr LocalFree(IntPtr memory);

    private static bool IsBootstrap(string commandLine, string script)
    {
        if (String.IsNullOrEmpty(commandLine)) return false;
        int count;
        var argv = CommandLineToArgvW(commandLine, out count);
        if (argv == IntPtr.Zero) return false;
        try
        {
            Func<int, string> arg = i => Marshal.PtrToStringUni(Marshal.ReadIntPtr(argv, i * IntPtr.Size));
            return count == 4 && arg(1) == "-I" && arg(2) == "-B" &&
                String.Equals(arg(3), script, StringComparison.OrdinalIgnoreCase);
        }
        finally { LocalFree(argv); }
    }

    private static bool SignalStop(Process process)
    {
        EventWaitHandle request;
        if (!EventWaitHandle.TryOpenExisting(@"Local\Elementley.Stop." + process.Id, out request))
            return false;
        using (request)
        {
            if (!request.Set() || !process.WaitForExit(StopTimeoutMs))
                throw new TimeoutException("Elementley is still finishing its current work.");
        }
        return true;
    }

    private static bool OwnsListener(int pid)
    {
        // The compatibility path must never send requests to an unrelated localhost server.
        var query = "SELECT OwningProcess FROM MSFT_NetTCPConnection WHERE LocalAddress='127.0.0.1'" +
                    " AND LocalPort=" + Port + " AND State=2";
        using (var search = new ManagementObjectSearcher(@"root\StandardCimv2", query))
        using (var rows = search.Get())
        {
            foreach (ManagementObject row in rows)
                using (row) if (Convert.ToInt32(row["OwningProcess"]) == pid) return true;
        }
        return false;
    }

    private static Dictionary<string, object> GetJson(string path)
    {
        var request = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:" + Port + "/" + path);
        request.Proxy = null;
        request.AllowAutoRedirect = false;
        request.KeepAlive = false;
        request.Timeout = request.ReadWriteTimeout = 3000;
        using (var response = (HttpWebResponse)request.GetResponse())
        using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
        {
            const int limit = 4 * 1024 * 1024;
            if (response.StatusCode != HttpStatusCode.OK || response.ContentLength > limit ||
                !response.ContentType.StartsWith("application/json", StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException();
            var json = new StringBuilder();
            var buffer = new char[4096];
            int read;
            while ((read = reader.Read(buffer, 0, buffer.Length)) > 0)
            {
                if (json.Length + read > limit) throw new InvalidDataException();
                json.Append(buffer, 0, read);
            }
            return new JavaScriptSerializer { MaxJsonLength = limit }
                .Deserialize<Dictionary<string, object>>(json.ToString());
        }
    }

    private static bool LegacyIdle(Process process)
    {
        if (Equals(GetJson("api/v1/status")["sync_state"], "syncing")) return false;
        var migration = GetJson("api/v1/migration/status");
        if (migration.ContainsKey("busy") || Equals(migration["sign_in_pending"], true)) return false;
        using (var search = new ManagementObjectSearcher(
            "SELECT ProcessId FROM Win32_Process WHERE ParentProcessId=" + process.Id))
        using (var children = search.Get())
            if (children.Count > 0) return false;
        return true;
    }

    private static void StopInstalledProcess(Process process)
    {
        if (process.HasExited || SignalStop(process)) return;

        // Releases through 0.1.2 had no stop event or console. Only these exact
        // versions may use the idle fallback. Unknown and busy processes block setup.
        if (!OwnsListener(process.Id))
        {
            if (process.WaitForExit(1500) || SignalStop(process)) return;
            if (!OwnsListener(process.Id)) throw new InvalidOperationException();
        }
        var health = GetJson("api/v1/health");
        var info = (Dictionary<string, object>)GetJson("openapi.json")["info"];
        var version = info["version"] as string;
        if (!Equals(health["service"], "didairot-paper-library") || !Equals(health["ready"], true) ||
            !Equals(info["title"], "Elementley") ||
            (version != "0.1.0" && version != "0.1.1" && version != "0.1.2"))
            throw new InvalidOperationException();

        var timer = Stopwatch.StartNew();
        while (timer.ElapsedMilliseconds < StopTimeoutMs)
        {
            if (process.HasExited) return;
            if (LegacyIdle(process))
            {
                var cpu = process.TotalProcessorTime;
                if (process.WaitForExit(1000)) return;
                process.Refresh();
                if (process.TotalProcessorTime == cpu && OwnsListener(process.Id) && LegacyIdle(process))
                {
                    if (!process.HasExited) process.Kill();
                    if (!process.WaitForExit(10000)) throw new TimeoutException();
                    return;
                }
            }
            else if (process.WaitForExit(1000)) return;
        }
        throw new TimeoutException();
    }

    private static void StopInFolder(string folder)
    {
        if (String.IsNullOrWhiteSpace(folder) || !Path.IsPathRooted(folder)) throw new ArgumentException();
        var root = Path.GetFullPath(folder);
        var python = Path.Combine(root, @"runtime\pythonw.exe");
        var bootstrap = Path.Combine(root, @"launcher\start_backend.py");
        var sid = WindowsIdentity.GetCurrent().User.Value;
        using (var search = new ManagementObjectSearcher(
            "SELECT * FROM Win32_Process WHERE Name='pythonw.exe'"))
        using (var rows = search.Get())
        foreach (ManagementObject row in rows)
        using (row)
        {
            if (!String.Equals(row["ExecutablePath"] as string, python, StringComparison.OrdinalIgnoreCase) ||
                !IsBootstrap(row["CommandLine"] as string, bootstrap)) continue;
            var owner = new object[1];
            if (Convert.ToUInt32(row.InvokeMethod("GetOwnerSid", owner)) != 0 || !Equals(owner[0], sid))
                throw new InvalidOperationException();
            Process process;
            try { process = Process.GetProcessById(Convert.ToInt32(row["ProcessId"])); }
            catch (ArgumentException) { continue; }
            using (process)
            {
                // Keep a handle and compare the creation timestamp against the WMI snapshot before acting.
                var handle = process.Handle;
                if (process.HasExited) continue;
                if (process.SessionId != Process.GetCurrentProcess().SessionId ||
                    Math.Abs((process.StartTime - ManagementDateTimeConverter.ToDateTime(
                        (string)row["CreationDate"])).TotalMilliseconds) > 2 ||
                    !String.Equals(process.MainModule.FileName, python, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException();
                try { StopInstalledProcess(process); }
                catch { if (!process.HasExited) throw; }
            }
        }
    }

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length != 3) return 1;
        try
        {
            using (var mutex = new Mutex(false, @"Local\Didairot.Elementley.Launcher"))
            {
                try { if (!mutex.WaitOne(TimeSpan.FromSeconds(45))) throw new TimeoutException(); }
                catch (AbandonedMutexException) { }
                try
                {
                    StopInFolder(args[0]);
                    if (!String.Equals(args[0], args[1], StringComparison.OrdinalIgnoreCase)) StopInFolder(args[1]);
                }
                finally { mutex.ReleaseMutex(); }
            }
            return 0;
        }
        catch
        {
            int level;
            if (Int32.TryParse(args[2], out level) && level >= 4)
                MessageBox.Show("Setup could not safely stop the Elementley background process. " +
                    "Let imports and synchronization finish, close Elementley and try again. " +
                    "If the issue persists, restart Windows and run setup before opening Elementley.",
                    "Elementley setup", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
    }
}
