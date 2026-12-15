"""別の ffmpeg(中継)を見守る部品。軽量版リンクなどで使う。

役割: 起動する → しばらく動き続け(任意で、実際に配信が出ていることも確かめ)たら「つながった」 → 切れたら、間を置いて、つなぎ直す。
  - すぐ切れることを繰り返すものは、失敗として数え、待つ時間を延ばし、上限で、あきらめる(配信そのものは、続く)。
  - 長く続いたあとの切れ(本体の配信が、音の切り替えでやり直された等)は、失敗に数えず、すぐにつなぎ直す。
時計・起動・確認は、外から渡す(テストで、時間と子プロセスを、偽物にできる)。
"""
from __future__ import annotations

import time
from typing import Callable, Optional


class Relay:
    def __init__(self, name: str, spawn: Callable[[], object], ready: Optional[Callable[[], bool]] = None,
                 wanted: Callable[[], bool] = lambda: True, ok_sec: float = 6.0, stable_sec: float = 30.0, timeout_sec: float = 45.0,
                 max_fails: int = 5, now: Callable[[], float] = time.time, log: Callable[[str], None] = lambda m: None) -> None:
        self.name = name
        self.spawn = spawn                  # 子プロセス(poll() / kill() をもつ)を返す。起動できなければ OSError
        self.ready = ready                  # 任意: 実際に動いている(配信が出ている)ことの確認
        self.wanted = wanted                # まだ必要か(配信が止まっていないか)
        self.ok_sec, self.stable_sec, self.timeout_sec, self.max_fails = ok_sec, stable_sec, timeout_sec, max_fails
        self.now = now
        self.log = log
        self.state = "off"                  # off / connecting / ok / failed
        self.proc = None
        self.fails = 0
        self.started = 0.0
        self.ok_at = 0.0
        self.retry_at = 0.0

    # -- 操作 --
    def start(self) -> bool:
        """起動する。起動できなかった(OSError)ときは、失敗にして、False。"""
        self._kill(self.proc)                # すでに動いているものがあれば、止める(子プロセスを、孤立させない)
        self.proc = None
        self.state = "connecting"
        self.started = self.now()
        self.ok_at = 0.0
        try:
            p = self.spawn()
        except OSError as e:
            self.log(f"{self.name}: 起動できません({e.__class__.__name__})")
            self.state = "failed"
            self.fails = self.max_fails
            return False
        if not self.wanted():                # 起動している間に、配信が止まった
            self._kill(p)
            self.state = "off"
            return False
        self.proc = p
        return True

    def reset(self) -> None:
        """止める(配信の終了)。"""
        self._kill(self.proc)
        self.proc = None
        self.state = "off"
        self.fails = 0
        self.retry_at = 0.0

    @staticmethod
    def _kill(p) -> None:
        if p is not None and p.poll() is None:
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass

    # -- 見守り(0.7 秒ごと程度に呼ぶ)。戻り値: "ok"(つながった)/ "down"(切れた。つなぎ直す)/ "failed"(あきらめた)/ ""(変化なし) --
    def tick(self, live: bool) -> str:
        t = self.now()
        if self.retry_at:
            if t >= self.retry_at and live:                  # 配信が続いている間だけ、つなぎ直す(止まっている間は、待つ)
                self.retry_at = 0.0
                self.start()
                if self.state == "failed":
                    return "failed"
            return ""
        if self.state == "failed" and self.fails >= self.max_fails:
            return ""
        p = self.proc
        if p is None:
            return ""
        why = ""
        if p.poll() is not None:
            why = "exit"
        elif self.state == "connecting":
            if t - self.started >= self.ok_sec and self._is_ready():
                self.state = "ok"
                self.ok_at = t
                return "ok"
            if t - self.started > self.timeout_sec:
                why = "timeout"
        elif self.state == "ok" and self.fails and t - self.ok_at >= self.stable_sec:
            self.fails = 0
        if not why:
            return ""
        worked = self.state == "ok" and t - self.ok_at >= self.stable_sec
        self.log(f"{self.name}: 止まりました({why})")
        self._kill(p)
        self.proc = None
        if worked:
            self.fails = 0
            delay = 2.0
        else:
            self.fails += 1
            if self.fails >= self.max_fails:
                self.state = "failed"
                return "failed"
            delay = min(3.0 * self.fails, 15.0)
        self.state = "connecting"
        self.retry_at = t + delay
        return "down"

    def _is_ready(self) -> bool:
        if self.ready is None:
            return True
        try:
            return bool(self.ready())
        except Exception:  # noqa: BLE001
            return False
