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
             "NtReadVirtualMemory", "NtWriteVirtualMemory", "PROCESS_VM_", "QueueUserAPC", "SetThreadContext", "GetProcessById",
             # M9: レビューで足した名前(スレッド・ハンドルの操作、モジュールの列挙、ほかのウィンドウへのメッセージ、動的な読み込み)
             "OpenThread", "SuspendThread", "ResumeThread", "DuplicateHandle", "NtOpenProcess", "ZwOpenProcess", "TerminateProcess",
             "Module32First", "Thread32First", "EnumProcessModules", "NtQuerySystemInformation", "PostMessage", "SendMessage",
             "SetForegroundWindow", "AttachThreadInput", "SetWindowDisplayAffinity", "LoadLibrary", "GetProcAddress",
             "GetProcessesByName", "GetProcesses"]
SKIP_DIRS = {"tests", "build", "dist", ".git", ".git-internal", "__pycache__", "venv", ".venv"}


def project_py_files() -> list[Path]:
    """M9: フォルダ直下だけでなく、サブフォルダ(tools など)の .py も調べる。テストと、ビルドの出力は除く。"""
    return sorted(p for p in ROOT.rglob("*.py") if p.is_file() and not (set(p.relative_to(ROOT).parts[:-1]) & SKIP_DIRS))


def _const_str(node) -> "str | None":
    """文字列の定数と、定数どうしの + を、たたんだ値(getattr(k32, "Open" + "Process") のような書き方を見つける)。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _const_str(node.left), _const_str(node.right)
        if a is not None and b is not None:
            return a + b
    if isinstance(node, ast.JoinedStr) and all(isinstance(v, ast.Constant) for v in node.values):
        return "".join(str(v.value) for v in node.values)
    return None


def _forbidden_in(name: str) -> list[str]:
    # 「OpenProcess」だけでなく、W/A 付きの「SendMessageW」なども当てる(名前の頭が一致し、残りが W か A だけ)
    return [w for w in FORBIDDEN if name == w or (w.endswith("_") and name.startswith(w)) or name in (w + "W", w + "A")]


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
        py_files = project_py_files()
        self.assertGreaterEqual(len(py_files), 10)
        self.assertTrue(any(p.parent.name == "tools" for p in py_files), "サブフォルダも調べること")
        for p in py_files:
            tree = ast.parse(p.read_text(encoding="utf-8"))
            used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            # 文字列で名前を渡す書き方(getattr・辞書・定数の連結)も見る。説明文の中の言葉は、名前の形(英数字だけ)でなければ、当てない
            used |= {v.strip() for n in ast.walk(tree) if (v := _const_str(n)) is not None and re.fullmatch(r"\s*[A-Za-z_][A-Za-z0-9_]*\s*", v)}
            bad = sorted({w for u in used for w in _forbidden_in(u)})
            self.assertEqual(bad, [], p.relative_to(ROOT))

    def test_the_scanner_catches_tricky_spellings(self):
        tree = ast.parse('k = getattr(k32, "Open" + "Process")\nf = dll["SendMessageW"]\n')
        found = {v for n in ast.walk(tree) if (v := _const_str(n)) is not None}
        self.assertTrue(any(_forbidden_in(v) for v in found))
        self.assertIn("SendMessage", _forbidden_in("SendMessageW"))
        self.assertEqual(_forbidden_in("SendMessages"), [])

    def test_capture_helper_does_not_open_handles_to_other_processes(self):
        # M9: コメントを削ると、文字列の中の // のあとを見落とす。コメントも含めて、全文を調べる
        text = (ROOT / "tools" / "proccap.cs").read_text(encoding="utf-8")
        self.assertEqual([w for w in FORBIDDEN if re.search(r"\b" + re.escape(w), text)], [])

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
