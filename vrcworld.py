"""VRChat のワールド移動の検知。

VRChat は、遊んでいる間、ログ(output_log_*.txt)に書き続ける。ワールドに入るたびに、
    [Behaviour] Entering Room: <ワールド名>
の行が出る(この PC の実ログで確認した形)。この行が増えたら、ワールドが変わったとみなす。
ワールドが変わると、プレイヤーに貼ったリンクを、貼り直す必要が出ることがあるため、知らせる。

読むだけ(ログには、書かない)。ワールドの名前は、読み取らない・覚えない・記録しない(「入った」という事実と、回数だけ)。
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("vrcscreenshare")

LOG_GLOB = "output_log_*.txt"
ENTERING = re.compile(r"\[Behaviour\]\s+Entering Room:")
MAX_READ = 1 << 20                      # 1 回に読む量(巨大なログで、止まらないように)
DEBOUNCE_SEC = 2.0                      # 続けて出た同じ印は、1 回と数える
MAX_PARTIAL = 1 << 16                   # 改行のない、異常に長い行は、捨てる


def default_dir() -> Path:
    """VRChat のログのフォルダ(%USERPROFILE%\\AppData\\LocalLow\\VRChat\\VRChat)。"""
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(home) / "AppData" / "LocalLow" / "VRChat" / "VRChat"


def newest_log(folder: Path) -> Optional[Path]:
    """いちばん新しい output_log_*.txt(なければ None)。"""
    try:
        best, best_m = None, -1.0
        for p in folder.glob(LOG_GLOB):
            try:
                m = p.stat().st_mtime
            except OSError:
                continue
            if m > best_m:
                best, best_m = p, m
        return best
    except OSError:
        return None


def is_world_line(line: str) -> bool:
    return bool(ENTERING.search(line))


class WorldWatcher:
    """ログの末尾を読み続け、「ワールドに入った」行が増えたら、知らせる。始めた時点までの、過去の行は、数えない。"""

    def __init__(self, on_change: Callable[[], None], folder: Optional[Path] = None, poll: float = 1.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.on_change = on_change
        self.folder = Path(folder) if folder is not None else default_dir()
        self.poll = poll
        self.clock = clock
        self.count = 0                        # 始めてから、ワールドに入った回数
        self.found = False                    # ログのファイルが見つかったか
        self._path: Optional[Path] = None
        self._pos = 0
        self._buf = b""
        self._last = -1e9
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._primed = False
        self._known: set = set()               # 始めた時点で、すでにあったログ(あとから、また、一番新しいものとして現れても、過去のものとして扱う)

    # -- 外から --
    def start(self) -> None:
        self._prime()
        self._thread = threading.Thread(target=self._run, daemon=True, name="vrc-world")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # -- 内部 --
    def _prime(self) -> None:
        """いまあるログは、末尾から読み始める(過去のワールド移動は、数えない)。"""
        p = newest_log(self.folder)
        self._path, self._buf = p, b""
        try:
            self._known = set(self.folder.glob(LOG_GLOB))
        except OSError:
            self._known = set()
        try:
            self._pos = p.stat().st_size if p else 0
        except OSError:
            self._pos = -1                                  # 大きさがわからない: 次に読めたときの、末尾から(過去のものを、数えない)
        self.found = p is not None
        self._primed = True

    def _run(self) -> None:
        while not self._stop.wait(self.poll):
            try:
                self.poll_once()
            except Exception:  # noqa: BLE001  (読めなくても、配信は止めない)
                log.exception("VRChat のログの読み取りで例外")

    def poll_once(self) -> int:
        """1 回分、読む。見つけた「ワールドに入った」行の数(デバウンス前)を返す。"""
        if not self._primed:
            self._prime()
            return 0
        newest = newest_log(self.folder)
        self.found = newest is not None
        if newest is None:
            return 0                                        # 一時的に、見えないだけかもしれない: 読み位置は、そのまま残す
        try:
            size = newest.stat().st_size
        except OSError:
            return 0
        if self._path is None or newest != self._path:
            fresh = newest not in self._known              # 始めたあとに、できたログ = VRChat を起動し直した: 最初から読む(最初のワールドも、数える)
            self._known.add(newest)
            self._path, self._pos, self._buf = newest, (0 if fresh else size), b""
        if self._pos < 0:
            self._pos = size
            return 0
        if size < self._pos:                                # 切り詰められた・作り直された
            self._pos, self._buf = 0, b""
        if size == self._pos:
            return 0
        found = 0
        try:
            with open(newest, "rb") as f:
                f.seek(self._pos)
                data = f.read(min(MAX_READ, size - self._pos))
        except OSError:
            return 0
        self._pos += len(data)
        data = self._buf + data
        lines = data.split(b"\n")
        self._buf = lines.pop()                            # 最後の、改行のない部分は、次に回す(書きかけ)
        if len(self._buf) > MAX_PARTIAL:
            self._buf = b""
        for raw in lines:
            if b"Entering Room" not in raw:                # 速い除外(ほとんどの行は、ここで終わる)
                continue
            try:
                text = raw.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                continue
            if is_world_line(text):
                found += 1
                now = self.clock()
                if now - self._last >= DEBOUNCE_SEC:
                    self._last = now
                    self.count += 1
                    try:
                        self.on_change()
                    except Exception:  # noqa: BLE001
                        log.exception("ワールド移動の通知で例外")
        return found
