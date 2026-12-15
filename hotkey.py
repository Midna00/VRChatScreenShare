"""グローバルホットキー(OBS の「ホットキー」に相当)。ゲーム中(アプリの画面に戻れないとき)でも、キーで、操作できる。

Windows の RegisterHotKey(登録した組み合わせが押されたときだけ、通知が来る標準の仕組み)だけを使う。
キー入力の監視(フック)・入力の偽装・ほかのプロセスへの介入は、しない。不正対策ソフトのあるゲームと、共存できる。
(OBS も、ホットキーに低レベルのフックを使うが、このアプリは、より穏やかな RegisterHotKey にしている)

操作の名前: mute(音のミュートの切り替え)・hide(ウィンドウ配信の映像を隠す/戻す)・replay(直近の N 秒を保存)
キーの書き方: "Ctrl+Alt+M" のように、Ctrl / Alt / Shift / Win と、キー(A〜Z・0〜9・F1〜F24・Space・Insert・Delete・Home・End・PageUp・PageDown・矢印・Num0〜9)を、+ でつなぐ。
他のアプリの操作を邪魔しないよう、修飾キー(Ctrl・Alt・Shift・Win)が 1 つ以上、必要(F1〜F24 だけは、単独でもよい)。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import queue
import threading
from typing import Callable, Optional

log = logging.getLogger("vrcshare.hotkey")

ACTIONS = ("mute", "hide", "replay", "lyrics_earlier", "lyrics_later")
MODS = {"alt": 0x0001, "ctrl": 0x0002, "shift": 0x0004, "win": 0x0008}
MOD_NOREPEAT = 0x4000
MOD_ORDER = ("ctrl", "alt", "shift", "win")
WM_HOTKEY, WM_APP, WM_QUIT = 0x0312, 0x8000, 0x0012

_NAMED = {"space": 0x20, "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
          "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "enter": 0x0D, "tab": 0x09, "backspace": 0x08}


import re

_FKEY = re.compile(r"f([1-9]|1[0-9]|2[0-4])", re.ASCII)       # F1〜F24 だけ(F01・全角・上付き数字は、受けない)


def _key_vk(name: str) -> Optional[int]:
    n = name.lower()
    if len(n) == 1 and "a" <= n <= "z":
        return ord(n.upper())
    if len(n) == 1 and "0" <= n <= "9":
        return ord(n)
    if _FKEY.fullmatch(n):
        return 0x70 + int(n[1:]) - 1
    if len(n) == 4 and n.startswith("num") and "0" <= n[3] <= "9":
        return 0x60 + int(n[3])
    return _NAMED.get(n)


_DISPLAY = {"pageup": "PageUp", "pagedown": "PageDown", "backspace": "Backspace"}


def _display(key: str) -> str:
    k = key.lower()
    if len(k) == 1 or _FKEY.fullmatch(k):
        return key.upper()
    if k.startswith("num") and len(k) == 4:
        return "Num" + k[3]
    return _DISPLAY.get(k, key.capitalize())


def parse(text) -> Optional[tuple[int, int, str]]:
    """"Ctrl+Alt+M" → (修飾キー, 仮想キーコード, 正規の書き方)。使えない書き方は None。"""
    if not isinstance(text, str) or not text.strip() or len(text) > 40:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return None                                    # 改行・タブなどの制御文字(strip で消えてしまい、別の書き方として通ってしまう)
    parts = [p.strip() for p in text.split("+")]
    if len(parts) < 1 or any(not p for p in parts):
        return None
    key = parts[-1]
    mods = 0
    seen: list[str] = []
    for m in parts[:-1]:
        k = m.lower()
        if k not in MODS or k in seen:
            return None
        seen.append(k)
        mods |= MODS[k]
    vk = _key_vk(key)
    if vk is None:
        return None
    is_f = bool(_FKEY.fullmatch(key.lower()))
    if mods == 0 and not is_f:
        return None                                    # 修飾キーなしの、ふつうのキーは、他のアプリの入力を、奪ってしまう
    canon = "+".join([m.capitalize() if m != "win" else "Win" for m in MOD_ORDER if m in seen] + [_display(key)])
    return mods, vk, canon


def clean(text) -> str:
    p = parse(text)
    return p[2] if p else ""


def clean_bindings(v) -> dict[str, str]:
    """設定の hotkeys を、安全な形にする: 知っている操作の名前だけ、使えるキーの書き方だけ。同じ組み合わせは、最初の 1 つだけ。"""
    out: dict[str, str] = {}
    if not isinstance(v, dict):
        return out
    used: set[str] = set()
    for name in ACTIONS:
        c = clean(v.get(name))
        if c and c not in used:
            out[name] = c
            used.add(c)
    return out


class HotkeyService:
    """ホットキーを登録して、押されたら、on_fire(操作の名前) を、別のスレッドで呼ぶ。登録の入れ替えは、いつでもできる。"""

    def __init__(self, on_fire: Callable[[str], None]) -> None:
        self.on_fire = on_fire
        self._q: "queue.Queue[tuple[dict, queue.Queue]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._tid = 0
        self._ready = threading.Event()
        self._ids: dict[int, str] = {}
        self._next = 1
        self.active: dict[str, str] = {}

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(3)

    def stop(self) -> None:
        if self._thread is None:
            return
        try:
            ctypes.windll.user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        except Exception:  # noqa: BLE001
            pass
        self._thread.join(3)
        self._thread = None
        self._ready.clear()
        self._tid = 0

    def set_bindings(self, bindings: dict[str, str], timeout: float = 3.0) -> dict[str, str]:
        """登録を、これに入れ替える。戻り値: 登録できなかった操作の {名前: 理由}。"""
        if self._thread is None:
            self.start()
        reply: "queue.Queue[dict]" = queue.Queue()
        self._q.put((dict(bindings), reply))
        try:
            ctypes.windll.user32.PostThreadMessageW(self._tid, WM_APP, 0, 0)
            return reply.get(timeout=timeout)
        except queue.Empty:
            return {n: "登録がタイムアウトしました" for n in bindings}

    # -- 専用のスレッド(登録と、メッセージの受け取りは、同じスレッドでしかできない) --
    def _apply(self, bindings: dict[str, str]) -> dict[str, str]:
        user32 = ctypes.windll.user32
        for hid in list(self._ids):
            user32.UnregisterHotKey(None, hid)
        self._ids.clear()
        self.active = {}
        errors: dict[str, str] = {}
        for name, text in bindings.items():
            p = parse(text)
            if name not in ACTIONS or p is None:
                errors[name] = "使えないキーの書き方です"
                continue
            hid, self._next = self._next, self._next + 1
            if user32.RegisterHotKey(None, hid, p[0] | MOD_NOREPEAT, p[1]):
                self._ids[hid] = name
                self.active[name] = p[2]
            else:
                errors[name] = "ほかのアプリが、同じキーを使っています"
        return errors

    def _run(self) -> None:
        user32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
        user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
        user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
        user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
        user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
        self._tid = k32.GetCurrentThreadId()
        msg = wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, WM_APP, WM_APP, 0)          # メッセージのキューを、作る
        self._ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    name = self._ids.get(int(msg.wParam))
                    if name:
                        threading.Thread(target=self._fire, args=(name,), daemon=True).start()
                elif msg.message == WM_APP:
                    while True:
                        try:
                            bindings, reply = self._q.get_nowait()
                        except queue.Empty:
                            break
                        try:
                            reply.put(self._apply(bindings))
                        except Exception:  # noqa: BLE001
                            log.exception("ホットキーの登録に失敗")
                            reply.put({n: "登録に失敗しました" for n in bindings})
        finally:
            for hid in list(self._ids):
                user32.UnregisterHotKey(None, hid)
            self._ids.clear()
            self.active = {}

    def _fire(self, name: str) -> None:
        try:
            self.on_fire(name)
        except Exception:  # noqa: BLE001
            log.exception("ホットキーの操作に失敗: %s", name)
