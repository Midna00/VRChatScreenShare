"""アプリ本体(VRChatScreenShare)の自動更新。

方針(安全のため、次を守る):
- 取得先は、公式の GitHub リポジトリのリリースだけ。HTTPS のみ。リダイレクト先も、許可したホストだけ(updater と同じ)。
- ダウンロードした ZIP は、必ず SHA-256 で照合する(GitHub リリースの digest または同梱の SHA256SUMS.txt)。
  照合できない・一致しないものは、絶対に適用しない。
- ZIP 展開時は zip-slip(親ディレクトリ参照・絶対パス・シンボリックリンク・サイズ超過)を拒否する。
- 置換は _internal のみ /MIR し、インストール先トップフォルダは /E で上書きするため、
  万が一デスクトップ等に直接展開していても無関係なファイルは削除しない。
- 送るのは通常の HTTPS 要求だけ。ユーザー情報は送らない。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

import paths
import updater

log = logging.getLogger("vrcshare.app_updater")

APP_REPO = "Midna00/VRChatScreenShare"
APP_EXE = "VRChatScreenShare.exe"
CATALOG_FILE = "VRChatScreenShare.cat"
MANIFEST_FILE = "release_manifest.json"
# 公式リリース署名証明書(SHA-1 Thumbprint)の許可リスト。署名なし・別署名・改ざんバイナリを拒否する。
ALLOWED_SIGNER_THUMBPRINTS: tuple[str, ...] = (
    "43BC698629D201F16D887197305107F3849B20C6",
)
ASSET_RE = re.compile(r"^VRChatScreenShare-[\d.]+-win64\.zip$", re.IGNORECASE)
CHECKSUM_ASSET = "sha256sums.txt"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_ZIP_BYTES = 300 * 1024 * 1024
MAX_EXTRACTED_BYTES = 800 * 1024 * 1024
MAX_EXTRACTED_FILES = 5000
MAX_CHECKSUM_BYTES = 64 * 1024

DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
_UNSAFE_BATCH_CHARS = set('"\r\n%&|^<>!')
# 更新後の起動確認: 新しい版が起動して、この印を書くまで待つ。書かれなければ、元の版に戻す(C3)
HEALTH_FLAG = "update_ok.flag"
FAILED_NOTICE = "update_failed.txt"
PREVIOUS_DIR = "previous_version"
HEALTH_TIMEOUT_SEC = 60
_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")


class AppUpdateError(Exception):
    pass


def fetch_text(url: str, max_bytes: int = MAX_CHECKSUM_BYTES) -> str:
    """許可された HTTPS ホストから短いテキスト(SHA256SUMS.txt 等)を読む。"""
    with updater._open(url, timeout=15) as r:
        data = r.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise AppUpdateError("チェックサムファイルが大きすぎます")
        return data.decode("utf-8", errors="replace")


def parse_checksum_file(text: str, asset_name: str) -> str:
    """SHA256SUMS.txt (`<hex64>  <filename>`) から対象ファイルの SHA-256 を取り出す。"""
    target = asset_name.strip().lower()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", line)
        if not m:
            continue
        digest = m.group(1).lower()
        name = Path(m.group(2).strip()).name.lower()
        if name == target:
            return digest
    return ""


def _parse_asset_digest(asset: dict) -> str:
    """GitHub Releases API の asset.digest ('sha256:...') から 64 桁 hex を取り出す。"""
    raw = asset.get("digest")
    if isinstance(raw, str) and raw.lower().startswith("sha256:"):
        h = raw.split(":", 1)[1].strip().lower()
        if HEX64_RE.match(h):
            return h
    return ""


def _summarize_notes(body: Any, max_len: int = 220) -> str:
    if not isinstance(body, str):
        return ""
    lines = [ln.strip().lstrip("#*-• ").strip() for ln in body.splitlines()]
    lines = [ln for ln in lines if ln]
    text = " / ".join(lines[:3])
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def _validate_zip_member(info: zipfile.ZipInfo) -> tuple[str, ...]:
    """ZIP エントリの安全性を検証し、正規化された相対パス部品を返す。"""
    raw = info.filename
    if not raw or raw.startswith(("/", "\\")) or ":" in raw:
        raise AppUpdateError(f"不正なパスが含まれています: {raw}")
    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
        raise AppUpdateError(f"シンボリックリンクは展開できません: {raw}")
    parts = [p for p in raw.replace("\\", "/").split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise AppUpdateError(f"親フォルダ参照が含まれています: {raw}")
    return tuple(parts)


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """ZIP を安全に展開し、VRChatScreenShare.exe を含むルートディレクトリを返す。"""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    file_count = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                parts = _validate_zip_member(info)
                if not parts:
                    continue
                target = dest_root.joinpath(*parts).resolve()
                try:
                    target.relative_to(dest_root)
                except ValueError as e:
                    raise AppUpdateError(f"展開先フォルダの外に出るパスです: {info.filename}") from e
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                file_count += 1
                if file_count > MAX_EXTRACTED_FILES:
                    raise AppUpdateError("展開ファイル数が上限を超えています")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > MAX_EXTRACTED_BYTES:
                            raise AppUpdateError("展開後のファイルサイズが大きすぎます")
                        dst.write(chunk)
    except zipfile.BadZipFile as e:
        raise AppUpdateError("ダウンロードした ZIP ファイルが壊れています") from e

    # ルートの検出: 直下 / VRChatScreenShare/ / 単一トップフォルダ
    if (dest_root / APP_EXE).is_file() and (dest_root / APP_EXE).stat().st_size > 0:
        return dest_root
    named = dest_root / "VRChatScreenShare"
    if (named / APP_EXE).is_file() and (named / APP_EXE).stat().st_size > 0:
        return named
    subdirs = [p for p in dest_root.iterdir() if p.is_dir()]
    if len(subdirs) == 1 and (subdirs[0] / APP_EXE).is_file() and (subdirs[0] / APP_EXE).stat().st_size > 0:
        return subdirs[0]
    raise AppUpdateError(f"更新ファイルの中に {APP_EXE} が見つかりません")


def _check_safe_batch_path(p: Path) -> str:
    s = str(p.resolve())
    if any(ch in _UNSAFE_BATCH_CHARS for ch in s):
        raise AppUpdateError(f"インストール先のパスに使えない文字が含まれています: {s}")
    return s


def _powershell_exe() -> str:
    """A9: アプリフォルダやカレントディレクトリからの DLL/EXE 乗っ取りを避けるため PowerShell をフルパスで返す。"""
    sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
    return str(Path(sysroot) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def verify_authenticode_signature(
    exe_path: Path,
    allowed_thumbprints: tuple[str, ...] = ALLOWED_SIGNER_THUMBPRINTS,
    timeout: float = 20.0,
) -> None:
    """展開済みバイナリまたはカタログの Authenticode 署名と許可済み証明書の Thumbprint を検証する。"""
    p = Path(exe_path)
    if not p.is_file():
        raise AppUpdateError(f"署名検証の対象ファイルが見つかりません ({p.name})")
    allowed = {t.strip().upper() for t in allowed_thumbprints if t.strip()}
    if not allowed:
        raise AppUpdateError("許可された署名証明書が設定されていません")
    ps_cmd = (
        "$s = Get-AuthenticodeSignature -LiteralPath $env:VRC_SIG_PATH; "
        "@{ status = [string]$s.Status; "
        "thumb = if ($s.SignerCertificate) { [string]$s.SignerCertificate.Thumbprint } else { '' }; "
        "msg = [string]$s.StatusMessage } | ConvertTo-Json -Compress"
    )
    env = dict(os.environ)
    env["VRC_SIG_PATH"] = str(p.resolve())
    try:
        res = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception as e:
        raise AppUpdateError(f"電子署名の検証を実行できませんでした ({p.name})") from e
    if res.returncode != 0:
        raise AppUpdateError(f"電子署名の検証に失敗しました ({p.name})")
    try:
        info = json.loads((res.stdout or "").strip())
    except Exception as e:
        raise AppUpdateError(f"電子署名の検証結果を読み取れませんでした ({p.name})") from e
    status = str(info.get("status") or "")
    thumb = str(info.get("thumb") or "").strip().upper()
    # 自己署名証明書はルート未信頼のため Status=UnknownError になるが、ハッシュ改ざん時は HashMismatch、未署名は NotSigned になる。
    # したがって Status が Valid または UnknownError かつ、証明書の Thumbprint が許可リストに完全一致する場合のみ受理する。
    if status not in ("Valid", "UnknownError") or not thumb or thumb not in allowed:
        log.warning("Authenticode 検証拒否: file=%s status=%s thumb=%s", p.name, status, thumb)
        raise AppUpdateError(f"更新ファイルの電子署名を検証できませんでした ({p.name}: {status or 'invalid'})")


def verify_release_package(
    src_root: Path,
    expected_version: str = "",
    allowed_thumbprints: tuple[str, ...] = ALLOWED_SIGNER_THUMBPRINTS,
    timeout: float = 40.0,
) -> None:
    """A6: 配布物全体(_internal の DLL/pyd/同梱 exe/スクリプト/UI 含む)を署名済みカタログで検証し、
    さらに署名内マニフェストのバージョン一致で巻き戻し攻撃を防ぐ。"""
    root = Path(src_root).resolve()
    cat_path = root / CATALOG_FILE
    manifest_path = root / MANIFEST_FILE
    # 1) カタログ自体の Authenticode 署名と許可証明書 Thumbprint を検証
    verify_authenticode_signature(cat_path, allowed_thumbprints=allowed_thumbprints, timeout=min(timeout, 20.0))

    # 2) カタログで配布物内の全ファイルを照合(改ざん・削除・未登録ファイルの混入をすべて拒否)
    ps_cmd = (
        "$r = Test-FileCatalog -CatalogFilePath $env:VRC_CAT_PATH -Path $env:VRC_SRC_ROOT "
        "-FilesToSkip $env:VRC_CAT_NAME -Detailed; "
        "@{ status = [string]$r.Status; catCount = [int]$r.CatalogItems.Count; "
        "pathCount = [int]$r.PathItems.Count } | ConvertTo-Json -Compress"
    )
    env = dict(os.environ)
    env["VRC_CAT_PATH"] = str(cat_path)
    env["VRC_SRC_ROOT"] = str(root)
    env["VRC_CAT_NAME"] = CATALOG_FILE
    try:
        res = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception as e:
        raise AppUpdateError("配布パッケージのカタログ検証を実行できませんでした") from e
    if res.returncode != 0:
        raise AppUpdateError("配布パッケージのカタログ検証に失敗しました")
    try:
        info = json.loads((res.stdout or "").strip())
    except Exception as e:
        raise AppUpdateError("配布パッケージのカタログ検証結果を読み取れませんでした") from e
    status = str(info.get("status") or "")
    cat_count = int(info.get("catCount") or 0)
    path_count = int(info.get("pathCount") or 0)
    if status != "Valid" or cat_count <= 0 or cat_count != path_count:
        log.warning("カタログ検証拒否: status=%s cat=%d path=%d", status, cat_count, path_count)
        raise AppUpdateError(f"更新パッケージの改ざん検知により適用を中止しました ({status or 'invalid'})")

    # 3) カタログ保護下の release_manifest.json でアプリ名とバージョン一致を検証(巻き戻し攻撃防止)
    if not manifest_path.is_file():
        raise AppUpdateError("更新パッケージのマニフェストが見つかりません")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise AppUpdateError("更新パッケージのマニフェストを読み取れませんでした") from e
    if not isinstance(manifest, dict) or manifest.get("app") != "VRChatScreenShare":
        raise AppUpdateError("更新パッケージのマニフェストが不正です")
    if expected_version:
        got_ver = str(manifest.get("version") or "").strip()
        if got_ver != expected_version.strip():
            log.warning("マニフェストのバージョン不一致: expected=%s got=%s", expected_version, got_ver)
            raise AppUpdateError(f"更新パッケージのバージョンが一致しません (期待: v{expected_version}, 実際: v{got_ver or '?'})")

    # 4) 主要実行ファイルの直接署名も重ねて検証
    verify_authenticode_signature(root / APP_EXE, allowed_thumbprints=allowed_thumbprints, timeout=min(timeout, 20.0))
    proccap = root / "_internal" / "bin" / "proccap.exe"
    if proccap.is_file():
        verify_authenticode_signature(proccap, allowed_thumbprints=allowed_thumbprints, timeout=min(timeout, 20.0))


def _system_exe(name: str) -> str:
    """L2: アプリフォルダやカレントディレクトリの同名ファイルを拾わないよう、System32 のフルパスで返す。"""
    sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
    return str(Path(sysroot) / "System32" / name)


def write_apply_script(src_root: Path, install_dir: Path, staging_root: Path, log_file: Path,
                       script_path: Path, new_version: str = "", state_dir: Optional[Path] = None,
                       health_timeout_sec: int = HEALTH_TIMEOUT_SEC, kill_image: str = APP_EXE) -> Path:
    """アプリ終了後に安全にファイルを差し替えて再起動する .cmd スクリプトを書く。

    差し替えたあと、新しい版が起動して HEALTH_FLAG を書くまで待つ。書かれなければ(起動直後に落ちる版を
    配ってしまったとき)、新しい版を止めて元の版に戻し、FAILED_NOTICE を残して元の版を起動する。
    元の版は、成功時に PREVIOUS_DIR へ 1 世代だけ残す(手で戻せるように)。"""
    if new_version and not _VERSION_RE.match(new_version):
        raise AppUpdateError(f"バージョン番号が不正です: {new_version!r}")
    state = Path(state_dir) if state_dir is not None else Path(log_file).parent
    state.mkdir(parents=True, exist_ok=True)
    ok_s = _check_safe_batch_path(state / HEALTH_FLAG)
    failed_s = _check_safe_batch_path(state / FAILED_NOTICE)
    prev_s = _check_safe_batch_path(state / PREVIOUS_DIR)
    taskkill_s = _check_safe_batch_path(Path(_system_exe("taskkill.exe")))
    tries = max(1, int(health_timeout_sec))
    if not re.match(r"^[\w .-]+\.exe$", kill_image):
        raise AppUpdateError("止めるプログラムの名前が不正です")
    src_s = _check_safe_batch_path(src_root)
    dst_s = _check_safe_batch_path(install_dir)
    stg_s = _check_safe_batch_path(staging_root)
    log_s = _check_safe_batch_path(log_file)
    exe_s = _check_safe_batch_path(install_dir / APP_EXE)
    bak_s = _check_safe_batch_path(staging_root / "backup")
    has_internal = (src_root / "_internal").is_dir()

    lines = [
        "@echo off",
        "setlocal",
        "chcp 65001 >nul",
        f'set "SRC={src_s}"',
        f'set "DST={dst_s}"',
        f'set "STG={stg_s}"',
        f'set "BAK={bak_s}"',
        f'set "LOG={log_s}"',
        f'set "EXE={exe_s}"',
        f'set "OK={ok_s}"',
        f'set "FAILED={failed_s}"',
        f'set "PREV={prev_s}"',
        f'set "NEWVER={new_version or "?"}"',
        'echo [%date% %time%] update start >> "%LOG%"',
        # 旧プロセスの終了待ち(最大約 40 秒、VRChatScreenShare.exe のロック解除を待つ)
        "ping -n 3 127.0.0.1 >nul",
        "set /a TRIES=0",
        ":wait_loop",
        '2>nul (>>"%EXE%" call ) && goto do_backup',
        "set /a TRIES+=1",
        "if %TRIES% GEQ 20 goto fail_locked",
        "ping -n 2 127.0.0.1 >nul",
        "goto wait_loop",
        ":do_backup",
        # 途中失敗時に元へ戻せるよう旧バイナリと _internal をステージング内へ退避する
        'mkdir "%BAK%" >nul 2>&1',
        'if exist "%EXE%" copy /Y "%EXE%" "%BAK%\\" >> "%LOG%" 2>&1',
        "if errorlevel 1 goto fail_backup",
    ]
    if has_internal:
        lines += [
            'if exist "%DST%\\_internal" robocopy "%DST%\\_internal" "%BAK%\\_internal" /MIR /R:3 /W:1 /NFL /NDL /NJH /NJS /NP >> "%LOG%" 2>&1',
            "if errorlevel 8 goto fail_backup",
        ]
    lines += [
        ":do_copy",
        # トップフォルダは /E(上書きのみ、無関係なファイルを消さない)
        'robocopy "%SRC%" "%DST%" /E /R:10 /W:1 /NFL /NDL /NJH /NJS /NP >> "%LOG%" 2>&1',
        "if errorlevel 8 goto fail_restore",
    ]
    if has_internal:
        # _internal は PyInstaller 専用ディレクトリのため /MIR で古い DLL も整理する
        lines += [
            'robocopy "%SRC%\\_internal" "%DST%\\_internal" /MIR /R:10 /W:1 /NFL /NDL /NJH /NJS /NP >> "%LOG%" 2>&1',
            "if errorlevel 8 goto fail_restore",
        ]
    lines += [
        'echo [%date% %time%] files replaced, starting the new version >> "%LOG%"',
        'if exist "%OK%" del /q "%OK%" >nul 2>&1',
        'start "" "%EXE%"',
        # 起動確認: 新しい版が起動して OK の印を書くまで待つ(約 1 秒ごと)
        "set /a HT=0",
        ":health_loop",
        'if exist "%OK%" goto healthy',
        "set /a HT+=1",
        f"if %HT% GEQ {tries} goto fail_health",
        "ping -n 2 127.0.0.1 >nul",
        "goto health_loop",
        ":healthy",
        'del /q "%OK%" >nul 2>&1',
        'echo [%date% %time%] update ok (v%NEWVER% started) >> "%LOG%"',
        # 元の版を 1 世代だけ残す(同じドライブなら移動するだけ。できなければ消す)
        'if exist "%PREV%" rmdir /s /q "%PREV%" >nul 2>&1',
        'move "%BAK%" "%PREV%" >nul 2>&1',
        'rmdir /s /q "%STG%" >nul 2>&1',
        'endlocal',
        '(goto) 2>nul & del "%~f0"',
        ":fail_health",
        'echo [%date% %time%] the new version did not start, rolling back >> "%LOG%"',
        # shortcut: 起動した新しい版の PID を cmd では取れないため、名前で止める。別の場所の同名アプリも止まり得る
        f'"{taskkill_s}" /F /IM "{kill_image}" >> "%LOG%" 2>&1',
        "set /a TRIES=0",
        ":health_unlock",
        '2>nul (>>"%EXE%" call ) && goto fail_restore',
        "set /a TRIES+=1",
        "if %TRIES% GEQ 20 goto fail_restore",
        "ping -n 2 127.0.0.1 >nul",
        "goto health_unlock",
        ":fail_locked",
        'echo [%date% %time%] update aborted (exe still locked) >> "%LOG%"',
        'rmdir /s /q "%STG%" >nul 2>&1',
        'start "" "%EXE%"',
        'endlocal',
        '(goto) 2>nul & del "%~f0"',
        ":fail_backup",
        'echo [%date% %time%] update aborted (backup failed) >> "%LOG%"',
        'rmdir /s /q "%STG%" >nul 2>&1',
        'start "" "%EXE%"',
        'endlocal',
        '(goto) 2>nul & del "%~f0"',
        ":fail_restore",
        'echo [%date% %time%] update failed, restoring backup >> "%LOG%"',
        'echo %NEWVER%> "%FAILED%"',
        f'if exist "%BAK%\\{APP_EXE}" copy /Y "%BAK%\\{APP_EXE}" "%EXE%" >> "%LOG%" 2>&1',
    ]
    if has_internal:
        lines += [
            'if exist "%BAK%\\_internal" robocopy "%BAK%\\_internal" "%DST%\\_internal" /MIR /R:5 /W:1 /NFL /NDL /NJH /NJS /NP >> "%LOG%" 2>&1',
        ]
    lines += [
        'rmdir /s /q "%STG%" >nul 2>&1',
        'start "" "%EXE%"',
        'endlocal',
        '(goto) 2>nul & del "%~f0"',
    ]
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return script_path


class AppUpdater:
    def __init__(self, current_version: str, repo: str = APP_REPO,
                 install_dir: Optional[Path] = None, frozen: Optional[bool] = None,
                 temp_root: Optional[Path] = None, state_dir: Optional[Path] = None) -> None:
        self.current_version = current_version
        self.repo = repo
        self.frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
        if install_dir is not None:
            self.install_dir = Path(install_dir)
        elif self.frozen:
            self.install_dir = Path(sys.executable).resolve().parent
        else:
            self.install_dir = paths.resource_dir()
        self.temp_root = Path(temp_root) if temp_root is not None else (Path(tempfile.gettempdir()) / "VRChatScreenShare")
        # 起動確認の印・失敗の知らせ・1 世代前の版を置く場所(設定と同じ、ユーザーごとのフォルダ)
        self.state_dir = Path(state_dir) if state_dir is not None else paths.data_dir()
        self._lock = threading.RLock()
        self._state = "idle"     # idle | checking | available | up_to_date | downloading | verifying | extracting | restarting | error
        self._latest = ""
        self._available = False
        self._progress = 0
        self._status = ""
        self._notes = ""
        self._error = ""
        self._release_url = ""
        self._asset_url = ""
        self._asset_name = ""
        self._asset_size = 0
        self._asset_sha256 = ""
        self._checked_at = 0.0
        self._can_apply_cache: Optional[tuple[bool, str]] = None
        # テスト差し替え用フック
        self.fetch_json: Callable[[str], Any] = updater.fetch_json
        self.fetch_text: Callable[[str], str] = fetch_text
        self.download: Callable[..., str] = updater.download
        self.verify_signatures: Callable[..., None] = self._default_verify_signatures
        self.spawn_helper: Callable[[Path], None] = self._default_spawn_helper
        self._load_failed_notice()

    def _load_failed_notice(self) -> None:
        """前回の更新が起動確認に失敗して元の版に戻ったら、画面に知らせる(知らせは 1 回だけ)。"""
        p = self.state_dir / FAILED_NOTICE
        try:
            ver = p.read_text(encoding="utf-8", errors="replace").strip()[:20]
            p.unlink()
        except OSError:
            return
        ver = ver if _VERSION_RE.match(ver) else ""
        self._state = "error"
        self._error = (f"v{ver} " if ver else "") + "への更新後に起動を確認できなかったため、元の版(v" + \
            f"{self.current_version})に戻しました。詳しくは logs\\update.log をご覧ください"
        self._status = self._error
        log.warning("前回のアプリ更新は失敗し、元の版に戻りました(v%s)", ver or "?")


    def _default_verify_signatures(self, src_root: Path, expected_version: str = "") -> None:
        verify_release_package(src_root, expected_version=expected_version)

    def _can_apply_reason(self, refresh: bool = False) -> tuple[bool, str]:
        if not refresh and self._can_apply_cache is not None:
            return self._can_apply_cache
        if not self.frozen:
            res = (False, "配布版(.exe)で実行しているときだけ、アプリ内から更新できます")
        elif not (self.install_dir / APP_EXE).is_file():
            res = (False, f"インストール先に {APP_EXE} が見つかりません")
        else:
            probe = self.install_dir / f".vrcshare-write-test-{os.getpid()}"
            try:
                probe.write_bytes(b"ok")
                probe.unlink()
                res = (True, "")
            except OSError:
                res = (False, "インストール先フォルダに書き込めません。書き込みできるフォルダへ移してから更新してください")
        self._can_apply_cache = res
        return res

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            can_apply, reason = self._can_apply_reason(refresh=False)
            return {
                "current": self.current_version,
                "latest": self._latest,
                "available": self._available,
                "state": self._state,
                "progress": self._progress,
                "status": self._status,
                "notes": self._notes,
                "error": self._error,
                "repo": self.repo,
                "release_url": self._release_url,
                "can_apply": can_apply,
                "cannot_apply_reason": "" if can_apply else reason,
                "checked_at": self._checked_at,
            }

    def is_busy(self) -> bool:
        with self._lock:
            return self._state in ("checking", "downloading", "verifying", "extracting", "restarting")

    def is_applying(self) -> bool:
        """ダウンロード〜再起動の更新適用中か(R1: 単なる確認中 checking では配信開始を妨げない)。"""
        with self._lock:
            return self._state in ("downloading", "verifying", "extracting", "restarting")

    def check(self, manual: bool = False) -> dict[str, Any]:
        """GitHub Releases の最新版を確認する(同期実行)。"""
        with self._lock:
            if self._state in ("downloading", "verifying", "extracting", "restarting"):
                return self.snapshot()
            self._can_apply_reason(refresh=True)
            prev_available = self._available
            self._state = "checking"
            self._error = ""
            if manual:
                self._status = "新しいバージョンを確認しています…"

        url = f"https://api.github.com/repos/{self.repo}/releases/latest"
        try:
            rel = self.fetch_json(url)
            if not isinstance(rel, dict):
                raise AppUpdateError("リリースの情報を読めませんでした")
            if rel.get("draft") or rel.get("prerelease"):
                with self._lock:
                    self._available = False
                    self._state = "up_to_date" if manual else "idle"
                    self._status = "最新です" if manual else ""
                    self._checked_at = time.time()
                    return self.snapshot()
            tag = str(rel.get("tag_name") or "").strip()
            if not re.fullmatch(r"[vV]?\d+(?:\.\d+){1,3}", tag):           # L2: タグ名は一時フォルダの名前にも使う
                raise AppUpdateError("リリースのタグ名が不正です")
            latest_ver = tag.lstrip("vV")
            latest_tuple = updater.parse_version(latest_ver)
            current_tuple = updater.parse_version(self.current_version)
            if not latest_tuple:
                raise AppUpdateError("バージョン番号を読み取れませんでした")

            assets = rel.get("assets") or []
            zip_asset = next(
                (a for a in assets if isinstance(a, dict) and ASSET_RE.match(str(a.get("name") or ""))),
                None,
            )
            newer = latest_tuple > current_tuple and zip_asset is not None
            sha256 = ""
            if newer and zip_asset is not None:
                sha256 = _parse_asset_digest(zip_asset)
                if not sha256:
                    sums_asset = next(
                        (a for a in assets if isinstance(a, dict)
                         and str(a.get("name") or "").lower() == CHECKSUM_ASSET),
                        None,
                    )
                    if sums_asset and sums_asset.get("browser_download_url"):
                        try:
                            sums_txt = self.fetch_text(str(sums_asset["browser_download_url"]))
                            sha256 = parse_checksum_file(sums_txt, str(zip_asset.get("name") or ""))
                        except Exception:
                            log.warning("SHA256SUMS.txt の取得に失敗しました", exc_info=True)

            with self._lock:
                self._latest = latest_ver
                self._checked_at = time.time()
                self._release_url = str(rel.get("html_url") or "")
                self._notes = _summarize_notes(rel.get("body"))
                if newer and zip_asset is not None:
                    self._available = True
                    self._asset_url = str(zip_asset.get("browser_download_url") or "")
                    self._asset_name = str(zip_asset.get("name") or "")
                    self._asset_size = int(zip_asset.get("size") or 0)
                    self._asset_sha256 = sha256
                    self._state = "available"
                    self._status = f"新しいバージョン v{latest_ver} があります"
                    log.info("アプリの更新あり: v%s -> v%s", self.current_version, latest_ver)
                else:
                    self._available = False
                    self._asset_url = ""
                    self._asset_name = ""
                    self._asset_size = 0
                    self._asset_sha256 = ""
                    self._state = "up_to_date" if manual else "idle"
                    self._status = f"最新です(v{self.current_version})" if manual else ""
        except urllib.error.HTTPError as e:
            with self._lock:
                self._checked_at = time.time()
                if e.code == 404:
                    # まだリリースが 1 件も公開されていないリポジトリ
                    self._available = False
                    self._state = "up_to_date" if manual else "idle"
                    self._status = "公開中のアップデートはまだありません" if manual else ""
                    self._error = ""
                else:
                    log.warning("アプリの更新確認に失敗(HTTP %s)", e.code)
                    self._available = prev_available
                    self._state = "error" if manual else ("available" if prev_available else "idle")
                    self._error = f"確認できませんでした(HTTP {e.code})" if manual else ""
                    self._status = self._error if manual else ""
        except Exception as e:
            log.warning("アプリの更新確認に失敗: %s", e)
            with self._lock:
                self._checked_at = time.time()
                self._available = prev_available
                self._state = "error" if manual else ("available" if prev_available else "idle")
                msg = str(e) if isinstance(e, (AppUpdateError, updater.UpdateError)) else "確認できませんでした(通信環境を確認してください)"
                self._error = msg if manual else ""
                self._status = msg if manual else ""
        return self.snapshot()

    def check_in_background(self, delay: float = 0.0, manual: bool = False) -> bool:
        with self._lock:
            if self.is_busy():
                return False

        def run() -> None:
            if delay > 0:
                time.sleep(delay)
            self.check(manual=manual)

        threading.Thread(target=run, daemon=True, name="app-update-check").start()
        return True

    def _default_spawn_helper(self, script_path: Path) -> None:
        subprocess.Popen(
            [_system_exe("cmd.exe"), "/c", str(script_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
        )

    def apply_in_background(self, on_ready_to_quit: Callable[[], None],
                            can_quit: Optional[Callable[[], bool]] = None) -> tuple[bool, str]:
        """更新をダウンロード・照合・展開・署名検証し、適用スクリプトを起動して on_ready_to_quit を呼ぶ。"""
        with self._lock:
            if self.is_busy():
                return False, "更新を処理中です"
            if not self._available or not self._asset_url:
                return False, "適用できる新しいバージョンがありません。先に確認してください"
            can_apply, reason = self._can_apply_reason(refresh=True)
            if not can_apply:
                return False, reason
            if not HEX64_RE.match(self._asset_sha256):
                return False, "更新ファイルの検証値(SHA-256)がないため、安全のため更新を中止しました"
            asset_url = self._asset_url
            asset_name = self._asset_name
            asset_size = self._asset_size
            expected_sha = self._asset_sha256
            target_ver = self._latest
            self._state = "downloading"
            self._progress = 0
            self._error = ""
            self._status = f"v{target_ver} をダウンロードしています…"

        def run() -> None:
            staging_root = self.temp_root / f"app-update-{target_ver}-{os.getpid()}"
            try:
                if staging_root.exists():
                    shutil.rmtree(staging_root, ignore_errors=True)
                staging_root.mkdir(parents=True, exist_ok=True)
                zip_path = staging_root / (asset_name or "update.zip")

                def on_prog(got: int) -> None:
                    with self._lock:
                        if asset_size > 0:
                            pct = max(1, min(94, int(got * 94 / asset_size)))
                            self._progress = pct
                            self._status = f"v{target_ver} をダウンロードしています… ({pct}%)"
                        else:
                            mb = got / (1024 * 1024)
                            self._status = f"v{target_ver} をダウンロードしています… ({mb:.1f} MB)"

                actual_sha = self.download(asset_url, zip_path, max_bytes=MAX_ZIP_BYTES, progress=on_prog)
                with self._lock:
                    self._state = "verifying"
                    self._progress = 95
                    self._status = "ファイルを検証しています…"
                if actual_sha.lower() != expected_sha.lower():
                    raise AppUpdateError("ファイルの検証(SHA-256)が一致しませんでした")

                with self._lock:
                    self._state = "extracting"
                    self._progress = 97
                    self._status = "更新ファイルを展開しています…"
                extract_dir = staging_root / "extracted"
                src_root = safe_extract_zip(zip_path, extract_dir)
                try:
                    zip_path.unlink()
                except OSError:
                    pass

                with self._lock:
                    self._state = "verifying"
                    self._progress = 99
                    self._status = "電子署名を検証しています…"
                try:
                    self.verify_signatures(src_root, target_ver)
                except TypeError:
                    self.verify_signatures(src_root)

                if can_quit is not None and not can_quit():
                    raise AppUpdateError("配信が始まったため、更新の適用を中止しました。配信終了後にやり直してください")

                log_file = paths.log_dir() / "update.log"
                script_path = self.temp_root / f"apply_update_{os.getpid()}.cmd"
                write_apply_script(src_root, self.install_dir, staging_root, log_file, script_path,
                                   new_version=target_ver, state_dir=self.state_dir)

                with self._lock:
                    self._state = "restarting"
                    self._progress = 100
                    self._status = f"v{target_ver} へ更新して再起動しています…"
                log.info("アプリを v%s へ更新して再起動します", target_ver)
                self.spawn_helper(script_path)
                # UI のポーリングが restarting 表示を拾えるよう少し待ってから終了する
                time.sleep(0.6)
                on_ready_to_quit()
            except Exception as e:
                log.exception("アプリの更新に失敗しました")
                shutil.rmtree(staging_root, ignore_errors=True)
                msg = str(e) if isinstance(e, (AppUpdateError, updater.UpdateError)) else "更新の適用に失敗しました"
                with self._lock:
                    self._state = "error"
                    self._progress = 0
                    self._error = msg
                    self._status = msg

        threading.Thread(target=run, daemon=True, name="app-update-apply").start()
        return True, f"v{target_ver} の更新を始めました"


def mark_started(state_dir: Optional[Path] = None) -> None:
    """起動が済んだことを、更新の適用スクリプトに知らせる(適用スクリプトは、新しい版を起動する前に、この印を消す)。"""
    d = Path(state_dir) if state_dir is not None else paths.data_dir()
    try:
        (d / HEALTH_FLAG).write_text("ok", encoding="utf-8")
    except OSError:
        log.warning("起動確認の印を書けません", exc_info=True)
