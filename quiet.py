"""PC では鳴らさない(VRChat の中で聞く)。

音楽や動画を共有すると、PC で鳴る音と、数秒遅れて VRChat の中で流れる音が、二重に聞こえる。
アプリの音量を下げると、配信に取り込む音も消える(実測)。そこで、取り込んでいるアプリだけを、
誰も聞いていない出力機器(Steam Streaming Speakers や、モニターの HDMI の音声など)へ移し、その機器をミュートする。
取り込み(プロセス単位のループバック)は、出力先やミュートに関係なく音を受け取る(実測)。

- VRChat には触れない(どの機器で鳴っているかを見るだけ)。
- 変えた内容は、ファイルに書いてから変える。止めたとき・アプリを終えたとき・次の起動で、元に戻す。
- 操作は proccap.exe(--route-state / --route / --mute)が行う。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("vrcss.quiet")

MODES = ("auto", "always", "off")
VRCHAT_EXE = "vrchat.exe"
# 聞こえてしまう機器(VR のヘッドセット・ヘッドホンなど)は、自動では選ばない
AUDIBLE_HINTS = ("oculus", "meta", "quest", "pico", "index", "vive", "headset", "headphone", "earphone", "hands-free",
                 "bluetooth", "airpods", "ヘッドセット", "ヘッドホン", "ヘッドフォン", "イヤホン")
# 自動で選んでよい機器(先のほど優先)。どれもスピーカーにつながっていないことが多く、つながっていてもミュートする
SILENT_HINTS = (("steam streaming speakers",), ("high definition audio", "display audio", "hdmi", "displayport"))

Tool = Callable[[list], "tuple[int, str]"]


@dataclass
class Device:
    id: str
    name: str
    default: bool
    muted: bool


@dataclass
class Session:
    device: str
    pid: int
    exe: str
    active: bool


def parse_state(text: str) -> "tuple[list[Device], list[Session]]":
    devices, sessions = [], []
    for line in (text or "").splitlines():
        f = line.rstrip("\r").split("\t")
        try:
            if f[0] == "D" and len(f) == 5:
                devices.append(Device(f[1], f[2], f[3] == "1", f[4] == "1"))
            elif f[0] == "S" and len(f) == 5:
                sessions.append(Session(f[1], int(f[2]), f[3].lower(), f[4] == "1"))
        except ValueError:
            continue
    return devices, sessions


def _rank(name: str) -> Optional[int]:
    n = name.lower()
    if any(h in n for h in AUDIBLE_HINTS):
        return None
    for i, hints in enumerate(SILENT_HINTS):
        if any(h in n for h in hints):
            return i
    return None


def pick_silent(devices: "list[Device]", sessions: "list[Session]", target_exe: str, preferred: str = "") -> Optional[Device]:
    """取り込んでいるアプリを移す先。既定の機器・VRChat が鳴らしている機器・ほかのアプリが鳴らしている機器は、選ばない。"""
    target = target_exe.lower()
    vrc = {s.device for s in sessions if s.exe == VRCHAT_EXE and s.active}
    if preferred:
        d = next((d for d in devices if d.id == preferred), None)
        return d if d is not None and not d.default and d.id not in vrc else None
    busy = {s.device for s in sessions if s.active and s.exe != target}
    cands = [(r, d.name, d) for d in devices
             if not d.default and d.id not in busy and d.id not in vrc and (r := _rank(d.name)) is not None]
    return min(cands, key=lambda c: (c[0], c[1]))[2] if cands else None


def candidates(devices: "list[Device]") -> "list[dict]":
    """設定画面で選べる機器(既定の機器以外)。"""
    return [{"id": d.id, "name": d.name, "recommended": _rank(d.name) is not None} for d in devices if not d.default]


class QuietLocal:
    def __init__(self, tool: Tool, state_file: Path) -> None:
        self._tool = tool
        self._file = Path(state_file)
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.status = {"on": False, "device": "", "reason": ""}

    # ---- 記録(落ちても、次の起動で戻せるように、変える前に書く) ----
    def _load(self) -> dict:
        try:
            d = json.loads(self._file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict) -> None:
        if not d.get("exes") and not d.get("we_muted"):
            try:
                self._file.unlink()
            except FileNotFoundError:
                pass
            return
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._file)

    def _state(self) -> "Optional[tuple[list[Device], list[Session]]]":
        rc, out = self._tool(["--route-state"])
        return parse_state(out) if rc == 0 else None

    # ---- 1 回分の見直し ----
    def tick(self, mode: str, target_exe: str, preferred: str = "") -> dict:
        with self._lock:
            target = (target_exe or "").lower()
            if mode not in ("auto", "always") or not target or target == VRCHAT_EXE:
                self.release()
                reason = "" if mode not in ("auto", "always") else "アプリの音を取り込んでいないため、使えません(音楽モードか、アプリの音を選んだ共有で使えます)"
                return self._set(False, "", reason)
            st = self._state()
            if st is None:
                self.release()
                return self._set(False, "", "この Windows では使えません")
            devices, sessions = st
            if mode == "auto" and not any(s.exe == VRCHAT_EXE for s in sessions):
                self.release()
                return self._set(False, "", "VRChat が起動していないため、PC でも鳴らしています")
            rec = self._load()
            dev = next((d for d in devices if d.id == rec.get("device")), None) if rec.get("device") else None
            if dev is None or (preferred and dev.id != preferred):
                if rec.get("device"):
                    self.release()
                    rec = {}
                dev = pick_silent(devices, sessions, target, preferred)
            if dev is None:
                return self._set(False, "", "音を出さない出力機器がありません。使っていない出力(モニターの HDMI の音声など)があれば、「音声」で選んでください")
            others = [e for e in rec.get("exes", []) if e != target]      # 前に移したアプリ(取り込むアプリが替わった)は、戻す
            left = self._restore(others, sessions) if others else []
            pids = sorted({s.pid for s in sessions if s.exe == target and s.device != dev.id})
            exes = sorted(set(left) | {target})
            rec = {"device": dev.id, "exes": exes, "we_muted": bool(rec.get("we_muted"))}
            if pids:
                self._save(rec)                                  # 変える前に書く
                rc, out = self._tool(["--route", dev.id, *map(str, pids)])
                if rc not in (0, 4):
                    return self._set(False, "", "この Windows では使えません")
            if not dev.muted:
                rec["we_muted"] = True
                self._save(rec)
                self._tool(["--mute", dev.id, "1"])
            self._save(rec)
            return self._set(True, dev.name, "")

    def _set(self, on: bool, device: str, reason: str) -> dict:
        self.status = {"on": on, "device": device, "reason": reason}
        return dict(self.status)

    def _restore(self, exes: "list[str]", sessions: "list[Session]") -> "list[str]":
        """アプリの出力先を既定に戻す。起動していなくて戻せなかったアプリを返す(Windows はアプリの名前ごとに覚えるため)。"""
        left = []
        for exe in exes:
            pids = sorted({s.pid for s in sessions if s.exe == exe})
            rc = self._tool(["--route", "default", *map(str, pids)])[0] if pids else -1
            if rc not in (0, 4):
                left.append(exe)
        return left

    def release(self) -> bool:
        """変えた内容を元に戻す。戻せなかったもの(アプリが起動していない)は、記録に残して、次に戻す。戻し終えたら True。"""
        with self._lock:
            rec = self._load()
            if not rec:
                return True
            st = self._state()
            if st is None:
                return False
            devices, sessions = st
            left = self._restore(rec.get("exes", []), sessions)
            dev = next((d for d in devices if d.id == rec.get("device")), None)
            if rec.get("we_muted") and dev is not None and dev.muted:
                self._tool(["--mute", dev.id, "0"])
            rec = {"device": rec.get("device", ""), "exes": left, "we_muted": False}
            self._save(rec)
            self.status = {"on": False, "device": "", "reason": self.status.get("reason", "")}
            if left:
                log.info("PC では鳴らさない: 起動していないアプリの出力先は、次に起動したときに戻します")
            return not left

    # ---- 配信中は 2 秒ごとに見直す(アプリや VRChat を後から起動しても効く) ----
    def start(self, mode_fn: Callable[[], str], target_fn: Callable[[], str], preferred_fn: Callable[[], str]) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def run() -> None:
            while not self._stop.is_set():
                try:
                    self.tick(mode_fn(), target_fn(), preferred_fn())
                except Exception:  # noqa: BLE001  (音の切り替えの不具合で、配信を止めない)
                    log.exception("PC では鳴らさない: 見直しで例外")
                self._stop.wait(2.0)
        self._thread = threading.Thread(target=run, daemon=True, name="quiet-local")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=8)
        self._thread = None
        try:
            self.release()
        except Exception:  # noqa: BLE001
            log.exception("PC では鳴らさない: 元に戻せませんでした")
        self.status = {"on": False, "device": "", "reason": ""}

    def pending(self) -> bool:
        return bool(self._load())

    def recover_until_done(self, tries: int = 60, every: float = 10.0) -> None:
        """前回落ちて戻せなかった分を、裏で戻す(そのアプリが起動したら、戻せる)。"""
        def run() -> None:
            for _ in range(tries):
                try:
                    if self.release():
                        return
                except Exception:  # noqa: BLE001
                    log.exception("PC では鳴らさない: 前回の分を戻せませんでした")
                time.sleep(every)
        if self.pending():
            threading.Thread(target=run, daemon=True, name="quiet-recover").start()
