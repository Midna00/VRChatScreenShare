"""ゲームの不正対策ソフト(Vanguard・EAC など)と衝突しないための、作りの約束を守っているか。

このアプリは、ほかのプロセスに、注入・メモリ読み書き・フック・入力の偽装を、しない。ゲームのプロセスへのハンドルも、名前や生死を調べるためだけには、開かない。
この約束が、将来の変更で、うっかり破られないよう、ソースを検査する(実際のハンドルの動作は、tests/handle_census.py で確かめる)。"""
import ast
import os
import re
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402

FORBIDDEN = ["OpenProcess", "ReadProcessMemory", "WriteProcessMemory", "VirtualAllocEx", "VirtualProtectEx", "CreateRemoteThread",
             "SetWindowsHookEx", "SetWinEventHook", "SendInput", "keybd_event", "mouse_event", "DebugActiveProcess",
             "NtReadVirtualMemory", "NtWriteVirtualMemory", "PROCESS_VM_", "QueueUserAPC", "SetThreadContext", "GetProcessById"]


def code_without_comments(text: str, line_comment: str) -> str:
    out = []
    for line in text.splitlines():
        i = line.find(line_comment)
        out.append(line if i < 0 else line[:i])
    return "\n".join(out)


class NoProcessTamperingTests(unittest.TestCase):
    def _scan(self, path: Path, comment: str) -> list[str]:
        text = code_without_comments(path.read_text(encoding="utf-8"), comment)
        return [w for w in FORBIDDEN if re.search(re.escape(w), text)]

    def test_python_sources_do_not_use_process_tampering_or_handle_apis(self):
        # 文字列やコメント(説明文)ではなく、実際に呼び出す名前(変数・属性)だけをプロジェクト全 .py で調べる
        py_files = sorted(p for p in ROOT.glob("*.py") if p.is_file())
        self.assertGreaterEqual(len(py_files), 10)
        for p in py_files:
            tree = ast.parse(p.read_text(encoding="utf-8"))
            used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            bad = sorted(w for w in FORBIDDEN if any(u == w or (w.endswith("_") and u.startswith(w)) for u in used))
            self.assertEqual(bad, [], p.name)

    def test_capture_helper_does_not_open_handles_to_other_processes(self):
        self.assertEqual(self._scan(ROOT / "tools" / "proccap.cs", "//"), [])

    def test_scripts_do_not_touch_other_processes(self):
        for p in (ROOT / "scripts").glob("*.ps1"):
            txt = p.read_text(encoding="utf-8", errors="replace")
            # アセンブリを読み込む Add-Type -AssemblyName は、よい。C# や P/Invoke を、その場でコンパイルするものは、だめ
            self.assertNotRegex(txt, r"(?i)Get-Process|Stop-Process|OpenProcess|Invoke-Expression|Add-Type\s+-(TypeDefinition|MemberDefinition)|DllImport")

    def test_process_names_come_from_the_process_list_without_opening_handles(self):
        m = engine.process_exe_map(max_age=0)
        self.assertIn(os.getpid(), m)
        self.assertTrue(m[os.getpid()].lower().startswith("python"))
        self.assertTrue(all(isinstance(k, int) and isinstance(v, str) for k, v in list(m.items())[:20]))

    def test_window_to_process_lookup_does_not_need_a_handle(self):
        import ctypes
        hwnd = ctypes.windll.user32.GetShellWindow() or ctypes.windll.user32.GetDesktopWindow()
        pid, exe = engine.window_process(hwnd)
        self.assertGreater(pid, 0)
        self.assertEqual(exe.lower(), engine.process_exe_map().get(pid, "").lower())


class ProtectedGameWindowTests(unittest.TestCase):
    """不正対策ソフトで守られているゲームのウィンドウには、再描画の要求も、PrintWindow も、送らない。"""

    def _capture(self, exe: str):
        orig = engine.window_process
        engine.window_process = lambda h: (4242, exe)
        try:
            wc = engine.WindowCapture.__new__(engine.WindowCapture)
            wc.hwnd = 77
            wc.protected = engine.window_process(77)[1].lower() in engine.ANTICHEAT_PROTECTED
        finally:
            engine.window_process = orig
        return wc

    def test_known_protected_games_are_listed(self):
        for exe in ("VRChat.exe", "League of Legends.exe", "VALORANT-Win64-Shipping.exe", "RiotClientServices.exe",
                    "FortniteClient-Win64-Shipping.exe", "cs2.exe"):
            self.assertIn(exe.lower(), engine.ANTICHEAT_PROTECTED)

    def test_no_picture_grab_for_protected_windows(self):
        wc = self._capture("VRChat.exe")
        self.assertTrue(wc.protected)
        called = []
        orig = engine.grab_window_bgra
        engine.grab_window_bgra = lambda *a: called.append(a)
        try:
            wc._first_picture(0, 77, 100, 100, wc.protected)
        finally:
            engine.grab_window_bgra = orig
        self.assertEqual(called, [])

    def test_no_redraw_pokes_for_protected_windows(self):
        wc = self._capture("League of Legends.exe")
        wc.frames = 0
        wc._stop = threading.Event()
        t0 = time.time()
        th = threading.Thread(target=wc._poke, args=(None, 0, 77, 100, 100, wc.protected), daemon=True)
        th.start()
        th.join(3)
        self.assertFalse(th.is_alive())                 # 何も送らずに、すぐ終わる(送る場合は、最大 20 秒続く)
        self.assertLess(time.time() - t0, 3)

    def test_ordinary_windows_are_not_treated_as_protected(self):
        self.assertFalse(self._capture("notepad.exe").protected)


if __name__ == "__main__":
    unittest.main()
