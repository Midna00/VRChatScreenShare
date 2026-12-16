"""隠れたブラウザも、描き続けるようにする(このアプリを起動している間だけ)。

Chrome・Edge・Brave は、窓が、ほかの窓に完全に隠れると、描くのを止める(ウィンドウ配信の映像が止まる。実測: 毎秒 0 枚)。
管理用の設定 WindowOcclusionEnabled を 0 にすると、止めなくなる。
- 書くのは、映しているウィンドウのブラウザの分だけ。今のユーザーの分(HKCU)だけに書く(この PC のほかのユーザーには、効かない)。
- 書く前に、元の状態をファイルに残す。アプリを閉じるときに戻す。戻せなかった分は、次に閉じるときに戻す。
- この設定の場所は、管理者しか書けない。Windows の確認(UAC)を 1 回出し、Windows 標準の reg.exe で書く。
  確認で、別の管理者のアカウントを使っても、今のユーザーの分に書けるよう、HKU\\<今のユーザーの SID> に書く。
- ブラウザは、書き換えを、すぐには読み直さない(グループポリシーの更新の知らせか、定期の読み直しで読む)。
  書いたあと、同じ確認のなかで gpupdate を動かし、読み直させる。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional

import paths

log = logging.getLogger("vrcss.browserpolicy")

BROWSERS = {"chrome.exe": r"Software\Policies\Google\Chrome",
            "msedge.exe": r"Software\Policies\Microsoft\Edge",
            "brave.exe": r"Software\Policies\BraveSoftware\Brave"}
VALUE = "WindowOcclusionEnabled"
REG_DWORD = 4
ERROR_CANCELLED = 1223                                # Windows の確認で「いいえ」
SID_RE = re.compile(r"S-1-5-21(-\d{1,10}){3,4}")

# 鍵の中身: ({値の名前: (データ, 種類)}, [下の鍵の名前])。鍵がなければ None
Probe = Callable[[str], "Optional[tuple[dict, list]]"]
Elevate = Callable[["list[list[str]]"], str]          # "ok"(動いた) | "declined"(断られた) | "error"(始められない)


def probe(path: str) -> "Optional[tuple[dict, list]]":
    """今のユーザーの鍵(HKCU)を読む。読むだけなら、管理者の権限は要らない。"""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ) as k:
            nsub, nval, _ = winreg.QueryInfoKey(k)
            vals = {}
            for i in range(nval):
                name, data, typ = winreg.EnumValue(k, i)
                vals[name] = (data, typ)
            return vals, [winreg.EnumKey(k, i) for i in range(nsub)]
    except OSError:
        return None




def current_sid() -> str:
    """今のユーザーの SID(取れなければ "")。"""
    try:
        r = subprocess.run([str(paths.system32() / "whoami.exe"), "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                           timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        m = SID_RE.search(r.stdout or "")
        return m.group(0) if m else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _value(cur: "Optional[tuple[dict, list]]") -> "Optional[tuple]":
    if cur is None:
        return None
    return next((v for n, v in cur[0].items() if n.lower() == VALUE.lower()), None)


def _parent(key: str) -> "tuple[str, str]":
    p, _, leaf = key.rpartition("\\")
    return p, leaf


def _add(root: str, key: str, data: int) -> "list[str]":
    return ["add", f"{root}\\{key}", "/v", VALUE, "/t", "REG_DWORD", "/d", str(int(data)), "/f"]


def plan_apply(keys, read: Probe, root: str) -> "tuple[dict, list[list[str]]]":
    """元の状態と、書く操作(reg.exe の引数)。すでに 0 の鍵と、見知らぬ種類の値がある鍵は、触らない。"""
    backup, cmds = {}, []
    for key in keys:
        cur = read(key)
        v = _value(cur)
        if v is not None and (v[1] != REG_DWORD or int(v[0]) == 0):
            continue
        backup[key] = {"existed": cur is not None, "parent_existed": read(_parent(key)[0]) is not None,
                       "prev": None if v is None else int(v[0])}
        cmds.append(_add(root, key, 0))
    return backup, cmds


def plan_restore(backup: dict, read: Probe, root: str) -> "list[list[str]]":
    """元に戻す操作。この設定のために作った鍵は、ほかに何も入っていなければ、消す。"""
    cmds = []
    for key, b in backup.items():
        cur = read(key)
        if cur is None:
            continue
        if b["prev"] is not None:
            cmds.append(_add(root, key, b["prev"]))
            continue
        others = [n for n in cur[0] if n.lower() != VALUE.lower()] + list(cur[1])
        if not b["existed"] and not others:
            cmds.append(["delete", f"{root}\\{key}", "/f"])
            parent, leaf = _parent(key)
            pc = read(parent)
            if not b["parent_existed"] and pc is not None and not pc[0] and [s.lower() for s in pc[1]] == [leaf.lower()]:
                cmds.append(["delete", f"{root}\\{parent}", "/f"])
        elif _value(cur) is not None:
            cmds.append(["delete", f"{root}\\{key}", "/v", VALUE, "/f"])
    return cmds


def is_applied(backup: dict, read: Probe) -> bool:
    return all((v := _value(read(k))) is not None and v[1] == REG_DWORD and int(v[0]) == 0 for k in backup)


def is_restored(backup: dict, read: Probe) -> bool:
    for key, b in backup.items():
        v = _value(read(key))
        if b["prev"] is None:
            if v is not None:
                return False
        elif v is None or v[1] != REG_DWORD or int(v[0]) != b["prev"]:
            return False
    return True


def clean_backup(d) -> dict:
    """控えのファイルの中身を、安全な形にそろえる。わからない値は、「消す」「鍵は残す」の側に倒す。"""
    if not isinstance(d, dict) or not isinstance(d.get("sid"), str) or not SID_RE.fullmatch(d["sid"]):
        return {}
    keys = {}
    for key, b in (d.get("keys") or {}).items() if isinstance(d.get("keys"), dict) else ():
        if key not in BROWSERS.values() or not isinstance(b, dict):
            continue
        prev = b.get("prev")
        ok_prev = isinstance(prev, int) and not isinstance(prev, bool) and 0 <= prev <= 0xFFFFFFFF
        keys[key] = {"existed": b.get("existed") is not False, "parent_existed": b.get("parent_existed") is not False,
                     "prev": prev if ok_prev else None}
    return {"sid": d["sid"], "keys": keys} if keys else {}


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wt.HWND), ("lpVerb", wt.LPCWSTR),
                ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR), ("lpDirectory", wt.LPCWSTR), ("nShow", ctypes.c_int),
                ("hInstApp", wt.HINSTANCE), ("lpIDList", ctypes.c_void_p), ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY),
                ("dwHotKey", wt.DWORD), ("hIconOrMonitor", wt.HANDLE), ("hProcess", wt.HANDLE)]


def command_line(cmds: "list[list[str]]", sysdir: Optional[Path] = None) -> "tuple[str, str]":
    """(cmd.exe のフルパス, 引数)。reg.exe の操作のあと、gpupdate で、ブラウザに読み直させる。
    引数は、この中の定数(鍵の名前・数・SID の形をした文字)だけで作る(外から来た文字は、入らない)。"""
    sysdir = sysdir or paths.system32()
    steps = [[str(sysdir / "reg.exe"), *c, "/reg:64"] for c in cmds]
    steps.append([str(sysdir / "gpupdate.exe"), "/target:computer", "/force", "/wait:0"])   # 待たない(再起動などの問いで止まらない)
    line = " & ".join(subprocess.list2cmdline(s) for s in steps)
    return str(sysdir / "cmd.exe"), f'/d /s /c "{line}"'


def run_elevated(cmds: "list[list[str]]", timeout: float = 180.0) -> str:
    """reg.exe の操作を、管理者として、まとめて行う(Windows の確認が 1 回出る)。"""
    exe, params = command_line(cmds)
    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x40 | 0x100                         # NOCLOSEPROCESS | NOASYNC
    info.lpVerb, info.lpFile, info.lpParameters, info.nShow = "runas", exe, params, 0
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    k32.CloseHandle.argtypes = [wt.HANDLE]
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.get_last_error()
        if err == ERROR_CANCELLED:
            log.info("ブラウザの設定: Windows の確認で、断られました")
            return "declined"
        log.warning("ブラウザの設定: 管理者として始められません(エラー %d)", err)
        return "error"
    if info.hProcess:
        k32.WaitForSingleObject(info.hProcess, int(timeout * 1000))
        k32.CloseHandle(info.hProcess)
    return "ok"


class BrowserPolicy:
    """設定を入れて、アプリを閉じるときに戻す。元の状態は state_file に残す(あれば、まだ戻していない)。"""

    def __init__(self, state_file: Path, elevate: Elevate = run_elevated, read: Probe = probe,
                 sid: Callable[[], str] = current_sid) -> None:
        self._file, self._elevate, self._read, self._sid = state_file, elevate, read, sid
        self._lock = threading.Lock()
        self._busy = False
        self._sid_cache: Optional[str] = None
        self.declined = False                         # 断られた(配信を始め直すまで、もう聞かない)

    def _load(self) -> dict:
        """控えを読む。今のユーザーと違う SID の控えは、使わない(書き換えられた控えで、ほかのユーザーの設定に触らない)。"""
        try:
            d = clean_backup(json.loads(self._file.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return {}
        if d and d["sid"] != self._current():
            log.warning("ブラウザの設定: 控えが、今のユーザーのものではないため、使いません")
            return {}
        return d

    def _current(self) -> str:
        if self._sid_cache is None:
            sid = self._sid()
            self._sid_cache = sid if SID_RE.fullmatch(sid or "") else ""
        return self._sid_cache

    def _save(self, d: dict) -> None:
        if not d.get("keys"):
            self._forget()
            return
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._file)

    def _forget(self) -> None:
        try:
            self._file.unlink()
        except FileNotFoundError:
            pass

    def _root(self, sid: str) -> str:
        return f"HKU\\{sid}"

    def applied(self, exe: str) -> bool:
        """そのブラウザに、いま設定が入っているか(レジストリを読むだけ。確認は出さない)。"""
        key = BROWSERS.get(exe.lower())
        return key is not None and is_applied({key: {}}, self._read)

    def ensure(self, exe: str) -> str:
        """そのブラウザに、設定を入れる。Windows の確認の答えを待つ(長く止まる)。
        "applied" | "already" | "declined" | "failed" | "busy" | "skip"(ブラウザではない)。"""
        key = BROWSERS.get(exe.lower())
        if key is None:
            return "skip"
        with self._lock:
            if self._busy:
                return "busy"
            if self.declined:
                return "declined"
            data = self._load()
            sid = self._current()
            if not sid:
                return "failed"
            keys = data.get("keys", {})
            if key in keys:                           # 前に入れた分(落ちたあとも含む): 元の状態の控えは、書き換えない
                if is_applied({key: keys[key]}, self._read):
                    return "already"
                cmds = [_add(self._root(sid), key, 0)]
            else:
                backup, cmds = plan_apply([key], self._read, self._root(sid))
                if not cmds:
                    return "already"                  # 利用者が、もともと 0 にしている
                keys.update(backup)
                self._save({"sid": sid, "keys": keys})   # 書く前に、元の状態を残す
            self._busy = True
        status = "error"
        try:
            status = self._elevate(cmds)
        finally:
            with self._lock:
                self._busy = False
                entry = {key: keys[key]}
                if is_applied(entry, self._read):
                    result = "applied"
                else:
                    result = "declined" if status == "declined" else "failed"
                    self.declined = self.declined or status == "declined"
                    data = self._load()                  # 閉じる処理などで、ほかの鍵の分が変わっていることがある
                    if data and key in data["keys"] and is_restored(entry, self._read):
                        del data["keys"][key]            # 何も変わっていない
                        self._save(data)
        if result == "applied":
            log.info("ブラウザの設定: %s が、隠れても描き続けるようにしました", exe)
        return result

    def restore(self) -> bool:
        """元に戻す(入れていなければ、何もしない)。戻せたら True。確認の答えを待っている最中は、戻さない(次に閉じるときに戻す)。"""
        with self._lock:
            if self._busy:
                log.info("ブラウザの設定: 確認の答えを待っているため、次に閉じるときに戻します")
                return False
            data = self._load()
            if not data or is_restored(data["keys"], self._read):
                self._forget()
                return True
            cmds = plan_restore(data["keys"], self._read, self._root(data["sid"]))
            self._busy = True
        try:
            if cmds:
                self._elevate(cmds)
        finally:
            with self._lock:
                self._busy = False
                done = is_restored(data["keys"], self._read)
                if done:                                 # 戻した鍵の分だけ、控えから消す(答えを待つ間に、起動し直したアプリが足した分は、残す)
                    cur = self._load()
                    for key in data["keys"]:
                        cur.get("keys", {}).pop(key, None)
                    self._save(cur)
        if done:
            log.info("ブラウザの設定: 元に戻しました")
        else:
            log.warning("ブラウザの設定を、元に戻せませんでした(次にアプリを閉じるときに、もう一度戻します)")
        return done

    def tidy(self) -> None:
        """起動のとき: 前に戻し終えていた(閉じたあとに確認へ答えた等)なら、控えを消す。確認は出さない。"""
        with self._lock:
            data = self._load()
            if not data or is_restored(data["keys"], self._read):
                self._forget()
