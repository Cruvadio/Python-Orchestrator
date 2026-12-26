using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class Launcher
{
    [STAThread]
    static int Main()
    {
        const string title = "Python Orchestrator";
        string root = AppDomain.CurrentDomain.BaseDirectory;
        string python = Path.Combine(root, @".orchestrator\gui-tools\python-task-orchestrator\Scripts\pythonw.exe");
        string profile = Path.Combine(root, @".orchestrator\deepseek-live");
        string config = Path.Combine(profile, "orchestrator.json");
        try
        {
            foreach (string path in new[] { python, Path.Combine(root, "orchestrator_gui.py"), config })
                if (!File.Exists(path))
                    throw new FileNotFoundException("Не найден файл\n" + path +
                        "\n\nЗапустите приложение из корня проекта с настроенным окружением GUI.");

            var start = new ProcessStartInfo
            {
                FileName = python,
                WorkingDirectory = root,
                Arguments = "-E -s -m orchestrator_gui --config \"" + config +
                    "\" --opencode-profile \"" + Path.Combine(profile, "opencode-profile") + "\"",
                UseShellExecute = false,
                CreateNoWindow = true
            };
            using (Process client = Process.Start(start))
            {
                client.WaitForExit();
                if (client.ExitCode == 1)
                    throw new InvalidOperationException("Не удалось запустить интерфейс. Проверьте установку зависимостей mcp и Tkinter.");
                return client.ExitCode;
            }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, title, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
