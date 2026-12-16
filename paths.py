"""パスの解決。開発時と、PyInstaller で固めた配布版の両方で同じコードが動くようにする。"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

APP_NAME = "VRChatScreenShare"


def system32() -> Path:
    """System32 の場所。環境変数(ほかのプログラムが書き換えられる)ではなく、Windows に聞く。"""
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            n = ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260)
            if 0 < n < 260:
                return Path(buf.value)
        except (OSError, AttributeError):
            pass
    return Path(r"C:\Windows\System32")
FROZEN = bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """同梱リソース(ui/ や bin/)の置き場。配布版では PyInstaller の展開先。"""
    if FROZEN:
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


def app_dir() -> Path:
    """実行ファイルのあるフォルダ。ここの bin/ に ffmpeg.exe を置いてもよい。"""
    return Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent


def data_dir() -> Path:
    """設定・ログ・実行時ファイルの置き場(書き込み可能な場所)。"""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def runtime_dir() -> Path:
    """外部プログラム(MediaMTX など)に読ませる一時ファイルの置き場。
    Microsoft Store 版 Python は AppData\\Local 直下への書き込みを別の場所に振り替え、外部プログラムから
    見えなくなるため、Temp 配下を使う(Temp は振り替えられない)。"""
    d = Path(tempfile.gettempdir()) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_dir() -> Path:
    d = data_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_file() -> Path:
    return data_dir() / "settings.json"


_instance_dir: Path | None = None


def instance_dir() -> Path:
    """この起動(プロセス)だけの一時フォルダ。曲名・ジャケット・配信サーバーの設定などを置く。

    アプリを複数動かしても(または、開発用のプログラムを同時に動かしても)、互いのファイルを上書きしたり、
    消したりしないように、プロセスごとに分ける。終了時に自動で削除する。"""
    global _instance_dir
    if _instance_dir is None:
        _instance_dir = runtime_dir() / f"run-{os.getpid()}"
        _instance_dir.mkdir(parents=True, exist_ok=True)
        atexit.register(lambda d=_instance_dir: shutil.rmtree(d, ignore_errors=True))
    return _instance_dir
