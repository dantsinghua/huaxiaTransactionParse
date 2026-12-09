using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Windows.Forms;

[assembly: AssemblyTitle("华夏交易员端")]
[assembly: AssemblyProduct("华夏交易员端")]
[assembly: AssemblyDescription("企点客户端工作台")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

static class Program {
    [DllImport("shell32.dll", CharSet=CharSet.Unicode)]
    static extern int SetCurrentProcessExplicitAppUserModelID(string label);

    [STAThread]
    static int Main() {
        try {
            SetCurrentProcessExplicitAppUserModelID("Huaxia.Qidian.Trader");
            var home = AppDomain.CurrentDomain.BaseDirectory;
            var interpreter = Path.Combine(home, @"runtime\pythonw.exe");
            var entry = Path.Combine(home, @"app\client.py");
            if (!File.Exists(interpreter) || !File.Exists(entry)) {
                MessageBox.Show("缺少程序文件，请使用完整安装包修复。", "华夏交易员端", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
            Process.Start(new ProcessStartInfo {
                FileName = interpreter, Arguments = "-IB \"" + entry + "\"",
                WorkingDirectory = home, UseShellExecute = false, CreateNoWindow = true
            });
            return 0;
        } catch (Exception e) {
            MessageBox.Show("启动失败（" + e.GetType().Name + "）。", "华夏交易员端", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
