using System;
using System.Text;
using System.Runtime.InteropServices;
[StructLayout(LayoutKind.Sequential)]
public struct WCRECT { public int Left; public int Top; public int Right; public int Bottom; }
[StructLayout(LayoutKind.Sequential)]
public struct WPOINT { public int X; public int Y; }
[StructLayout(LayoutKind.Sequential)]
public struct WPLACE {
    public int length;
    public int flags;
    public int showCmd;
    public WPOINT ptMin;
    public WPOINT ptMax;
    public WCRECT rcNormal;
}
// 后台服务/沙箱进程里 Get-Process 的 MainWindowHandle 恒为 0（实测本机所有进程都是 0），
// 所以不能靠它判断「微信有没有窗口」。这里自己 EnumWindows 按 PID 找。
public static class WFind {
    public delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder s, int n);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassNameW(IntPtr hWnd, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out WCRECT r);
    public static IntPtr FirstByPids(int[] pids) {
        var set = new System.Collections.Generic.HashSet<uint>();
        foreach (var p in pids) set.Add((uint)p);
        IntPtr found = IntPtr.Zero;
        EnumWindows((h, l) => {
            if (!IsWindowVisible(h)) return true;
            uint pid; GetWindowThreadProcessId(h, out pid);
            if (!set.Contains(pid)) return true;
            var cn = new StringBuilder(300);
            GetClassNameW(h, cn, 300);
            string cls = cn.ToString();
            if (cls.IndexOf("Tray", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("Tooltip", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("MessageWindow", StringComparison.OrdinalIgnoreCase) >= 0) return true;
            WCRECT r; if (!GetWindowRect(h, out r)) return true;
            // 跳过托盘/隐藏宿主那种 0×0 或极小的窗口
            if (r.Right - r.Left < 200 || r.Bottom - r.Top < 200) return true;
            found = h;
            return false;
        }, IntPtr.Zero);
        return found;
    }
    // 微信 4.x 的主进程对某些会话不可见（Get-Process 只能看到 WeChatAppEx），
    // 按进程名永远找不到窗口，所以再给一条「按标题找」的路。
    public static IntPtr FirstByTitles(string[] needles) {
        IntPtr found = IntPtr.Zero;
        EnumWindows((h, l) => {
            if (!IsWindowVisible(h)) return true;
            var sb = new StringBuilder(300);
            GetWindowTextW(h, sb, 300);
            if (sb.Length == 0) return true;
            string t = sb.ToString();
            bool hit = false;
            foreach (var n in needles) {
                if (t.IndexOf(n, StringComparison.OrdinalIgnoreCase) >= 0) { hit = true; break; }
            }
            if (!hit) return true;
            WCRECT r; if (!GetWindowRect(h, out r)) return true;
            if (r.Right - r.Left < 200 || r.Bottom - r.Top < 200) return true;
            found = h;
            return false;
        }, IntPtr.Zero);
        return found;
    }

    // 登录小窗、托盘提示窗也会命中标题/PID，先到先得会挑错；这里挑「面积最大的可见窗口」。
    public static IntPtr LargestByPids(int[] pids) {
        var set = new System.Collections.Generic.HashSet<uint>();
        foreach (var p in pids) set.Add((uint)p);
        IntPtr best = IntPtr.Zero;
        long bestArea = 0;
        EnumWindows((h, l) => {
            if (!IsWindowVisible(h)) return true;
            uint pid; GetWindowThreadProcessId(h, out pid);
            if (!set.Contains(pid)) return true;
            var cn = new StringBuilder(300);
            GetClassNameW(h, cn, 300);
            string cls = cn.ToString();
            if (cls.IndexOf("Tray", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("Tooltip", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("MessageWindow", StringComparison.OrdinalIgnoreCase) >= 0) return true;
            WCRECT r; if (!GetWindowRect(h, out r)) return true;
            long w = r.Right - r.Left, ht = r.Bottom - r.Top;
            if (w < 200 || ht < 200) return true;
            if (w * ht > bestArea) { bestArea = w * ht; best = h; }
            return true;
        }, IntPtr.Zero);
        return best;
    }

    public static IntPtr LargestByTitles(string[] needles) {
        IntPtr best = IntPtr.Zero;
        long bestArea = 0;
        EnumWindows((h, l) => {
            if (!IsWindowVisible(h)) return true;
            var sb = new StringBuilder(300);
            GetWindowTextW(h, sb, 300);
            if (sb.Length == 0) return true;
            string t = sb.ToString();
            bool hit = false;
            foreach (var n in needles) {
                if (t.IndexOf(n, StringComparison.OrdinalIgnoreCase) >= 0) { hit = true; break; }
            }
            if (!hit) return true;
            WCRECT r; if (!GetWindowRect(h, out r)) return true;
            long w = r.Right - r.Left, ht = r.Bottom - r.Top;
            if (w < 200 || ht < 200) return true;
            if (w * ht > bestArea) { bestArea = w * ht; best = h; }
            return true;
        }, IntPtr.Zero);
        return best;
    }

    // 微信收进托盘时没有「可见」窗口，但进程还在、窗口也还在（隐藏/最小化）。
    // 这里按 PID 把不可见窗口也纳入候选，挑面积最大的那个并恢复出来。
    public static IntPtr FindOrRestoreByPids(int[] pids) {
        var set = new System.Collections.Generic.HashSet<uint>();
        foreach (var p in pids) set.Add((uint)p);
        IntPtr best = IntPtr.Zero;
        long bestArea = 0;
        EnumWindows((h, l) => {
            uint pid; GetWindowThreadProcessId(h, out pid);
            if (!set.Contains(pid)) return true;
            var cn = new StringBuilder(300);
            GetClassNameW(h, cn, 300);
            string cls = cn.ToString();
            if (cls.IndexOf("Tray", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("Tooltip", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("MessageWindow", StringComparison.OrdinalIgnoreCase) >= 0) return true;
            long w, ht;
            WCRECT r;
            if (!IsWindowVisible(h) || IsIconic(h)) {
                var pl = new WPLACE();
                pl.length = System.Runtime.InteropServices.Marshal.SizeOf(typeof(WPLACE));
                if (WCap.GetWindowPlacement(h, ref pl)) {
                    w = pl.rcNormal.Right - pl.rcNormal.Left;
                    ht = pl.rcNormal.Bottom - pl.rcNormal.Top;
                } else { WCRECT rr; if (!GetWindowRect(h, out rr)) return true;
                         w = rr.Right - rr.Left; ht = rr.Bottom - rr.Top; }
            } else {
                if (!GetWindowRect(h, out r)) return true;
                w = r.Right - r.Left; ht = r.Bottom - r.Top;
            }
            if (w < 200 || ht < 200) return true;
            if (w * ht > bestArea) { bestArea = w * ht; best = h; }
            return true;
        }, IntPtr.Zero);
        if (best != IntPtr.Zero && !IsWindowVisible(best)) {
            WCap.ShowWindow(best, 9);          // SW_RESTORE
            System.Threading.Thread.Sleep(250);
            WCap.SetForegroundWindow(best);
        }
        return best;
    }

    public static IntPtr FindOrRestoreByTitles(string[] needles) {
        IntPtr best = IntPtr.Zero;
        long bestArea = 0;
        EnumWindows((h, l) => {
            var sb = new StringBuilder(300);
            GetWindowTextW(h, sb, 300);
            if (sb.Length == 0) return true;
            string t = sb.ToString();
            bool hit = false;
            foreach (var n in needles) {
                if (t.IndexOf(n, StringComparison.OrdinalIgnoreCase) >= 0) { hit = true; break; }
            }
            if (!hit) return true;
            long w, ht;
            WCRECT r;
            if (!IsWindowVisible(h) || IsIconic(h)) {
                var pl = new WPLACE();
                pl.length = System.Runtime.InteropServices.Marshal.SizeOf(typeof(WPLACE));
                if (WCap.GetWindowPlacement(h, ref pl)) {
                    w = pl.rcNormal.Right - pl.rcNormal.Left;
                    ht = pl.rcNormal.Bottom - pl.rcNormal.Top;
                } else { WCRECT rr; if (!GetWindowRect(h, out rr)) return true;
                         w = rr.Right - rr.Left; ht = rr.Bottom - rr.Top; }
            } else {
                if (!GetWindowRect(h, out r)) return true;
                w = r.Right - r.Left; ht = r.Bottom - r.Top;
            }
            if (w < 200 || ht < 200) return true;
            if (w * ht > bestArea) { bestArea = w * ht; best = h; }
            return true;
        }, IntPtr.Zero);
        if (best != IntPtr.Zero && !IsWindowVisible(best)) {
            WCap.ShowWindow(best, 9);
            System.Threading.Thread.Sleep(250);
            WCap.SetForegroundWindow(best);
        }
        return best;
    }
}
public static class WCap {
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out WCRECT lpRect);
    [DllImport("user32.dll")] public static extern bool GetWindowPlacement(IntPtr hWnd, ref WPLACE lpPlacement);
    [DllImport("user32.dll")] public static extern bool SetWindowPlacement(IntPtr hWnd, ref WPLACE lpPlacement);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, int dx, int dy, int dwData, UIntPtr dwExtraInfo);
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] public static extern int GetSystemMetrics(int index);
    // ShowWindow(SW_MAXIMIZE) 对某些无边框窗口无效（窗口还原后尺寸没变），
    // 这里直接用 SetWindowPos 铺满主屏，并回报实际尺寸，供后面裁标题用。
    public static bool FillScreen(IntPtr h) {
        int w = GetSystemMetrics(0);
        int hgt = GetSystemMetrics(1);
        if (w < 400 || hgt < 300) return false;
        return SetWindowPos(h, IntPtr.Zero, 0, 0, w, hgt, 0x0040); // SWP_SHOWWINDOW
    }
    [DllImport("user32.dll")] static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
    // 微信 4.x 收进托盘后不保留可见主窗；发一次全局热键 Ctrl+Alt+W 让它自己把主窗叫出来。
    public static void WeChatHotkey() {
        keybd_event(0x11, 0, 0, UIntPtr.Zero);          // Ctrl down
        keybd_event(0x12, 0, 0, UIntPtr.Zero);          // Alt down
        keybd_event(0x57, 0, 0, UIntPtr.Zero);          // W down
        keybd_event(0x57, 0, 0x0002, UIntPtr.Zero);     // W up
        keybd_event(0x12, 0, 0x0002, UIntPtr.Zero);     // Alt up
        keybd_event(0x11, 0, 0x0002, UIntPtr.Zero);     // Ctrl up
    }
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    // SetForegroundWindow 在「调用方不是前台进程」时会被 Windows 静默拒绝，所以这里
    // 先 AttachThreadInput 到当前前台线程再置前，重试 3 次，并返回是否真的成了前台。
    public static bool Focus(IntPtr h) {
        for (int i = 0; i < 3; i++) {
            ShowWindow(h, 9);              // SW_RESTORE
            BringWindowToTop(h);
            SetForegroundWindow(h);
            if (GetForegroundWindow() == h) return true;
            uint fgPid;
            IntPtr fg = GetForegroundWindow();
            uint fgTid = GetWindowThreadProcessId(fg, out fgPid);
            uint myTid = GetCurrentThreadId();
            if (fgTid != 0 && fgTid != myTid) {
                AttachThreadInput(myTid, fgTid, true);
                BringWindowToTop(h);
                SetForegroundWindow(h);
                AttachThreadInput(myTid, fgTid, false);
            }
            if (GetForegroundWindow() == h) return true;
            System.Threading.Thread.Sleep(150);
        }
        return GetForegroundWindow() == h;
    }
}