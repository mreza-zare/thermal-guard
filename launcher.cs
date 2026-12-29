using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net.Sockets;
using System.Text;
using System.Threading;

internal static class Program
{
    private static int Main(string[] args)
    {
        Console.OutputEncoding = Encoding.UTF8;
        Console.Title = "Thermal Guard";

        string exeDir = AppDomain.CurrentDomain.BaseDirectory;
        string script = Path.Combine(exeDir, "cli.py");
        if (!File.Exists(script))
        {
            Console.Error.WriteLine("Error: cli.py not found in " + exeDir);
            PauseIfInteractive(args.Length == 0);
            return 1;
        }

        string python = FindPython();
        if (python == null)
        {
            Console.Error.WriteLine("Error: Python not found. Add python.exe to PATH or set THERMAL_GUARD_PYTHON.");
            PauseIfInteractive(args.Length == 0);
            return 1;
        }

        if (args.Length > 0)
        {
            string cmd = FindSubcommand(args);
            if (cmd == "status" || cmd == "watch")
            {
                EnsureLibreHardwareMonitor(waitReadyMs: 4000, quietIfRunning: true);
            }
            return RunCli(python, script, exeDir, args);
        }

        return RunMenu(python, script, exeDir);
    }

    private static int RunMenu(string python, string script, string exeDir)
    {
        while (true)
        {
            Console.WriteLine();
            Console.WriteLine("========================================");
            Console.WriteLine("  Thermal Guard");
            Console.WriteLine("========================================");
            Console.WriteLine("  1. Status (one-shot sensors snapshot)");
            Console.WriteLine("  2. Watch (active guard + prevent sleep)");
            Console.WriteLine("  3. Watch (dry-run, log only)");
            Console.WriteLine("  4. Report (summary of recorded logs)");
            Console.WriteLine("  5. Resume all suspended processes");
            Console.WriteLine("  6. Open LibreHardwareMonitor");
            Console.WriteLine("  0. Exit");
            Console.WriteLine("----------------------------------------");
            Console.Write("Select an option [1]: ");

            string choice = Console.ReadLine();
            if (choice == null)
            {
                return 0;
            }
            choice = choice.Trim();
            if (choice.Length == 0)
            {
                choice = "1";
            }

            string[] cmdArgs;
            bool isWatch = false;
            bool needsSensors = false;
            switch (choice)
            {
                case "1":
                    cmdArgs = new[] { "status" };
                    needsSensors = true;
                    break;
                case "2":
                    cmdArgs = new[] { "watch", "--prevent-sleep" };
                    isWatch = true;
                    needsSensors = true;
                    break;
                case "3":
                    cmdArgs = new[] { "watch", "--dry-run" };
                    isWatch = true;
                    needsSensors = true;
                    break;
                case "4":
                    cmdArgs = new[] { "report" };
                    break;
                case "5":
                    cmdArgs = new[] { "resume-all" };
                    break;
                case "6":
                    Console.WriteLine();
                    EnsureLibreHardwareMonitor(waitReadyMs: 4000, quietIfRunning: false);
                    PauseIfInteractive(true);
                    continue;
                case "0":
                    return 0;
                default:
                    Console.WriteLine("Invalid option.");
                    continue;
            }

            Console.WriteLine();
            if (needsSensors)
            {
                EnsureLibreHardwareMonitor(waitReadyMs: 4000, quietIfRunning: true);
            }
            if (isWatch)
            {
                Console.WriteLine("Press Ctrl+C to stop safely (suspended processes will resume).");
                Console.WriteLine();
            }

            int code = RunCli(python, script, exeDir, cmdArgs);
            if (code != 0)
            {
                Console.WriteLine("Exited with code " + code + ".");
            }
            PauseIfInteractive(true);
        }
    }

    private static int RunCli(string python, string script, string exeDir, string[] args)
    {
        var argBuilder = new StringBuilder();
        argBuilder.Append("-u ");
        argBuilder.Append(QuoteArg(script));
        foreach (string arg in args)
        {
            argBuilder.Append(' ');
            argBuilder.Append(QuoteArg(arg));
        }

        ConsoleCancelEventHandler ignoreCancel = (sender, e) => { e.Cancel = true; };
        Console.CancelKeyPress += ignoreCancel;
        try
        {
            var info = new ProcessStartInfo
            {
                FileName = python,
                Arguments = argBuilder.ToString(),
                WorkingDirectory = exeDir,
                UseShellExecute = false,
                CreateNoWindow = false
            };
            info.EnvironmentVariables["PYTHONUTF8"] = "1";
            info.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";

            using (Process proc = Process.Start(info))
            {
                if (proc == null)
                {
                    Console.Error.WriteLine("Error: failed to start Python process.");
                    return 1;
                }
                proc.WaitForExit();
                return proc.ExitCode;
            }
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine("Error launching Thermal Guard: " + ex.Message);
            return 1;
        }
        finally
        {
            Console.CancelKeyPress -= ignoreCancel;
        }
    }

    private static string FindSubcommand(string[] args)
    {
        for (int i = 0; i < args.Length; i++)
        {
            string a = args[i].Trim();
            if (a == "--config")
            {
                i++;
                continue;
            }
            if (a.StartsWith("-"))
            {
                continue;
            }
            return a.ToLowerInvariant();
        }
        return "";
    }

    private static void EnsureLibreHardwareMonitor(int waitReadyMs, bool quietIfRunning)
    {
        if (IsLoopbackPortOpen(8085, 250))
        {
            if (!quietIfRunning)
            {
                Console.WriteLine("LibreHardwareMonitor is already active on 127.0.0.1:8085.");
            }
            return;
        }

        try
        {
            if (Process.GetProcessesByName("LibreHardwareMonitor").Length > 0)
            {
                if (!quietIfRunning)
                {
                    Console.WriteLine("LibreHardwareMonitor is already running.");
                }
                return;
            }
        }
        catch
        {
        }

        string lhmExe = FindLibreHardwareMonitor();
        if (lhmExe == null)
        {
            if (!quietIfRunning)
            {
                Console.WriteLine("LibreHardwareMonitor.exe not found. Set THERMAL_GUARD_LHM_EXE or install via winget.");
            }
            return;
        }

        try
        {
            Console.WriteLine("Starting LibreHardwareMonitor...");
            var info = new ProcessStartInfo
            {
                FileName = lhmExe,
                WorkingDirectory = Path.GetDirectoryName(lhmExe),
                UseShellExecute = true
            };
            Process.Start(info);
        }
        catch (Exception ex)
        {
            Console.WriteLine("Could not start LibreHardwareMonitor: " + ex.Message);
            return;
        }

        int waited = 0;
        while (waited < waitReadyMs)
        {
            if (IsLoopbackPortOpen(8085, 250))
            {
                return;
            }
            Thread.Sleep(250);
            waited += 250;
        }
    }

    private static bool IsLoopbackPortOpen(int port, int timeoutMs)
    {
        try
        {
            using (var client = new TcpClient())
            {
                IAsyncResult ar = client.BeginConnect("127.0.0.1", port, null, null);
                bool ok = ar.AsyncWaitHandle.WaitOne(timeoutMs);
                if (!ok)
                {
                    return false;
                }
                client.EndConnect(ar);
                return true;
            }
        }
        catch
        {
            return false;
        }
    }

    private static string FindLibreHardwareMonitor()
    {
        string env = Environment.GetEnvironmentVariable("THERMAL_GUARD_LHM_EXE");
        if (!string.IsNullOrEmpty(env) && File.Exists(env))
        {
            return env;
        }

        string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (string dir in pathEnv.Split(';'))
        {
            string clean = dir.Trim().Trim('"');
            if (clean.Length == 0)
            {
                continue;
            }
            try
            {
                string candidate = Path.Combine(clean, "LibreHardwareMonitor.exe");
                if (File.Exists(candidate))
                {
                    return candidate;
                }
            }
            catch
            {
            }
        }

        string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        if (!string.IsNullOrEmpty(localAppData))
        {
            string wgPkgs = Path.Combine(localAppData, "Microsoft", "WinGet", "Packages");
            if (Directory.Exists(wgPkgs))
            {
                try
                {
                    string[] dirs = Directory.GetDirectories(wgPkgs, "LibreHardwareMonitor*");
                    Array.Sort(dirs);
                    Array.Reverse(dirs);
                    foreach (string d in dirs)
                    {
                        string candidate = Path.Combine(d, "LibreHardwareMonitor.exe");
                        if (File.Exists(candidate))
                        {
                            return candidate;
                        }
                    }
                }
                catch
                {
                }
            }
        }

        string[] fixedPaths = new[]
        {
            @"C:\Program Files\LibreHardwareMonitor\LibreHardwareMonitor.exe",
            @"C:\Program Files (x86)\LibreHardwareMonitor\LibreHardwareMonitor.exe"
        };
        foreach (string p in fixedPaths)
        {
            if (File.Exists(p))
            {
                return p;
            }
        }
        return null;
    }

    private static string FindPython()
    {
        string env = Environment.GetEnvironmentVariable("THERMAL_GUARD_PYTHON");
        if (!string.IsNullOrEmpty(env) && File.Exists(env))
        {
            return env;
        }

        string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (string dir in pathEnv.Split(';'))
        {
            string clean = dir.Trim().Trim('"');
            if (clean.Length == 0 || clean.IndexOf(@"\Microsoft\WindowsApps", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                continue;
            }
            try
            {
                string candidate = Path.Combine(clean, "python.exe");
                if (File.Exists(candidate))
                {
                    return candidate;
                }
            }
            catch
            {
            }
        }

        var fallbacks = new List<string>
        {
            @"C:\Python314\python.exe",
            @"C:\Python313\python.exe",
            @"C:\Python312\python.exe",
            @"C:\Python311\python.exe",
            @"C:\Python310\python.exe"
        };

        string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        if (!string.IsNullOrEmpty(localAppData))
        {
            string pyRoot = Path.Combine(localAppData, "Programs", "Python");
            if (Directory.Exists(pyRoot))
            {
                try
                {
                    string[] dirs = Directory.GetDirectories(pyRoot, "Python3*");
                    Array.Sort(dirs);
                    Array.Reverse(dirs);
                    foreach (string d in dirs)
                    {
                        fallbacks.Add(Path.Combine(d, "python.exe"));
                    }
                }
                catch
                {
                }
            }
        }

        foreach (string path in fallbacks)
        {
            if (File.Exists(path))
            {
                return path;
            }
        }
        return null;
    }

    private static string QuoteArg(string arg)
    {
        if (string.IsNullOrEmpty(arg))
        {
            return "\"\"";
        }
        var sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        foreach (char c in arg)
        {
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                sb.Append('\\', backslashes);
                sb.Append(c);
                backslashes = 0;
            }
        }
        sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }

    private static void PauseIfInteractive(bool pause)
    {
        if (!pause)
        {
            return;
        }
        Console.WriteLine();
        Console.Write("Press Enter to continue...");
        Console.ReadLine();
    }
}
