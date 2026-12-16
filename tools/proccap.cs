// proccap: 特定のアプリ(プロセスツリー)が出している音だけを取り込み、標準出力へ生の PCM(48000Hz / 2ch / s16le)で流す。
// Windows 10 2004 以降の「プロセス単位のループバック」(ActivateAudioInterfaceAsync)を使う。
//
// 使い方:  proccap.exe --exe Spotify.exe     (そのアプリが起動していなければ、起動するまで待つ)
//          proccap.exe --pid 1234
//          proccap.exe --list                 (音を出しているアプリ候補ではなく、起動中の実行ファイル名の一覧)
// 標準出力: PCM。標準エラー: 状態の行("ready pid=…" / "waiting" / "error …")。
//          proccap.exe --route-state         (出力機器と、音のセッションの一覧。「PC では鳴らさない」用)
//          proccap.exe --route <機器ID|default> <pid>...   (アプリの出力先を移す / 既定に戻す)
//          proccap.exe --mute <機器ID> 1|0   (出力機器のミュート / 解除)
//          proccap.exe --watch sessions|route-state <ミリ秒>   (起動したまま、その間隔で --sessions / --route-state と同じ一覧を出す。
//                                             1 回分の終わりに "." の行。失敗した回は "!"。標準入力が閉じたら終わる)
// ビルド: build.ps1 が、Windows 標準の csc.exe(C# 5)でコンパイルし、bin\proccap.exe にする。
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;

static class ProcCap
{
    const int RATE = 48000, CH = 2, BITS = 16;

    // ---- COM ----
    [ComImport, Guid("41D949AB-9862-444A-80F6-C261334DA5EB"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IActivateAudioInterfaceCompletionHandler
    {
        void ActivateCompleted(IActivateAudioInterfaceAsyncOperation op);
    }

    [ComImport, Guid("72A22D78-CDE4-431D-B8CC-843A71199B6D"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IActivateAudioInterfaceAsyncOperation
    {
        void GetActivateResult(out int activateResult, [MarshalAs(UnmanagedType.IUnknown)] out object activatedInterface);
    }

    [ComImport, Guid("94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAgileObject { }

    [ComImport, Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioClient
    {
        [PreserveSig] int Initialize(int shareMode, uint streamFlags, long hnsBufferDuration, long hnsPeriodicity, IntPtr pFormat, IntPtr audioSessionGuid);
        [PreserveSig] int GetBufferSize(out uint n);
        [PreserveSig] int GetStreamLatency(out long l);
        [PreserveSig] int GetCurrentPadding(out uint p);
        [PreserveSig] int IsFormatSupported(int shareMode, IntPtr fmt, out IntPtr closest);
        [PreserveSig] int GetMixFormat(out IntPtr fmt);
        [PreserveSig] int GetDevicePeriod(out long def, out long min);
        [PreserveSig] int Start();
        [PreserveSig] int Stop();
        [PreserveSig] int Reset();
        [PreserveSig] int SetEventHandle(IntPtr h);
        [PreserveSig] int GetService(ref Guid riid, [MarshalAs(UnmanagedType.IUnknown)] out object ppv);
    }

    [ComImport, Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioCaptureClient
    {
        [PreserveSig] int GetBuffer(out IntPtr data, out uint frames, out uint flags, out ulong devPos, out ulong qpcPos);
        [PreserveSig] int ReleaseBuffer(uint frames);
        [PreserveSig] int GetNextPacketSize(out uint frames);
    }

    [DllImport("Mmdevapi.dll", ExactSpelling = true, PreserveSig = false)]
    static extern void ActivateAudioInterfaceAsync(
        [MarshalAs(UnmanagedType.LPWStr)] string deviceInterfacePath,
        [MarshalAs(UnmanagedType.LPStruct)] Guid riid,
        IntPtr activationParams,
        IActivateAudioInterfaceCompletionHandler completionHandler,
        out IActivateAudioInterfaceAsyncOperation activationOperation);

    class Handler : IActivateAudioInterfaceCompletionHandler, IAgileObject
    {
        public readonly ManualResetEvent Done = new ManualResetEvent(false);
        public int Hr = -1;
        public object Iface;
        public void ActivateCompleted(IActivateAudioInterfaceAsyncOperation op)
        {
            try { op.GetActivateResult(out Hr, out Iface); }
            catch (Exception) { Hr = -2; }
            Done.Set();
        }
    }

    // ---- プロセス一覧 ----
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct PROCESSENTRY32
    {
        public uint dwSize, cntUsage, th32ProcessID;
        public IntPtr th32DefaultHeapID;
        public uint th32ModuleID, cntThreads, th32ParentProcessID;
        public int pcPriClassBase;
        public uint dwFlags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string szExeFile;
    }
    [DllImport("kernel32.dll")] static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool Process32FirstW(IntPtr h, ref PROCESSENTRY32 e);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool Process32NextW(IntPtr h, ref PROCESSENTRY32 e);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);

    static List<PROCESSENTRY32> Snapshot()
    {
        var list = new List<PROCESSENTRY32>();
        IntPtr h = CreateToolhelp32Snapshot(2, 0);   // TH32CS_SNAPPROCESS
        if (h == IntPtr.Zero || h == new IntPtr(-1)) return list;
        try
        {
            var e = new PROCESSENTRY32();
            e.dwSize = (uint)Marshal.SizeOf(typeof(PROCESSENTRY32));
            if (Process32FirstW(h, ref e))
            {
                do { list.Add(e); } while (Process32NextW(h, ref e));
            }
        }
        finally { CloseHandle(h); }
        return list;
    }

    // 同じ名前のプロセスのうち、親が同じ名前ではないもの(=ツリーの根)。
    static int FindRoot(string exe)
    {
        var all = Snapshot();
        var same = new List<PROCESSENTRY32>();
        foreach (var p in all)
            if (string.Equals(p.szExeFile, exe, StringComparison.OrdinalIgnoreCase)) same.Add(p);
        var ids = new HashSet<uint>();
        foreach (var p in same) ids.Add(p.th32ProcessID);
        foreach (var p in same)
            if (!ids.Contains(p.th32ParentProcessID)) return (int)p.th32ProcessID;
        return same.Count > 0 ? (int)same[0].th32ProcessID : 0;
    }

    // プロセスが生きているか。ハンドルを開かずに、プロセスの一覧で調べる
    // (ゲームの不正対策ソフトは、ゲームのプロセスへのハンドルを監視するので、プロセスを ID で開く .NET の関数は使わない)。
    static bool Alive(int pid)
    {
        foreach (var p in Snapshot()) if (p.th32ProcessID == (uint)pid) return true;
        return false;
    }

    static void Log(string s)
    {
        try { Console.Error.WriteLine(s); Console.Error.Flush(); } catch (Exception) { }
    }

    // ---- 取り込み ----
    static IAudioClient Activate(int pid)
    {
        // AUDIOCLIENT_ACTIVATION_PARAMS { type=1(PROCESS_LOOPBACK), pid, mode=0(INCLUDE_TARGET_PROCESS_TREE) } を、VT_BLOB の PROPVARIANT で渡す
        IntPtr prm = Marshal.AllocHGlobal(12);
        Marshal.WriteInt32(prm, 0, 1);
        Marshal.WriteInt32(prm, 4, pid);
        Marshal.WriteInt32(prm, 8, 0);
        int pvSize = IntPtr.Size == 8 ? 24 : 16;
        IntPtr pv = Marshal.AllocHGlobal(pvSize);
        for (int i = 0; i < pvSize; i++) Marshal.WriteByte(pv, i, 0);
        Marshal.WriteInt16(pv, 0, 0x41);                 // VT_BLOB
        Marshal.WriteInt32(pv, 8, 12);                   // cbSize
        Marshal.WriteIntPtr(pv, IntPtr.Size == 8 ? 16 : 12, prm);   // pBlobData
        try
        {
            var h = new Handler();
            IActivateAudioInterfaceAsyncOperation op;
            ActivateAudioInterfaceAsync("VAD\\Process_Loopback", typeof(IAudioClient).GUID, pv, h, out op);
            if (!h.Done.WaitOne(5000)) throw new Exception("activation timeout");
            if (h.Hr < 0) throw new Exception("activation failed 0x" + h.Hr.ToString("X8"));
            return (IAudioClient)h.Iface;
        }
        finally
        {
            Marshal.FreeHGlobal(pv);
            Marshal.FreeHGlobal(prm);
        }
    }

    // 戻り値: false = 出力先(親プロセス)が閉じた。true = 対象のプロセスが終了した(再探索する)
    static bool Capture(int pid, Stream stdout)
    {
        IAudioClient client = Activate(pid);
        // WAVEFORMATEX
        IntPtr fmt = Marshal.AllocHGlobal(18);
        Marshal.WriteInt16(fmt, 0, 1);                                   // PCM
        Marshal.WriteInt16(fmt, 2, (short)CH);
        Marshal.WriteInt32(fmt, 4, RATE);
        Marshal.WriteInt32(fmt, 8, RATE * CH * BITS / 8);
        Marshal.WriteInt16(fmt, 12, (short)(CH * BITS / 8));
        Marshal.WriteInt16(fmt, 14, (short)BITS);
        Marshal.WriteInt16(fmt, 16, 0);
        try
        {
            // LOOPBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY
            uint flags = 0x00020000u | 0x80000000u | 0x08000000u;
            int hr = client.Initialize(0, flags, 2000000, 0, fmt, IntPtr.Zero);   // バッファは 200ms
            if (hr < 0) throw new Exception("Initialize 0x" + hr.ToString("X8"));
        }
        finally { Marshal.FreeHGlobal(fmt); }

        Guid gCap = typeof(IAudioCaptureClient).GUID;
        object o;
        int hr2 = client.GetService(ref gCap, out o);
        if (hr2 < 0) throw new Exception("GetService 0x" + hr2.ToString("X8"));
        var cap = (IAudioCaptureClient)o;
        int hr3 = client.Start();
        if (hr3 < 0) throw new Exception("Start 0x" + hr3.ToString("X8"));
        Log("ready pid=" + pid);

        int frameBytes = CH * BITS / 8;
        byte[] buf = new byte[0];
        int lastCheck = Environment.TickCount;
        try
        {
            while (true)
            {
                uint n;
                int r = cap.GetNextPacketSize(out n);
                if (r < 0) return true;
                while (n > 0)
                {
                    IntPtr data; uint frames, fl; ulong dp, qp;
                    if (cap.GetBuffer(out data, out frames, out fl, out dp, out qp) < 0) return true;
                    int bytes = (int)frames * frameBytes;
                    if (buf.Length < bytes) buf = new byte[bytes];
                    if ((fl & 2) != 0) Array.Clear(buf, 0, bytes);        // AUDCLNT_BUFFERFLAGS_SILENT
                    else Marshal.Copy(data, buf, 0, bytes);
                    cap.ReleaseBuffer(frames);
                    try { stdout.Write(buf, 0, bytes); stdout.Flush(); }
                    catch (IOException) { return false; }
                    if (cap.GetNextPacketSize(out n) < 0) return true;
                }
                Thread.Sleep(10);
                if (Environment.TickCount - lastCheck > 1000)
                {
                    lastCheck = Environment.TickCount;
                    if (!Alive(pid)) return true;
                }
            }
        }
        finally
        {
            try { client.Stop(); } catch (Exception) { }
        }
    }

    // ---- 音を出しているアプリの一覧(Windows の「音量ミキサー」と同じ情報: オーディオセッション) ----
    [ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class MMDeviceEnumeratorClass { }

    [ComImport, Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDeviceEnumerator
    {
        [PreserveSig] int EnumAudioEndpoints(int dataFlow, int stateMask, out IMMDeviceCollection devices);
        [PreserveSig] int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice device);
        [PreserveSig] int GetDevice([MarshalAs(UnmanagedType.LPWStr)] string id, out IMMDevice device);
        [PreserveSig] int RegisterEndpointNotificationCallback(IntPtr client);
        [PreserveSig] int UnregisterEndpointNotificationCallback(IntPtr client);
    }

    [ComImport, Guid("0BD7A1BE-7A1A-44DB-8397-CC5392387B5E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDeviceCollection
    {
        [PreserveSig] int GetCount(out uint count);
        [PreserveSig] int Item(uint index, out IMMDevice device);
    }

    [ComImport, Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDevice
    {
        [PreserveSig] int Activate(ref Guid iid, int clsCtx, IntPtr activationParams, [MarshalAs(UnmanagedType.IUnknown)] out object iface);
        [PreserveSig] int OpenPropertyStore(int access, out IPropertyStore props);
        [PreserveSig] int GetId([MarshalAs(UnmanagedType.LPWStr)] out string id);
    }

    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyStore
    {
        [PreserveSig] int GetCount(out uint n);
        [PreserveSig] int GetAt(uint i, out PropKey k);
        [PreserveSig] int GetValue(ref PropKey k, out PropVar v);
    }
    [StructLayout(LayoutKind.Sequential)] struct PropKey { public Guid fmtid; public int pid; }
    [StructLayout(LayoutKind.Sequential)] struct PropVar { public short vt; short r1, r2, r3; public IntPtr p; IntPtr p2; }

    [ComImport, Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioEndpointVolume
    {
        [PreserveSig] int RegisterControlChangeNotify(IntPtr n);
        [PreserveSig] int UnregisterControlChangeNotify(IntPtr n);
        [PreserveSig] int GetChannelCount(out uint n);
        [PreserveSig] int SetMasterVolumeLevel(float db, ref Guid ctx);
        [PreserveSig] int SetMasterVolumeLevelScalar(float v, ref Guid ctx);
        [PreserveSig] int GetMasterVolumeLevel(out float db);
        [PreserveSig] int GetMasterVolumeLevelScalar(out float v);
        [PreserveSig] int SetChannelVolumeLevel(uint ch, float db, ref Guid ctx);
        [PreserveSig] int SetChannelVolumeLevelScalar(uint ch, float v, ref Guid ctx);
        [PreserveSig] int GetChannelVolumeLevel(uint ch, out float db);
        [PreserveSig] int GetChannelVolumeLevelScalar(uint ch, out float v);
        [PreserveSig] int SetMute(bool mute, ref Guid ctx);
        [PreserveSig] int GetMute(out bool mute);
    }

    [ComImport, Guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioSessionManager2
    {
        [PreserveSig] int GetAudioSessionControl(IntPtr groupId, uint flags, out IntPtr ctl);
        [PreserveSig] int GetSimpleAudioVolume(IntPtr groupId, uint flags, out IntPtr vol);
        [PreserveSig] int GetSessionEnumerator(out IAudioSessionEnumerator e);
    }

    [ComImport, Guid("E2F5BB11-0570-40CA-ACDD-3AA01277DEE8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioSessionEnumerator
    {
        [PreserveSig] int GetCount(out int count);
        [PreserveSig] int GetSession(int index, out IAudioSessionControl2 session);
    }

    [ComImport, Guid("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioSessionControl2
    {
        // IAudioSessionControl のメソッド(順番を、そのまま)
        [PreserveSig] int GetState(out int state);
        [PreserveSig] int GetDisplayName([MarshalAs(UnmanagedType.LPWStr)] out string name);
        [PreserveSig] int SetDisplayName([MarshalAs(UnmanagedType.LPWStr)] string name, ref Guid ctx);
        [PreserveSig] int GetIconPath([MarshalAs(UnmanagedType.LPWStr)] out string path);
        [PreserveSig] int SetIconPath([MarshalAs(UnmanagedType.LPWStr)] string path, ref Guid ctx);
        [PreserveSig] int GetGroupingParam(out Guid g);
        [PreserveSig] int SetGroupingParam(ref Guid g, ref Guid ctx);
        [PreserveSig] int RegisterAudioSessionNotification(IntPtr n);
        [PreserveSig] int UnregisterAudioSessionNotification(IntPtr n);
        // IAudioSessionControl2 のメソッド
        [PreserveSig] int GetSessionIdentifier([MarshalAs(UnmanagedType.LPWStr)] out string id);
        [PreserveSig] int GetSessionInstanceIdentifier([MarshalAs(UnmanagedType.LPWStr)] out string id);
        [PreserveSig] int GetProcessId(out uint pid);
        [PreserveSig] int IsSystemSoundsSession();
        [PreserveSig] int SetDuckingPreference(bool optOut);
    }

    [ComImport, Guid("C02216F6-8C67-4B5B-9D00-D008E73E0064"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioMeterInformation
    {
        [PreserveSig] int GetPeakValue(out float peak);
    }

    // 出力: 1 行 1 セッション。 pid <TAB> 実行ファイル名 <TAB> 状態(0=停止 1=再生中 2=期限切れ) <TAB> 音の大きさ(0〜1)
    // 複数の出力デバイスにまたがって集める(アプリごとに、別のデバイスへ出していることがあるため)。システム音(通知音)は、出さない。
    static int Sessions()
    {
        var exeByPid = new Dictionary<uint, string>();
        foreach (var p in Snapshot()) exeByPid[p.th32ProcessID] = p.szExeFile;
        var enumerator = (IMMDeviceEnumerator)new MMDeviceEnumeratorClass();
        IMMDeviceCollection devices;
        if (enumerator.EnumAudioEndpoints(0, 1, out devices) < 0) { Log("error EnumAudioEndpoints"); return 1; }   // eRender, ACTIVE
        uint n; devices.GetCount(out n);
        Guid iidMgr = typeof(IAudioSessionManager2).GUID;
        Guid iidMeter = typeof(IAudioMeterInformation).GUID;
        var best = new Dictionary<uint, string>();
        for (uint d = 0; d < n; d++)
        {
            IMMDevice dev;
            if (devices.Item(d, out dev) < 0) continue;
            object o;
            if (dev.Activate(ref iidMgr, 23, IntPtr.Zero, out o) < 0) continue;     // CLSCTX_ALL
            var mgr = (IAudioSessionManager2)o;
            IAudioSessionEnumerator se;
            if (mgr.GetSessionEnumerator(out se) < 0) continue;
            int cnt; se.GetCount(out cnt);
            for (int i = 0; i < cnt; i++)
            {
                IAudioSessionControl2 s;
                if (se.GetSession(i, out s) < 0) continue;
                if (s.IsSystemSoundsSession() == 0) continue;
                uint pid; if (s.GetProcessId(out pid) < 0 || pid == 0) continue;
                int state; s.GetState(out state);
                if (state == 2) continue;
                float peak = 0;
                try { var m = (IAudioMeterInformation)s; m.GetPeakValue(out peak); } catch (Exception) { }
                string exe; if (!exeByPid.TryGetValue(pid, out exe)) continue;
                string line = pid + "\t" + exe + "\t" + state + "\t" + peak.ToString("0.000", System.Globalization.CultureInfo.InvariantCulture);
                string old;
                // 同じプロセスが複数のデバイスに出しているときは、音が大きい方を残す
                if (!best.TryGetValue(pid, out old) || String.CompareOrdinal(line.Split('\t')[3], old.Split('\t')[3]) > 0) best[pid] = line;
            }
        }
        foreach (var line in best.Values) Console.WriteLine(line);
        return 0;
    }

    // ---- PC では鳴らさない(VRChat の中で聞く) ----
    // アプリの音量を下げると、取り込む音も消える(実測)。そのアプリだけを、誰も聞いていない出力機器へ移すと、
    // PC では鳴らずに、取り込みには音が残る。移す仕組みは、Windows の「音量ミキサー」のアプリごとの出力先と同じもの(非公開の AudioPolicyConfig)。
    // VRChat には触れない(どの機器を使っているかを、セッションの一覧で見るだけ)。他のプロセスは開かない。
    [DllImport("ole32.dll")] static extern int PropVariantClear(ref PropVar v);

    static string DeviceName(IMMDevice dev)
    {
        IPropertyStore ps;
        if (dev.OpenPropertyStore(0, out ps) < 0) return "";
        var k = new PropKey { fmtid = new Guid("A45C254E-DF1C-4EFD-8020-67D146A850E0"), pid = 14 };     // PKEY_Device_FriendlyName
        PropVar v;
        if (ps.GetValue(ref k, out v) < 0) return "";
        try { return v.vt == 31 && v.p != IntPtr.Zero ? Marshal.PtrToStringUni(v.p) ?? "" : ""; }
        finally { PropVariantClear(ref v); }      // 名前の文字列を返す(起動したままの見張りで、毎回の分がたまらないように)
    }

    static string Clean(string s) { return (s ?? "").Replace('\t', ' ').Replace('\r', ' ').Replace('\n', ' '); }

    // 出力: D <TAB> 機器ID <TAB> 名前 <TAB> 既定か(0/1) <TAB> ミュート(0/1)
    //       S <TAB> 機器ID <TAB> pid <TAB> 実行ファイル名 <TAB> 状態(0=停止 1=再生中)
    static int RouteState()
    {
        var exeByPid = new Dictionary<uint, string>();
        foreach (var p in Snapshot()) exeByPid[p.th32ProcessID] = p.szExeFile;
        var en = (IMMDeviceEnumerator)new MMDeviceEnumeratorClass();
        var defaults = new HashSet<string>();
        for (int role = 0; role < 3; role++)
        {
            IMMDevice dd; string did;
            if (en.GetDefaultAudioEndpoint(0, role, out dd) >= 0 && dd.GetId(out did) >= 0) defaults.Add(did);
        }
        IMMDeviceCollection devices;
        if (en.EnumAudioEndpoints(0, 1, out devices) < 0) { Log("error EnumAudioEndpoints"); return 1; }
        uint n; devices.GetCount(out n);
        Guid iidMgr = typeof(IAudioSessionManager2).GUID, iidVol = typeof(IAudioEndpointVolume).GUID;
        var lines = new List<string>();
        for (uint d = 0; d < n; d++)
        {
            IMMDevice dev; string id;
            if (devices.Item(d, out dev) < 0 || dev.GetId(out id) < 0) continue;
            bool muted = false; object vo;
            if (dev.Activate(ref iidVol, 23, IntPtr.Zero, out vo) >= 0) ((IAudioEndpointVolume)vo).GetMute(out muted);
            Console.WriteLine("D\t" + id + "\t" + Clean(DeviceName(dev)) + "\t" + (defaults.Contains(id) ? 1 : 0) + "\t" + (muted ? 1 : 0));
            object o;
            if (dev.Activate(ref iidMgr, 23, IntPtr.Zero, out o) < 0) continue;
            IAudioSessionEnumerator se;
            if (((IAudioSessionManager2)o).GetSessionEnumerator(out se) < 0) continue;
            int cnt; se.GetCount(out cnt);
            for (int i = 0; i < cnt; i++)
            {
                IAudioSessionControl2 s;
                if (se.GetSession(i, out s) < 0) continue;
                if (s.IsSystemSoundsSession() == 0) continue;
                uint pid; if (s.GetProcessId(out pid) < 0 || pid == 0) continue;
                int state; s.GetState(out state);
                if (state == 2) continue;
                string exe; if (!exeByPid.TryGetValue(pid, out exe)) continue;
                lines.Add("S\t" + id + "\t" + pid + "\t" + Clean(exe) + "\t" + state);
            }
        }
        foreach (var l in lines) Console.WriteLine(l);
        return 0;
    }

    [DllImport("combase.dll")] static extern int RoInitialize(int type);
    [DllImport("combase.dll")] static extern int RoGetActivationFactory(IntPtr classId, ref Guid iid, out IntPtr factory);
    [DllImport("combase.dll", CharSet = CharSet.Unicode)] static extern int WindowsCreateString(string s, int len, out IntPtr hs);
    [DllImport("combase.dll")] static extern int WindowsDeleteString(IntPtr hs);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int SetPersistedEndpoint(IntPtr self, uint pid, int flow, int role, IntPtr deviceId);

    static int Route(string device, List<uint> pids)
    {
        RoInitialize(1);
        IntPtr cls; const string name = "Windows.Media.Internal.AudioPolicyConfig";
        if (WindowsCreateString(name, name.Length, out cls) < 0) { Log("error string"); return 1; }
        IntPtr f = IntPtr.Zero; int hr = -1;
        // Windows 10 21H2 以降 / それより前、の 2 つの版
        foreach (var iid in new[] { "AB3D4648-E242-459F-B02F-541C70306324", "2A59116D-6C4F-45E0-A74F-707E3FEF9258" })
        {
            Guid g = new Guid(iid);
            hr = RoGetActivationFactory(cls, ref g, out f);
            if (hr >= 0) break;
        }
        WindowsDeleteString(cls);
        if (hr < 0 || f == IntPtr.Zero) { Log("error unsupported 0x" + hr.ToString("x")); return 3; }
        // IInspectable(6) の後の 20 番目: SetPersistedDefaultAudioEndpoint
        var set = (SetPersistedEndpoint)Marshal.GetDelegateForFunctionPointer(Marshal.ReadIntPtr(Marshal.ReadIntPtr(f), 25 * IntPtr.Size), typeof(SetPersistedEndpoint));
        IntPtr hs = IntPtr.Zero;
        if (device != "default")
        {
            string full = @"\\?\SWD#MMDEVAPI#" + device + "#{e6327cad-dcec-4949-ae8a-991e976a79d2}";
            if (WindowsCreateString(full, full.Length, out hs) < 0) { Log("error string"); Marshal.Release(f); return 1; }
        }
        int bad = 0;
        foreach (uint pid in pids)
        {
            int h1 = set(f, pid, 0, 0, hs), h2 = set(f, pid, 0, 1, hs);          // eRender / eConsole と eMultimedia
            if (h1 < 0 || h2 < 0) { bad++; Log("error pid " + pid + " 0x" + (h1 < 0 ? h1 : h2).ToString("x")); }
        }
        if (hs != IntPtr.Zero) WindowsDeleteString(hs);
        Marshal.Release(f);
        Console.WriteLine(bad == 0 ? "ok" : "partial " + bad);
        return bad == 0 ? 0 : 4;
    }

    static int Mute(string device, bool on)
    {
        var en = (IMMDeviceEnumerator)new MMDeviceEnumeratorClass();
        IMMDevice dev;
        if (en.GetDevice(device, out dev) < 0) { Log("error device"); return 1; }
        Guid iid = typeof(IAudioEndpointVolume).GUID; object o;
        if (dev.Activate(ref iid, 23, IntPtr.Zero, out o) < 0) { Log("error activate"); return 1; }
        Guid ctx = Guid.Empty;
        int hr = ((IAudioEndpointVolume)o).SetMute(on, ref ctx);
        Console.WriteLine(hr >= 0 ? "ok" : "error");
        return hr >= 0 ? 0 : 1;
    }

    // 起動したまま、ms ごとに一覧を出す。毎回起動すると、.NET の起動だけで 1 回 約 50 ms の CPU を使う(見張りは 1〜2 秒ごと)。
    static int Watch(string what, int ms)
    {
        var closed = new ManualResetEvent(false);
        var stdin = new Thread(() => { try { while (Console.In.Read() >= 0) { } } catch (Exception) { } closed.Set(); });
        stdin.IsBackground = true;
        stdin.Start();
        while (true)
        {
            int rc;
            try { rc = what == "route-state" ? RouteState() : Sessions(); }
            catch (Exception e) { Log("error " + e.Message); rc = 1; }
            try { Console.WriteLine(rc == 0 ? "." : "!"); Console.Out.Flush(); }
            catch (Exception) { return 0; }                 // 読む側が閉じた
            GC.Collect(); GC.WaitForPendingFinalizers();    // 使い終えた COM の参照を、すぐ返す(MTA なので、待っても止まらない)
            if (closed.WaitOne(ms)) return 0;               // 呼んだ側が終わった(標準入力が閉じた)
        }
    }

    [MTAThread]
    static int Main(string[] args)
    {
        if (args.Length == 3 && args[0] == "--watch" && (args[1] == "sessions" || args[1] == "route-state"))
        {
            int ms;
            if (!int.TryParse(args[2], out ms) || ms < 200) ms = 1000;
            Console.OutputEncoding = new System.Text.UTF8Encoding(false);
            return Watch(args[1], ms);
        }
        if (args.Length >= 1 && (args[0] == "--route-state" || args[0] == "--route" || args[0] == "--mute"))
        {
            Console.OutputEncoding = new System.Text.UTF8Encoding(false);
            if (args[0] == "--route-state") return RouteState();
            if (args[0] == "--mute" && args.Length == 3) return Mute(args[1], args[2] == "1");
            if (args[0] == "--route" && args.Length >= 3)
            {
                var pids = new List<uint>();
                for (int i = 2; i < args.Length; i++) { uint v; if (uint.TryParse(args[i], out v) && v != 0) pids.Add(v); }
                return Route(args[1], pids);
            }
            Log("usage: --route-state | --route ID|default PID... | --mute ID 1|0");
            return 2;
        }
        string exe = null; int pid = 0;
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--sessions")
            {
                Console.OutputEncoding = new System.Text.UTF8Encoding(false);    // 読む側は UTF-8(日本語の名前の実行ファイルも、正しく渡す)
                return Sessions();
            }
            if (args[i] == "--exe" && i + 1 < args.Length) exe = args[++i];
            else if (args[i] == "--pid" && i + 1 < args.Length) int.TryParse(args[++i], out pid);
            else if (args[i] == "--list")
            {
                var names = new SortedDictionary<string, int>(StringComparer.OrdinalIgnoreCase);
                foreach (var p in Snapshot()) names[p.szExeFile] = 1;
                foreach (var k in names.Keys) Console.WriteLine(k);
                return 0;
            }
        }
        if (exe == null && pid == 0) { Log("usage: proccap --exe NAME | --pid N"); return 2; }
        Stream stdout = Console.OpenStandardOutput();
        bool waiting = false;
        while (true)
        {
            int target = pid != 0 ? pid : FindRoot(exe);
            if (target == 0 || !Alive(target))
            {
                if (pid != 0) { Log("error process not found"); return 1; }
                if (!waiting) { Log("waiting"); waiting = true; }
                Thread.Sleep(500);
                continue;
            }
            waiting = false;
            try
            {
                if (!Capture(target, stdout)) return 0;      // 出力先が閉じた
            }
            catch (Exception e)
            {
                Log("error " + e.Message);
                Thread.Sleep(1000);
            }
            if (pid != 0 && !Alive(pid)) return 0;
        }
    }
}
