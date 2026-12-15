"""同梱している部品(MediaMTX・cloudflared・FFmpeg)の自動更新。

方針(安全のため、次を守る):
- 取得先は、各部品の公式の公開場所(GitHub の公式リポジトリのリリース)だけ。HTTPS のみ。リダイレクト先も、許可したホストだけ。
- ダウンロードした中身は、公開されている SHA-256(GitHub のリリースが示す値)と照合する。cloudflared は、さらに、
  Cloudflare 社の署名(Authenticode)を確認する。照合できないものは、使わない。
- 別の場所(ユーザーのデータフォルダ)に展開して、動作確認(自己テスト)に通ったものだけを、有効にする。
  同梱版は、書き換えない。前の版は 1 つ残す。動かない版は、記録して、使わない(同梱版か前の版に戻る)。
- 更新は、次回の配信開始から効く。配信中は、置き換えない。失敗しても、配信は、止めない。
- 送るのは、通常の HTTPS の要求だけ(アプリ名のみの User-Agent)。ユーザーの情報は、送らない。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

import paths

log = logging.getLogger("vrcshare.updater")

ALLOWED_HOSTS = {"api.github.com", "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com",
                 "github-releases.githubusercontent.com"}
MAX_BYTES = 400 * 1024 * 1024
CHECK_INTERVAL = 24 * 3600
USER_AGENT = "VRChatScreenShare-component-updater"
CREATE_NO_WINDOW = 0x08000000

COMPONENTS: dict[str, dict[str, Any]] = {
    "mediamtx": {"label": "配信サーバー(MediaMTX)", "repo": "bluenviron/mediamtx", "tag": "",
                 "asset": r"^mediamtx_v\d+\.\d+\.\d+_windows_amd64\.zip$", "kind": "zip", "exe": "mediamtx.exe", "need_digest": True},
    "cloudflared": {"label": "外部公開(cloudflared)", "repo": "cloudflare/cloudflared", "tag": "",
                    "asset": r"^cloudflared-windows-amd64\.exe$", "kind": "exe", "exe": "cloudflared.exe",
                    "signer": "Cloudflare, Inc.", "need_digest": False},
    # FFmpeg は、同じ系統(n8.1)の、最新のビルドだけ。系統が変わると、使っている機能が変わる恐れがあるため、自動では上げない
    "ffmpeg": {"label": "映像・音声の処理(FFmpeg)", "repo": "BtbN/FFmpeg-Builds", "tag": "latest",
               "asset": r"^ffmpeg-n8\.1-latest-win64-lgpl-shared-8\.1\.zip$", "kind": "zip", "exe": "ffmpeg.exe", "subdir": "bin",
               "need_digest": True},
}


class UpdateError(Exception):
    pass


# ---------------------------------------------------------------- 通信(許可したホストだけ)
class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_url(url: str) -> None:
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or (u.hostname or "").lower() not in ALLOWED_HOSTS:
        raise UpdateError(f"許可していない取得先です: {u.hostname}")


def _open(url: str, timeout: float = 20.0):
    _check_url(url)
    opener = urllib.request.build_opener(_SafeRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    return opener.open(req, timeout=timeout)


def fetch_json(url: str) -> Any:
    with _open(url) as r:
        return json.loads(r.read(5_000_000).decode("utf-8"))


def download(url: str, dest: Path, max_bytes: int = MAX_BYTES, progress: Optional[Callable[[int], None]] = None) -> str:
    """ダウンロードして、SHA-256(16 進)を返す。大きさの上限を超えたら、中止。"""
    h = hashlib.sha256()
    n = 0
    with _open(url, timeout=30) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            n += len(chunk)
            if n > max_bytes:
                raise UpdateError("ファイルが大きすぎます")
            h.update(chunk)
            f.write(chunk)
            if progress:
                progress(n)
    return h.hexdigest()


# ---------------------------------------------------------------- 版
def parse_version(text: str) -> tuple:
    """"v1.21.4" や "2026.11.2" を、比べられる形(数字のタプル)に。"""
    return tuple(int(x) for x in re.findall(r"\d+", text.split()[0] if text.strip() else "")[:4])


def ffmpeg_build_date(version_text: str) -> int:
    """ffmpeg の "-version" の 1 行目から、ビルド日(YYYYMMDD)。無ければ 0。"""
    m = re.search(r"-(\d{8})\b", version_text)
    return int(m.group(1)) if m else 0


class Updater:
    def __init__(self, bundled_dir: Path, selftests: Optional[dict[str, Callable[[Path], None]]] = None,
                 root: Optional[Path] = None) -> None:
        self.bundled = bundled_dir
        self.root = root or (paths.data_dir() / "components")
        self.selftests = selftests or {}
        self._lock = threading.RLock()
        self.running = False
        self.status = ""                    # 画面に出す一言
        self.report: list[dict] = []
        self.manual = False                 # 画面の「今すぐ確認」から始めたか(FFmpeg の最低間隔を無視する)
        self.fetch_json = fetch_json        # 試験で差し替えられる
        self.download = download

    # -- 記録 --
    @property
    def _reg_file(self) -> Path:
        return self.root / "registry.json"

    def registry(self) -> dict:
        try:
            d = json.loads(self._reg_file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, reg: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self._reg_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._reg_file)

    # -- どの版を使うか --
    def active_dir(self, name: str) -> Optional[Path]:
        """更新で入れた版(有効で、壊れていないもの)があれば、そのフォルダ。なければ None(同梱版を使う)。"""
        e = self.registry().get(name)
        if not isinstance(e, dict) or e.get("bad") or not e.get("dir"):
            return None
        d = (self.root / e["dir"]).resolve()
        try:
            d.relative_to(self.root.resolve())
        except ValueError:
            return None
        return d if (d / COMPONENTS[name]["exe"]).exists() else None

    def path_of(self, name: str) -> Path:
        d = self.active_dir(name)
        return (d if d else self.bundled) / COMPONENTS[name]["exe"]

    def mark_bad(self, name: str) -> None:
        """いま使っている更新版が、動かなかったとき。以後は使わない(前の版か、同梱版に戻る)。"""
        with self._lock:
            reg = self.registry()
            e = reg.get(name)
            if isinstance(e, dict) and e.get("dir"):
                e["bad"] = True
                prev = e.get("previous")
                if prev and (self.root / prev / COMPONENTS[name]["exe"]).exists():
                    reg[name] = {"version": e.get("previous_version", ""), "dir": prev, "digest": "", "installed_at": time.time()}
                self._save(reg)
                log.warning("部品 %s の更新版を、使わないようにしました", name)

    def current_version_text(self, name: str) -> str:
        exe = self.path_of(name)
        flag = "-version" if name == "ffmpeg" else "--version"
        try:
            r = subprocess.run([str(exe), flag], capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW)
            out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
            return out.splitlines()[0] if out else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def versions(self) -> list[dict]:
        out = []
        for name, c in COMPONENTS.items():
            d = self.active_dir(name)
            out.append({"name": name, "label": c["label"], "version": self.current_version_text(name),
                        "source": "updated" if d else "bundled"})
        return out

    # -- 最新版の確認 --
    def latest(self, name: str) -> dict:
        c = COMPONENTS[name]
        base = f"https://api.github.com/repos/{c['repo']}/releases/"
        rel = self.fetch_json(base + (f"tags/{c['tag']}" if c["tag"] else "latest"))
        pat = re.compile(c["asset"])
        for a in rel.get("assets", []):
            if pat.match(a.get("name", "")):
                digest = a.get("digest") or ""
                m = re.match(r"sha256:([0-9a-fA-F]{64})$", digest)
                return {"tag": rel.get("tag_name", ""), "url": a["browser_download_url"], "size": int(a.get("size", 0)),
                        "sha256": m.group(1).lower() if m else "", "updated": (a.get("updated_at") or "")[:10].replace("-", ""),
                        "name": a["name"]}
        raise UpdateError("最新版のファイルが見つかりません")

    # FFmpeg のビルドは、ほぼ毎日出る(77MB)。毎日入れ替えるのは無駄なので、自動では、30 日以上新しいときだけ更新する(手動の確認は、1 日でも更新する)
    FFMPEG_MIN_DAYS = 30

    def is_newer(self, name: str, info: dict, current_text: str, manual: bool = False) -> bool:
        if name == "ffmpeg":
            have = ffmpeg_build_date(current_text)
            new = int(info["updated"] or 0)
            if not have or not new:
                return False
            if manual:
                return new > have
            import datetime
            try:
                days = (datetime.datetime.strptime(str(new), "%Y%m%d") - datetime.datetime.strptime(str(have), "%Y%m%d")).days
            except ValueError:
                return False
            return days >= self.FFMPEG_MIN_DAYS
        cur, new = parse_version(current_text.replace("cloudflared version", "").strip()), parse_version(info["tag"])
        if not cur or not new:
            return False
        if name == "mediamtx" and new[0] != cur[0]:
            return False                    # 大きな版(1.x → 2.x)は、設定の形が変わるので、自動では上げない
        return new > cur

    # -- 更新 --
    def update_one(self, name: str, force: bool = False) -> dict:
        c = COMPONENTS[name]
        res = {"name": name, "label": c["label"], "status": "", "error": ""}
        cur = self.current_version_text(name)
        res["current"] = cur
        info = self.latest(name)
        res["latest"] = info["tag"] or info["updated"]
        if not force and not self.is_newer(name, info, cur, manual=self.manual):
            res["status"] = "最新です"
            return res
        if c["need_digest"] and not info["sha256"]:
            raise UpdateError("配布元が、照合用の値(SHA-256)を示していないため、更新しません")
        self.root.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=f".dl-{name}-", dir=self.root))
        try:
            fname = work / info["name"]
            got = self.download(info["url"], fname)
            if info["sha256"] and got != info["sha256"]:
                raise UpdateError("ダウンロードした内容が、配布元の値と一致しません。更新を中止しました")
            stage = work / "stage"
            stage.mkdir()
            if c["kind"] == "zip":
                self._extract(fname, stage, c)
            else:
                shutil.copy2(fname, stage / c["exe"])
            exe = stage / c["exe"]
            if not exe.exists():
                raise UpdateError("展開した中に、実行ファイルがありません")
            if c.get("signer"):
                self._verify_signature(exe, c["signer"])
            self._selftest(name, stage)
            ver = (info["tag"] if info["tag"] not in ("", "latest") else info["updated"]).lstrip("v")
            rel_dir = f"{name}/{ver}-{got[:8]}"
            final = self.root / rel_dir
            with self._lock:
                final.parent.mkdir(parents=True, exist_ok=True)
                if final.exists():
                    shutil.rmtree(final, ignore_errors=True)
                os.replace(stage, final)
                reg = self.registry()
                old = reg.get(name) if isinstance(reg.get(name), dict) else None
                entry = {"version": ver, "dir": rel_dir, "digest": got, "installed_at": time.time()}
                if old and old.get("dir") and not old.get("bad"):
                    entry["previous"], entry["previous_version"] = old["dir"], old.get("version", "")
                reg[name] = entry
                self._save(reg)
                self._prune(name, keep={rel_dir, entry.get("previous", "")})
            res["status"] = f"{ver} に更新しました(次の配信から使います)"
            log.info("部品 %s を %s に更新しました", name, ver)
            return res
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _prune(self, name: str, keep: set[str]) -> None:
        base = self.root / name
        if not base.exists():
            return
        for d in base.iterdir():
            if d.is_dir() and f"{name}/{d.name}" not in keep:
                shutil.rmtree(d, ignore_errors=True)

    @staticmethod
    def _extract(zip_path: Path, dest: Path, c: dict) -> None:
        """zip を展開する。フォルダの外へ書き出す名前(zip slip)・シンボリックリンク・サイズ超過を拒否。"""
        sub = c.get("subdir", "")
        max_total = 800 * 1024 * 1024
        max_files = 500
        dest_res = dest.resolve()
        with zipfile.ZipFile(zip_path) as z:
            infos = [zi for zi in z.infolist() if not zi.filename.endswith("/")]
            if not infos:
                raise UpdateError("空の zip ファイルです")
            if sub:
                top = infos[0].filename.split("/")[0]
                prefix = f"{top}/{sub}/"
                infos = [zi for zi in infos if zi.filename.startswith(prefix)]
            else:
                prefix = ""
            if len(infos) > max_files:
                raise UpdateError("zip 内のファイル数が上限を超えています")
            total = 0
            for zi in infos:
                if (zi.external_attr >> 16) & 0o170000 == 0o120000:
                    raise UpdateError("不正な zip です(シンボリックリンク)")
                n = zi.filename
                rel = n[len(prefix):] if prefix else n
                target = (dest / rel).resolve()
                try:
                    target.relative_to(dest_res)
                except ValueError:
                    raise UpdateError("不正な zip です(展開先の外に書き出す名前)") from None
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(zi) as src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_total:
                            raise UpdateError("zip の展開サイズが上限を超えています")
                        out.write(chunk)

    @staticmethod
    def _verify_signature(exe: Path, signer: str) -> None:
        ps_exe = str(Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
        # -Command の後ろの引数は $args に入らない(命令の文字列に連結される)ので、パスは環境変数で渡す
        ps = ("$s = Get-AuthenticodeSignature -LiteralPath $env:VRC_SIG_PATH; "
              "if ($s.Status -eq 'Valid' -and $s.SignerCertificate) { "
              "$s.SignerCertificate.GetNameInfo([System.Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false) } "
              "else { 'INVALID:' + $s.Status }")
        try:
            r = subprocess.run([ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                               timeout=60, creationflags=CREATE_NO_WINDOW,
                               env={**os.environ, "VRC_SIG_PATH": str(Path(exe).resolve())})
        except (OSError, subprocess.SubprocessError) as e:
            raise UpdateError(f"署名を確認できません: {e}") from e
        out = r.stdout.decode("utf-8", "replace").strip()
        if out.startswith("INVALID") or out != signer:          # L2: 証明書の名前(CN)の完全一致(部分一致では、似た名前を通してしまう)
            raise UpdateError(f"署名が、{signer} のものではありません({out[:60]})。更新を中止しました")

    def _selftest(self, name: str, stage: Path) -> None:
        exe = stage / COMPONENTS[name]["exe"]
        flag = "-version" if name == "ffmpeg" else "--version"
        try:
            r = subprocess.run([str(exe), flag], capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            raise UpdateError(f"新しい版を起動できません: {e}") from e
        if r.returncode != 0 and name != "mediamtx":
            raise UpdateError("新しい版が、正しく動きません(自己テスト)")
        fn = self.selftests.get(name)
        if fn:
            fn(stage)

    # -- まとめて --
    def check_and_update(self, force: bool = False, manual: bool = False) -> list[dict]:
        """すべての部品を、確認して、必要なら更新する(重い。別のスレッドで呼ぶ)。1 つの失敗は、ほかに影響しない。"""
        with self._lock:
            if self.running:
                return self.report
            self.running = True
        self.manual = manual
        report: list[dict] = []
        self.status = "最新版を確認しています…"
        try:
            for name in COMPONENTS:
                try:
                    report.append(self.update_one(name))
                except (UpdateError, urllib.error.URLError, OSError, ValueError, zipfile.BadZipFile) as e:
                    log.warning("部品 %s の更新を確認できませんでした: %s", name, e)
                    report.append({"name": name, "label": COMPONENTS[name]["label"], "status": "", "error": str(e)[:160]})
            reg = self.registry()
            reg["last_check"] = time.time()
            self._save(reg)
            updated = [r for r in report if "更新しました" in r.get("status", "")]
            errs = [r for r in report if r.get("error")]
            self.status = ("更新しました: " + "、".join(r["label"] for r in updated) + "(次の配信から使います)") if updated else \
                          ("確認できませんでした(インターネット接続を確認してください)" if len(errs) == len(report) else "すべて最新です")
            self.report = report
            return report
        finally:
            self.running = False

    def due(self) -> bool:
        last = self.registry().get("last_check", 0)
        return time.time() - float(last or 0) > CHECK_INTERVAL

    def check_in_background(self, force: bool = False, delay: float = 0.0, manual: bool = False) -> None:
        def run() -> None:
            if delay:
                time.sleep(delay)
            try:
                self.check_and_update(force, manual)
            except Exception:  # noqa: BLE001 (更新の失敗で、アプリを止めない)
                log.exception("部品の更新の確認に失敗")
                self.running = False
        threading.Thread(target=run, daemon=True).start()
