"""YouTube の音声付き 1080p(許可時は 720p) HLS リンク取得・エンジン更新・見張り。

ログイン・Cookie・ブラウザーセッションを使わず、匿名アクセスのみで解決する。
"""
from __future__ import annotations

import hashlib
import importlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

import paths

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CACHE_TTL = 1200
EXPIRY_MARGIN = 600
UPDATE_CHECK_INTERVAL = 86400
HISTORY_MAX = 20
WORKER_TIMEOUT_SEC = 120

ENGINE_PACKAGES = (
    ("yt-dlp", "yt_dlp", "yt_dlp/__init__.py"),
    ("yt-dlp-ejs", "yt_dlp_ejs", "yt_dlp_ejs/__init__.py"),
)

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
VRC_LOG_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))).parent / "LocalLow/VRChat/VRChat"
VRC_RESOLVE = re.compile(r"\[Video Playback\] Attempting to resolve URL '([^']+)'")


def safe(text: Any) -> str:
    """ログや画面表示向けに URL を伏せる。"""
    return re.sub(r"https?://[^\s\"'<>]+", "[URL omitted]", str(text))


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(value, encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_json(path: Path, value: Any) -> None:
    _atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None


def _read_json_dict(path: Path) -> dict[str, Any]:
    v = _read_json(path)
    return v if isinstance(v, dict) else {}


def canonical_url(value: Any) -> tuple[str, str]:
    """YouTube の URL を検証し、(video_id, 正規化済み watch URL) を返す。"""
    try:
        p = urlparse(value.strip())
        if (
            p.scheme not in ("https", "http")
            or p.hostname not in (
                "youtube.com",
                "www.youtube.com",
                "m.youtube.com",
                "music.youtube.com",
                "youtu.be",
            )
            or p.username
            or p.password
        ):
            raise ValueError
        parts = p.path.strip("/").split("/")
        if p.hostname == "youtu.be":
            vid = parts[0] if len(parts) == 1 else ""
        elif len(parts) == 2 and parts[0] in ("shorts", "live", "embed"):
            vid = parts[1]
        elif p.path == "/watch":
            vid = parse_qs(p.query).get("v", [""])[0]
        else:
            vid = ""
        if not VIDEO_ID.fullmatch(vid):
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError("YouTubeの動画URLを入力してください（watch / shorts / live / youtu.be）。") from None
    return vid, f"https://www.youtube.com/watch?v={vid}"


def direct_expiry(direct: Any) -> int:
    """manifest.googlevideo.com の HLS URL から有効期限(UNIX 秒)を返す。対象外は 0。"""
    try:
        p = urlparse(direct)
        if (
            p.scheme != "https"
            or not (p.hostname or "").endswith(".googlevideo.com")
            or p.username
            or p.password
            or "/api/manifest/hls_" not in p.path
        ):
            return 0
        match = re.search(r"/expire/(\d+)(?:/|$)", p.path)
        return int(match[1] if match else parse_qs(p.query).get("expire", ["0"])[0])
    except (ValueError, TypeError, AttributeError):
        return 0


def quality_height(width: Any, height: Any) -> int:
    if not (_number(width) and _number(height)):
        return 0
    return int(min(width, height))


def valid_record(direct: Any, s: Any, vid: str, allow720: bool, verify: bool = False, now: Optional[float] = None) -> bool:
    """取得済みレコードが画質・音声・期限・URL 整合性を満たすか検査する。"""
    now = time.time() if now is None else now
    if not isinstance(s, dict):
        return False
    if s.get("id") != vid or s.get("acodec") in (None, "none") or not str(s.get("vcodec", "")).startswith("avc1"):
        return False
    if not all(_number(s.get(k)) for k in ("width", "height", "expires_unix", "resolved_at_unix")):
        return False
    qh = quality_height(s["width"], s["height"])
    return (
        s["width"] >= 64
        and s["height"] >= 64
        and (720 if allow720 else 1080) <= qh <= 1080
        and (not verify or s.get("resolver_preserved") is True or s.get("verify_skipped") is True)
        and 0 <= now - s["resolved_at_unix"] < CACHE_TTL
        and s["expires_unix"] == direct_expiry(direct)
        and s["expires_unix"] > now + EXPIRY_MARGIN
    )


def audio_lang_score(f: dict[str, Any]) -> int:
    """音声トラックの優先度スコア(日本語オリジナル > 日本語 > 未指定 > オリジナル > 他言語)。"""
    lang = str(f.get("language") or "").lower()
    note = str(f.get("format_note") or "").lower()
    lpref = f.get("language_preference")
    is_ja = (
        lang in ("ja", "jpn", "japanese")
        or lang.startswith("ja-")
        or lang.startswith("ja_")
        or "japanese" in note
        or "日本語" in note
    )
    is_orig = (_number(lpref) and lpref >= 10) or "original" in note
    if is_ja and is_orig:
        return 4
    if is_ja:
        return 3
    if not lang:
        return 2
    if is_orig:
        return 1
    return 0


def choose_hls(info: dict[str, Any], allow720: bool) -> Optional[dict[str, Any]]:
    """音声付き(H.264 + AAC)の HLS 形式から最適なものを 1 つ選ぶ。"""
    candidates = []
    now = time.time()
    for f in info.get("formats", [info]):
        if not isinstance(f, dict):
            continue
        qh = quality_height(f.get("width"), f.get("height"))
        if (
            (720 if allow720 else 1080) <= qh <= 1080
            and str(f.get("vcodec", "")).startswith("avc1")
            and str(f.get("acodec", "")).startswith("mp4a")
            and direct_expiry(f.get("url", "")) > now + EXPIRY_MARGIN
        ):
            candidates.append(f)
    if not candidates:
        return None
    picked = max(
        candidates,
        key=lambda v: (
            quality_height(v.get("width"), v.get("height")),
            audio_lang_score(v),
            v.get("fps") or 0,
            v.get("tbr") or 0,
        ),
    )
    return dict(info, **picked)


def verify_vrc(direct: str) -> bool:
    """VRChat 向けの最小疎通確認: HTTP で HLS プレイリストの先頭(#EXTM3U)を確かめる。"""
    if direct_expiry(direct) <= 0:
        return False
    req = urllib.request.Request(direct, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-63"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            head = resp.read(64).decode("utf-8", errors="replace")
            return resp.status in (200, 206) and "#EXTM3U" in head
    except Exception:
        return False


def find_node(explicit: str = "") -> str:
    """同梱の bin/node.exe または環境の Node.js を探す。"""
    candidates = [
        explicit or os.environ.get("HDURL_NODE", ""),
        str(paths.resource_dir() / "bin" / "node.exe"),
        str(paths.app_dir() / "bin" / "node.exe"),
        str(paths.resource_dir() / "node.exe"),
        shutil.which("node") or "",
        str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "node.exe"),
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return str(Path(c).resolve())
    raise RuntimeError("Node.jsが見つかりません。同梱の bin\\node.exe を確認してください。")


class _Logger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def debug(self, msg: Any) -> None:
        pass

    def warning(self, msg: Any) -> None:
        self.warnings.append(safe(msg)[:350])

    def error(self, msg: Any) -> None:
        pass


class ResolverError(RuntimeError):
    def __init__(self, message: str, code: str, diagnostics: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.diagnostics = diagnostics or {}


def _extraction_failure(diagnostics: dict[str, Any]) -> ResolverError:
    messages = diagnostics.get("warnings", []) + [a.get("error", "") for a in diagnostics.get("attempts", [])]
    lower_msgs = [str(m).lower() for m in messages]
    bot_check = any("sign in to confirm" in m and "bot" in m for m in lower_msgs)
    embed_disabled = any("playback on other websites has been disabled" in m for m in lower_msgs)
    age_restricted = any("sign in to confirm your age" in m or "age-restricted" in m for m in lower_msgs)
    members_only = any("members-only" in m or "join this channel" in m for m in lower_msgs)
    unavailable = any(
        k in m
        for m in lower_msgs
        for k in ("private video", "video unavailable", "has been removed", "not available in your country", "this live event will begin")
    )
    has_formats = any(a.get("format_count", 0) > 0 for a in diagnostics.get("attempts", []))
    muxed_all = [h for a in diagnostics.get("attempts", []) for h in a.get("muxed_heights", []) if _number(h)]
    max_h = int(max(muxed_all)) if muxed_all else 0
    if bot_check and not has_formats:
        return ResolverError("YouTubeのボット確認により動画情報を取得できませんでした。時間を置いて再試行してください。", "YOUTUBE_BOT_CHECK", diagnostics)
    if embed_disabled and not muxed_all:
        return ResolverError("この動画は埋め込み再生が禁止されているため、匿名では1080pリンクを取得できません。", "EMBED_DISABLED", diagnostics)
    if age_restricted and not has_formats:
        return ResolverError("この動画は年齢制限があるため、匿名では取得できません。", "AGE_RESTRICTED", diagnostics)
    if members_only and not has_formats:
        return ResolverError("この動画はチャンネルメンバー限定のため取得できません。", "MEMBERS_ONLY", diagnostics)
    if unavailable and not has_formats:
        return ResolverError("この動画は非公開・削除済み・地域制限または配信開始前のため取得できません。", "VIDEO_UNAVAILABLE", diagnostics)
    if 0 < max_h < 720:
        return ResolverError(f"この動画の最高画質は {max_h}p までのため、HD(720p以上)のリンクはありません。", "LOW_RESOLUTION_ONLY", diagnostics)
    if 720 <= max_h < 1080 and diagnostics.get("allow720") is False:
        return ResolverError(f"この動画の最高画質は {max_h}p までです(1080pなし)。設定で「1080pがなければ720pを許可」をオンにすると取得できます。", "ONLY_720P_AVAILABLE", diagnostics)
    if not has_formats:
        return ResolverError("再生形式を取得できませんでした。回線状況を確認して再試行してください。", "NO_FORMATS", diagnostics)
    return ResolverError("この動画には指定画質の音声付きHLSリンクがありません。", "HD_UNAVAILABLE", diagnostics)


def _parse_version(text: Any):
    try:
        from packaging.version import Version
        return Version(str(text))
    except Exception:
        return tuple(int(p) for p in re.findall(r"\d+", str(text)))


def overlay_dir(out: Path | str) -> Path:
    return Path(out) / "yt-dlp-overlay"


def bundled_engine_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    try:
        import importlib.metadata as md
        for dist_name, _, _ in ENGINE_PACKAGES:
            try:
                versions[dist_name] = md.version(dist_name)
            except md.PackageNotFoundError:
                pass
    except Exception:
        pass
    if "yt-dlp" not in versions:
        try:
            import yt_dlp.version as yv
            versions["yt-dlp"] = getattr(yv, "__version__", "")
        except Exception:
            pass
    return versions


def active_engine_versions(out: Path | str) -> dict[str, str]:
    versions = bundled_engine_versions()
    ov = overlay_dir(out)
    meta = _read_json_dict(ov / "meta.json")
    ov_vers = meta.get("packages", {}) if isinstance(meta.get("packages"), dict) else {}
    for dist_name, _, marker in ENGINE_PACKAGES:
        if (ov / marker).is_file() and isinstance(ov_vers.get(dist_name), str) and ov_vers[dist_name]:
            versions[dist_name] = ov_vers[dist_name]
    return versions


def activate_engine_overlay(out: Path | str) -> Optional[str]:
    ov = overlay_dir(out)
    if (ov / "yt_dlp/__init__.py").is_file() or (ov / "yt_dlp_ejs/__init__.py").is_file():
        ov_str = str(ov.resolve())
        if ov_str not in sys.path:
            sys.path.insert(0, ov_str)
        return ov_str
    return None


def _import_yt_dlp(out: Path | str):
    ov_str = activate_engine_overlay(out)
    try:
        return importlib.import_module("yt_dlp")
    except Exception:
        if ov_str and ov_str in sys.path:
            sys.path.remove(ov_str)
            for mod in list(sys.modules):
                if mod == "yt_dlp" or mod.startswith("yt_dlp.") or mod == "yt_dlp_ejs" or mod.startswith("yt_dlp_ejs."):
                    sys.modules.pop(mod, None)
            try:
                return importlib.import_module("yt_dlp")
            except ImportError:
                pass
        raise RuntimeError("yt-dlp が見つかりません。同梱の依存関係を確認してください。") from None


def _fetch_latest_wheel(dist_name: str) -> tuple[str, str, str]:
    req = urllib.request.Request(
        f"https://pypi.org/pypi/{dist_name}/json",
        headers={"User-Agent": "VRChatScreenShare (+yt-dlp-auto-updater)"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    best_ver, best_str, best_file = None, "", None
    for ver_str, files in data.get("releases", {}).items():
        if not isinstance(files, list):
            continue
        whl = next(
            (
                f
                for f in files
                if isinstance(f, dict)
                and str(f.get("filename", "")).endswith("-py3-none-any.whl")
                and not f.get("yanked")
            ),
            None,
        )
        if not whl or not whl.get("url"):
            continue
        parsed = _parse_version(ver_str)
        if best_ver is None or parsed > best_ver:
            best_ver, best_str, best_file = parsed, ver_str, whl
    if not best_file:
        raise RuntimeError(f"{dist_name} の更新ファイルが見つかりませんでした。")
    sha256 = (best_file.get("digests") or {}).get("sha256", "")
    return best_str, best_file["url"], sha256


def _download_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "VRChatScreenShare (+yt-dlp-auto-updater)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def extract_wheel_safe(whl_bytes: bytes, dest_dir: Path | str) -> None:
    """zip-slip を防ぎつつ wheel (zip) を展開する。"""
    dest_root = Path(dest_dir).resolve()
    with zipfile.ZipFile(io.BytesIO(whl_bytes)) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or name.endswith("/") or name.startswith(("/", "\\")):
                continue
            parts = Path(name).parts
            if ".." in parts or (parts and ":" in parts[0]):
                continue
            target = (dest_root / name).resolve()
            if not target.is_relative_to(dest_root) or target == dest_root:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def update_engine(
    data_dir: Path | str,
    force: bool = False,
    fetch_latest: Optional[Callable[[str], tuple[str, str, str]]] = None,
    download: Optional[Callable[[str], bytes]] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """PyPI から最新の yt-dlp / yt-dlp-ejs (py3-none-any.whl) を取得し、overlay へ安全に展開する。"""
    out = Path(data_dir)
    ov = overlay_dir(out)
    meta = _read_json_dict(ov / "meta.json")
    now = time.time()
    current = active_engine_versions(out)
    last_checked = meta.get("checked_at_unix", 0)
    if not force and _number(last_checked) and 0 <= now - last_checked < UPDATE_CHECK_INTERVAL:
        return {"updated": False, "skipped": True, "versions": current, "message": "更新チェック済み"}

    fetch_fn = fetch_latest or _fetch_latest_wheel
    download_fn = download or _download_bytes

    if progress:
        progress("取得エンジン(yt-dlp)の更新を確認しています…")

    to_install = []
    for dist_name, mod_name, marker in ENGINE_PACKAGES:
        latest_ver, url, sha256 = fetch_fn(dist_name)
        cur_ver = current.get(dist_name, "")
        if not cur_ver or _parse_version(latest_ver) > _parse_version(cur_ver):
            to_install.append((dist_name, mod_name, marker, latest_ver, url, sha256))

    if not to_install:
        meta_new = dict(meta, checked_at_unix=now, packages=meta.get("packages", {}))
        try:
            _atomic_json(ov / "meta.json", meta_new)
        except OSError:
            pass
        return {"updated": False, "skipped": False, "versions": current, "message": "最新です"}

    tmp = out / f"yt-dlp-overlay.tmp-{uuid.uuid4().hex}"
    tmp.mkdir(parents=True, exist_ok=True)
    updated_pkgs = dict(meta.get("packages", {}) if isinstance(meta.get("packages"), dict) else {})
    try:
        for dist_name, mod_name, _marker in ENGINE_PACKAGES:
            if not any(item[0] == dist_name for item in to_install):
                src_mod = ov / mod_name
                if src_mod.is_dir():
                    shutil.copytree(src_mod, tmp / mod_name, dirs_exist_ok=True)

        for dist_name, _mod_name, marker, latest_ver, url, sha256 in to_install:
            if progress:
                progress(f"{dist_name} {latest_ver} をダウンロードしています…")
            whl_bytes = download_fn(url)
            if not sha256 or hashlib.sha256(whl_bytes).hexdigest().lower() != str(sha256).lower():
                raise RuntimeError(f"{dist_name} の検証(SHA256)に失敗しました。")
            extract_wheel_safe(whl_bytes, tmp)
            if not (tmp / marker).is_file():
                raise RuntimeError(f"{dist_name} の展開結果が不正です。")
            updated_pkgs[dist_name] = latest_ver

        _atomic_json(tmp / "meta.json", {"checked_at_unix": now, "updated_at_unix": now, "packages": updated_pkgs})
        old_backup = out / f"yt-dlp-overlay.old-{uuid.uuid4().hex}"
        try:
            if ov.exists():
                ov.replace(old_backup)
            tmp.replace(ov)
        finally:
            if old_backup.exists():
                shutil.rmtree(old_backup, ignore_errors=True)

        final_versions = active_engine_versions(out)
        summary = ", ".join(f"{d} {v}" for d, _, _, v, _, _ in to_install)
        return {"updated": True, "skipped": False, "versions": final_versions, "message": f"更新完了: {summary}"}
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def _cached_result(value: str, out: Path, allow720: bool = False) -> Optional[tuple[str, dict[str, Any]]]:
    vid, _ = canonical_url(value)
    s = _read_json_dict(out / f"{vid}-summary.json")
    try:
        direct = (out / f"{vid}-HD-url.txt").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if valid_record(direct, s, vid, allow720, verify=False):
        return direct, dict(s, cache_hit=True)
    return None


def resolve(
    value: str,
    out: Path | str,
    allow720: bool = False,
    verify: bool = True,
    force: bool = False,
    progress: Callable[[str], None] = lambda _m: None,
    node: str = "",
) -> tuple[str, dict[str, Any]]:
    """YouTube の URL から音声付き 1080p(許可時は 720p)の HLS リンクを匿名で取得する。"""
    started = time.perf_counter()
    out = Path(out)
    vid, url = canonical_url(value)
    if not force:
        cached = _cached_result(value, out, allow720)
        if cached:
            if progress:
                progress("期限内のリンクを再利用しています…")
            return cached[0], dict(cached[1], elapsed_seconds=round(time.perf_counter() - started, 3))

    yt_dlp = _import_yt_dlp(out)
    node_path = find_node(node)
    version = subprocess.run([node_path, "--version"], capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW)
    match = re.match(r"v(\d+)\.", version.stdout.strip())
    if version.returncode or not match or int(match[1]) < 22:
        raise RuntimeError("Node.js 22以降が必要です。同梱の bin\\node.exe を確認してください。")

    progress("YouTubeから音声付きHD形式を取得しています…")
    logger = _Logger()
    opts = dict(
        quiet=True,
        no_warnings=False,
        logger=logger,
        skip_download=True,
        noplaylist=True,
        extractor_args={"youtube": {"player_client": ["web_embedded"], "skip": ["dash"]}},
        format="best",
        ignore_no_formats_error=True,
        js_runtimes={"node": {"path": node_path}},
        cachedir=str(out / "yt-dlp-cache"),
        socket_timeout=15,
        retries=0,
        extractor_retries=0,
        plugin_dirs=[],
    )
    extract_started = time.perf_counter()
    clients = ["web_embedded", "web_safari"]
    attempts: list[dict[str, Any]] = []
    info: Optional[dict[str, Any]] = None

    def run_attempt(client: str, source_address: Optional[str] = None) -> Optional[dict[str, Any]]:
        run_opts = dict(opts, extractor_args={"youtube": {"player_client": [client], "skip": ["dash"]}})
        if source_address:
            run_opts["source_address"] = source_address
        warn_start = len(logger.warnings)
        with yt_dlp.YoutubeDL(run_opts) as y:
            raw = y.extract_info(url, download=False)
        if not isinstance(raw, dict):
            raise RuntimeError("動画情報を取得できませんでした。")
        formats = raw.get("formats", [raw])
        ip_tag = "[ipv4]" if source_address == "0.0.0.0" else ""
        new_warnings = logger.warnings[warn_start:]
        bot_warn = any("sign in to confirm" in w.lower() and "bot" in w.lower() for w in new_warnings)
        attempts.append(
            {
                "client": client + ip_tag,
                "format_count": len(formats),
                "bot_check": bot_warn,
                "muxed_heights": sorted(
                    {f["height"] for f in formats if _number(f.get("height")) and f.get("acodec") not in (None, "none")}
                ),
                "hls_hd_count": sum(
                    1
                    for f in formats
                    if _number(f.get("height"))
                    and f["height"] >= 720
                    and f.get("acodec") not in (None, "none")
                    and direct_expiry(f.get("url", ""))
                ),
            }
        )
        return choose_hls(raw, allow720)

    # IPv4(0.0.0.0) を先に試し、接続できない場合のみ通常ソケットへフォールバックする
    for src_addr in ("0.0.0.0", None):
        if info is not None:
            break
        skip_rest_for_addr = False
        for client in clients:
            progress("YouTubeのHD形式を確認しています…" if not attempts else "別の取得方式でHD形式を確認しています…")
            try:
                info = run_attempt(client, source_address=src_addr)
                if info:
                    break
                if attempts and attempts[-1].get("bot_check"):
                    skip_rest_for_addr = True
                    break
                if src_addr == "0.0.0.0" and attempts and attempts[-1].get("format_count", 0) > 0:
                    skip_rest_for_addr = True
            except yt_dlp.utils.DownloadError as retry_error:
                error_text = safe(retry_error)[:350]
                if "sign in to confirm" in error_text.lower() and "bot" in error_text.lower():
                    attempts.append({"client": client + ("[ipv4]" if src_addr else ""), "format_count": 0, "bot_check": True, "error": error_text})
                    break
                if "Requested format is not available" not in str(retry_error) and "No video formats" not in str(retry_error):
                    if src_addr == "0.0.0.0":
                        attempts.append({"client": client + "[ipv4]", "format_count": 0, "error": error_text})
                        break
                    raise
                attempts.append({"client": client + ("[ipv4]" if src_addr else ""), "error": "NO_FORMATS"})
            except OSError as net_err:
                if src_addr == "0.0.0.0":
                    attempts.append({"client": client + "[ipv4]", "format_count": 0, "error": safe(net_err)[:200]})
                    break
                raise
        if info is not None or (src_addr == "0.0.0.0" and skip_rest_for_addr and not any(a.get("bot_check") for a in attempts)):
            break

    muxed_all = [h for a in attempts for h in a.get("muxed_heights", []) if _number(h)]
    diagnostics = {
        "video_id": vid,
        "allow720": allow720,
        "max_muxed_height": int(max(muxed_all)) if muxed_all else 0,
        "attempts": attempts,
        "warnings": logger.warnings,
    }
    _atomic_json(out / "last-diagnostic.json", diagnostics)
    if info is None:
        raise _extraction_failure(diagnostics)

    extract_seconds = time.perf_counter() - extract_started
    direct = info.get("url", "")
    qh = quality_height(info.get("width"), info.get("height"))
    if not (720 if allow720 else 1080) <= qh <= 1080 or info.get("acodec") in (None, "none") or not str(info.get("vcodec", "")).startswith("avc1"):
        raise RuntimeError("指定画質の音声付き動画を取得できませんでした。720pを許可するか、別の動画をお試しください。")
    expiry = direct_expiry(direct)
    if expiry <= time.time() + EXPIRY_MARGIN:
        raise RuntimeError("有効なYouTube HLSリンクを取得できませんでした。再取得してください。")

    verify_started = time.perf_counter()
    vrc_verified = False
    verify_skipped = False
    if verify:
        progress("HLS プレイリストの応答を確認しています…")
        vrc_verified = verify_vrc(direct)
        verify_skipped = not vrc_verified

    s = {k: info.get(k) for k in ("format_id", "width", "height", "vcodec", "acodec", "protocol", "title", "language")}
    s.update(
        id=vid,
        extract_seconds=round(extract_seconds, 3),
        verify_seconds=round(time.perf_counter() - verify_started, 3) if verify else 0,
        resolver_preserved=vrc_verified,
        verify_skipped=verify_skipped,
        expires_unix=expiry,
        expires_local=datetime.fromtimestamp(expiry).isoformat(timespec="minutes"),
        resolved_at_unix=time.time(),
        cache_hit=False,
        elapsed_seconds=round(time.perf_counter() - started, 3),
    )
    if not valid_record(direct, s, vid, allow720, verify=verify):
        raise RuntimeError("取得した動画情報またはリンクの期限が不正です。再取得してください。")
    _atomic_text(out / f"{vid}-HD-url.txt", direct)
    _atomic_json(out / f"{vid}-summary.json", s)
    return direct, s


def _join_app_job(proc: subprocess.Popen) -> None:
    """本体が落ちても、作業のプロセス(と、その子の node.exe)が残らないように、本体と一緒に終わる仕組み(Job)に入れる。"""
    try:
        import engine                       # 本体では、読み込み済み
        engine._JOB.add(proc)
    except Exception:  # noqa: BLE001  (入れられなくても、変換は続ける)
        pass


def stop_worker(process: Optional[subprocess.Popen]) -> None:
    if process is None or process.poll() is not None:
        return
    if os.name == "nt":
        taskkill = str(paths.system32() / "taskkill.exe")
        result = subprocess.run([taskkill, "/PID", str(process.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW, timeout=10)
        if result.returncode and process.poll() is None:
            process.kill()
    else:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def run_worker(job_dir: Path | str) -> int:
    """子プロセスワーカー(`--yt-worker <job_dir>`)の本体。"""
    job = Path(job_dir)
    r = _read_json_dict(job / "request.json")
    try:
        direct, s = resolve(
            r["url"],
            Path(r["out"]),
            bool(r.get("allow720", False)),
            bool(r.get("verify", True)),
            bool(r.get("force", False)),
            lambda m: _atomic_json(job / "progress.json", {"message": m}),
            str(r.get("node", "")),
        )
        _atomic_json(job / "result.json", {"success": True, "direct": direct, "summary": s})
        return 0
    except Exception as e:
        result = {
            "success": False,
            "error": safe(e),
            "code": getattr(e, "code", "RESOLVE_ERROR"),
            "diagnostics": getattr(e, "diagnostics", {}),
        }
        _atomic_json(job / "result.json", result)
        if isinstance(r.get("out"), str):
            _atomic_json(Path(r["out"]) / "last-error.json", result)
        return 1


def clipboard_sequence() -> Optional[int]:
    if os.name == "nt":
        import ctypes
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    return None


def read_clipboard_text() -> Optional[str]:
    """Windows クリップボードのテキスト(CF_UNICODETEXT)を読む。変化検知後のみ呼ぶこと。"""
    if os.name != "nt":
        return None
    import ctypes
    import ctypes.wintypes as wt

    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.OpenClipboard.restype = wt.BOOL
    user32.GetClipboardData.argtypes = [wt.UINT]
    user32.GetClipboardData.restype = wt.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wt.BOOL
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = wt.LPVOID
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalUnlock.restype = wt.BOOL

    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        user32.CloseClipboard()


class ClipboardMonitor:
    """GetClipboardSequenceNumber を使ってクリップボード上の YouTube URL の変化を検知する。"""

    def __init__(self) -> None:
        self.sequence: Any = None
        self.last_video: Optional[str] = None

    def feed(self, text: Optional[str], sequence: Any, enabled: bool = True) -> Optional[str]:
        if sequence == self.sequence:
            return None
        self.sequence = sequence
        if not enabled or not isinstance(text, str):
            return None
        try:
            vid, url = canonical_url(text)
        except ValueError:
            return None
        if vid == self.last_video:
            return None
        self.last_video = vid
        return url


class VrcLogWatcher:
    """VRChat のログ(output_log_*.txt)の末尾を読み、YouTube の URL を 1 件ずつ返す。"""

    def __init__(self, directory: Path | str = VRC_LOG_DIR) -> None:
        self.dir = Path(directory)
        self.path: Optional[Path] = None
        self.pos = 0
        self.tail = ""

    def latest(self) -> Optional[Path]:
        try:
            files = sorted(self.dir.glob("output_log_*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return None
        return files[0] if files else None

    def poll(self) -> list[str]:
        found: list[str] = []
        latest = self.latest()
        if latest is None:
            return found
        try:
            if self.path is None:
                self.path, self.pos = latest, latest.stat().st_size
                return found
            if latest != self.path:
                self.path, self.pos, self.tail = latest, 0, ""
            size = self.path.stat().st_size
            if size < self.pos:
                self.pos, self.tail = 0, ""
            if size == self.pos:
                return found
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read(min(size - self.pos, 1 << 20))
            self.pos += len(data)
        except OSError:
            return found
        text = self.tail + data.decode("utf-8", errors="replace")
        lines = text.split("\n")
        self.tail = lines.pop()
        for line in lines:
            m = VRC_RESOLVE.search(line)
            if not m:
                continue
            try:
                _, url = canonical_url(m.group(1))
            except ValueError:
                continue
            found.append(url)
        return found


class Service:
    """YouTube HD リンク変換・履歴・キャッシュ・エンジン更新の状態管理。"""

    def __init__(self, data_dir: Path | str, runner: Optional[Callable[[str, bool, bool], tuple[str, dict[str, Any]]]] = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._runner = runner if runner is not None else self._default_runner
        self._uses_default_runner = runner is None
        self._lock = threading.RLock()
        self._busy = False
        self._message = ""
        self._error = ""
        self._result: Optional[dict[str, Any]] = None
        self._history: list[dict[str, Any]] = self._load_history()
        self._cache: dict[str, tuple[str, dict[str, Any]]] = {}
        self._updating_engine = False
        self._update_msg = ""
        self._worker_proc: Optional[subprocess.Popen] = None
        self._stopped = False

    def _history_path(self) -> Path:
        return self.data_dir / "history.json"

    def _load_history(self) -> list[dict[str, Any]]:
        raw = _read_json(self._history_path())
        if not isinstance(raw, list):
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            vid = item.get("video_id")
            if not isinstance(vid, str) or not VIDEO_ID.fullmatch(vid) or vid in seen:
                continue
            seen.add(vid)
            out.append(
                {
                    "video_id": vid,
                    "title": str(item.get("title") or vid),
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "resolved_at": item.get("resolved_at", 0),
                }
            )
            if len(out) >= HISTORY_MAX:
                break
        return out

    def _save_history(self, items: list[dict[str, Any]]) -> None:
        try:
            _atomic_json(self._history_path(), items[:HISTORY_MAX])
        except OSError:
            pass

    def _record_history(self, vid: str, summary: dict[str, Any]) -> None:
        entry = {
            "video_id": vid,
            "title": str(summary.get("title") or vid),
            "url": f"https://www.youtube.com/watch?v={vid}",
            "resolved_at": summary.get("resolved_at_unix", time.time()),
        }
        new_hist = [entry] + [h for h in self._history if h.get("video_id") != vid]
        self._history = new_hist[:HISTORY_MAX]
        self._save_history(self._history)

    def _format_result(self, vid: str, direct: str, summary: dict[str, Any]) -> dict[str, Any]:
        qh = quality_height(summary.get("width"), summary.get("height")) or int(summary.get("height") or 0)
        return {
            "url": direct,
            "video_id": vid,
            "title": str(summary.get("title") or vid),
            "height": qh,
            "expires_unix": int(summary["expires_unix"]),
        }

    def _get_cached(self, vid: str, allow720: bool) -> Optional[tuple[str, dict[str, Any]]]:
        cand = self._cache.get(vid)
        if cand and valid_record(cand[0], cand[1], vid, allow720, verify=False):
            return cand[0], dict(cand[1], cache_hit=True)
        s = _read_json_dict(self.data_dir / f"{vid}-summary.json")
        try:
            direct = (self.data_dir / f"{vid}-HD-url.txt").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return None
        if valid_record(direct, s, vid, allow720, verify=False):
            self._cache[vid] = (direct, s)
            return direct, dict(s, cache_hit=True)
        return None

    def _store_cache(self, vid: str, direct: str, summary: dict[str, Any]) -> None:
        if len(self._cache) >= 64:
            self._cache.pop(next(iter(self._cache)))
        self._cache[vid] = (direct, summary)
        try:
            _atomic_text(self.data_dir / f"{vid}-HD-url.txt", direct)
            _atomic_json(self.data_dir / f"{vid}-summary.json", summary)
        except OSError:
            pass

    def _default_runner(self, watch_url: str, force: bool, allow720: bool) -> tuple[str, dict[str, Any]]:
        job_dir = self.data_dir / f"job-{uuid.uuid4().hex}"
        try:
            _atomic_json(
                job_dir / "request.json",
                {
                    "url": watch_url,
                    "out": str(self.data_dir.resolve()),
                    "allow720": bool(allow720),
                    "verify": True,
                    "force": bool(force),
                },
            )
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--yt-worker", str(job_dir.resolve())]
            else:
                cmd = [sys.executable, str(Path(__file__).resolve().with_name("main.py")), "--yt-worker", str(job_dir.resolve())]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )
            _join_app_job(proc)
            with self._lock:
                self._worker_proc = proc
            deadline = time.monotonic() + WORKER_TIMEOUT_SEC
            while proc.poll() is None:
                if self._stopped or time.monotonic() >= deadline:
                    stop_worker(proc)
                    raise RuntimeError("120秒で終了しました。回線を確認して再試行してください。")
                prog = _read_json_dict(job_dir / "progress.json")
                if isinstance(prog.get("message"), str) and prog["message"]:
                    with self._lock:
                        self._message = prog["message"]
                time.sleep(0.2)
            res = _read_json_dict(job_dir / "result.json")
            if not res.get("success"):
                raise RuntimeError(res.get("error") or "HDリンクを取得できませんでした。")
            return str(res["direct"]), dict(res["summary"])
        finally:
            with self._lock:
                self._worker_proc = None
            shutil.rmtree(job_dir, ignore_errors=True)

    def submit(
        self,
        url: str,
        force: bool = False,
        allow720: bool = False,
        on_done: Optional[Callable[[dict[str, Any]], None]] = None,
        auto_update_on_fail: bool = False,
    ) -> tuple[bool, str]:
        try:
            vid, watch_url = canonical_url(url)
        except ValueError as e:
            return False, str(e)

        with self._lock:
            if self._busy:
                return False, "別の動画を変換中です"
            if not force:
                cached = self._get_cached(vid, allow720)
                if cached:
                    direct, summary = cached
                    self._result = self._format_result(vid, direct, summary)
                    self._error = ""
                    self._message = "期限内のリンクを再利用しました"
                    self._record_history(vid, summary)
                    res_copy = dict(self._result)
                    if on_done:
                        threading.Thread(target=on_done, args=(res_copy,), daemon=True).start()
                    return True, "期限内のリンクを再利用しました"

            self._busy = True
            self._result = None
            self._error = ""
            self._message = "取得を開始しました…"

        def run() -> None:
            retried = False
            while True:
                try:
                    direct, summary = self._runner(watch_url, force, allow720)
                    if not valid_record(direct, summary, vid, allow720, verify=False):
                        raise RuntimeError("取得結果の検証に失敗しました。")
                    self._store_cache(vid, direct, summary)
                    formatted = self._format_result(vid, direct, summary)
                    with self._lock:
                        self._result = formatted
                        self._error = ""
                        self._message = "リンクを取得しました"
                        self._record_history(vid, summary)
                        self._busy = False
                    if on_done:
                        try:
                            on_done(dict(formatted))
                        except Exception:
                            pass
                    return
                except Exception as e:
                    if auto_update_on_fail and not retried and self._uses_default_runner and not self._stopped:
                        retried = True
                        try:
                            with self._lock:
                                self._updating_engine = True
                                self._message = "取得エンジン(yt-dlp)の更新を確認しています…"
                            res = update_engine(self.data_dir, force=True)
                            with self._lock:
                                self._updating_engine = False
                                self._update_msg = str(res.get("message") or "")
                            if res.get("updated"):
                                with self._lock:
                                    self._message = "エンジンを更新しました。再取得しています…"
                                continue
                        except Exception:
                            with self._lock:
                                self._updating_engine = False
                    with self._lock:
                        self._result = None
                        self._error = safe(e) or "HDリンクを取得できませんでした。"
                        self._message = ""
                        self._busy = False
                    return

        threading.Thread(target=run, daemon=True).start()
        return True, "取得を開始しました"

    def start_engine_update(self, force: bool = True) -> bool:
        with self._lock:
            if self._updating_engine:
                return False
            self._updating_engine = True
            self._update_msg = "更新を確認しています…"

        def run() -> None:
            try:
                res = update_engine(self.data_dir, force=force)
                with self._lock:
                    self._update_msg = str(res.get("message") or "確認完了")
            except Exception as e:
                with self._lock:
                    self._update_msg = f"更新に失敗: {safe(e)}"
            finally:
                with self._lock:
                    self._updating_engine = False

        threading.Thread(target=run, daemon=True).start()
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            vers = active_engine_versions(self.data_dir)
            return {
                "busy": self._busy,
                "message": self._message,
                "error": self._error,
                "result": dict(self._result) if self._result is not None else None,
                "history": [dict(h) for h in self._history],
                "engine": {
                    "versions": vers,
                    "yt_dlp": vers.get("yt-dlp", ""),
                    "yt_dlp_ejs": vers.get("yt-dlp-ejs", ""),
                    "updating": self._updating_engine,
                    "message": self._update_msg,
                },
            }

    def stop(self) -> None:
        self._stopped = True
        with self._lock:
            proc = self._worker_proc
        stop_worker(proc)
