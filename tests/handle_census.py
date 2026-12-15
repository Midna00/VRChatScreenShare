"""実機の試験(自動テストには含めない): このアプリ(Python 側)が、自分の子プロセス以外の「プロセスのハンドル」を、持っていないことを確かめる。

ゲームの不正対策ソフト(Vanguard・EAC など)は、ゲームのプロセスへのハンドルを監視する。名前や生死を調べるだけの目的で、
OpenProcess を使うと、不審な動きとして見られる恐れがある。システム全体のハンドル表(NtQuerySystemInformation)を調べて、
このプロセスが持つ「プロセス型のハンドル」の相手を、すべて列挙する。 使い方: python tests/handle_census.py"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
import soak_real as sr  # noqa: E402

engine = sr.engine
ntdll = ctypes.windll.ntdll
k32 = ctypes.windll.kernel32
k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.GetProcessId.restype = wt.DWORD
k32.GetProcessId.argtypes = [wt.HANDLE]
ntdll.NtQuerySystemInformation.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]


class Entry(ctypes.Structure):
    _fields_ = [("Object", ctypes.c_void_p), ("UniqueProcessId", ctypes.c_size_t), ("HandleValue", ctypes.c_size_t),
                ("GrantedAccess", ctypes.c_ulong), ("CreatorBackTraceIndex", ctypes.c_ushort), ("ObjectTypeIndex", ctypes.c_ushort),
                ("HandleAttributes", ctypes.c_ulong), ("Reserved", ctypes.c_ulong)]


def handle_table() -> list[Entry]:
    size = 1 << 22
    while True:
        buf = ctypes.create_string_buffer(size)
        need = ctypes.c_ulong(0)
        st = ntdll.NtQuerySystemInformation(64, buf, size, ctypes.byref(need))        # SystemExtendedHandleInformation
        if st & 0xFFFFFFFF == 0xC0000004:                 # STATUS_INFO_LENGTH_MISMATCH
            size = max(size * 2, need.value + (1 << 20))
            continue
        if st != 0:
            raise OSError(f"NtQuerySystemInformation 0x{st & 0xFFFFFFFF:08X}")
        n = ctypes.c_size_t.from_buffer(buf).value
        arr = (Entry * n).from_buffer(buf, 16)
        return list(arr)


def process_targets(pid: int) -> list[tuple[int, int]]:
    """pid が持つ、プロセス型のハンドルの (相手の pid, 権限)。"""
    probe = k32.OpenProcess(0x1000, False, os.getpid())          # 自分自身のハンドル(型の番号を知るため)
    table = handle_table()
    ptype = next(e.ObjectTypeIndex for e in table if e.UniqueProcessId == os.getpid() and e.HandleValue == probe)
    k32.CloseHandle(probe)
    out = []
    for e in table:
        if e.UniqueProcessId == pid and e.ObjectTypeIndex == ptype:
            target = k32.GetProcessId(e.HandleValue) if pid == os.getpid() else 0
            out.append((int(target), int(e.GrantedAccess)))
    return out


def main() -> int:
    me = os.getpid()
    ready = threading.Event()

    def win():
        r = tk.Tk()
        r.title("CENSUS-WIN")
        r.geometry("400x300+100+100")
        r.update()
        ready.set()
        r.mainloop()
    threading.Thread(target=win, daemon=True).start()
    ready.wait()
    time.sleep(0.5)

    sr._setup_logging()
    # OpenProcess の呼び出しを、すべて記録する(開いて、すぐ閉じる使い方は、あとのハンドル表には残らないので、呼び出し自体を数える)
    calls: list[tuple[int, int]] = []
    orig_open = ctypes.windll.kernel32.OpenProcess

    def spy(access, inherit, pid):
        if pid != me:
            calls.append((int(pid), int(access)))
        return orig_open(access, inherit, pid)
    ctypes.windll.kernel32.OpenProcess = spy
    # ---- 一覧・名前の調査(ゲームの窓も、含めて、すべての窓を調べる)----
    wins = engine.list_windows()
    for h, _t in wins:
        engine.window_process(h)
    engine.list_audio_apps()
    engine._list_windows_with_exe("spotify.exe")
    engine.list_audio_sessions()
    # ---- 配信(ウィンドウ取り込み + ミキサー)----
    hwnd = next(h for h, t in wins if t == "CENSUS-WIN")
    st = engine.Streamer()
    st.start(engine.Settings(source="window", window_hwnd=hwnd, tunnel=False, audio_device="app:Discord.exe"))
    time.sleep(6)
    st.change_audio(engine.AUTO_AUDIO)
    time.sleep(8)
    kids = {c.pid for c in psutil.Process().children(recursive=True)}
    held = process_targets(me)
    ancestors = {a.pid for a in psutil.Process().parents()}       # 起動元(シェル等)から引き継いだハンドルは、このアプリが開いたものではない
    unresolved = [(t, a) for t, a in held if t == 0]              # 相手を特定できないもの(プロセス型ではない可能性)
    others = [(t, a) for t, a in held if t != 0 and t != me and t not in kids and t not in ancestors]
    names = {}
    for t, _a in others:
        try:
            names[t] = psutil.Process(t).name()
        except psutil.Error:
            names[t] = "?"
    print(f"OpenProcess の呼び出し(自分以外のプロセス宛て): {len(calls)} 回")
    for pid, acc in calls[:10]:
        print(f"  ! pid {pid} 権限 0x{acc:X}")
    print(f"(参考)相手を特定できないハンドル: {len(unresolved)} 個 / 起動元から引き継いだもの: {sum(1 for t, _ in held if t in ancestors)} 個")
    print(f"プロセス型のハンドル: {len(held)} 個(自分自身 {sum(1 for t, _ in held if t == me)} / 自分の子 {sum(1 for t, _ in held if t in kids)} / それ以外 {len(others)})")
    for t, a in others:
        print(f"  ! 子ではないプロセスのハンドル: pid {t} {names[t]} 権限 0x{a:X}")
    st.stop()
    ok = not others and not calls
    print("総合:", "PASS(ほかのプロセスに、OpenProcess も、ハンドルも、使っていない)" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
