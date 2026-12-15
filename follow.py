"""ウィンドウの自動追従。配信しているウィンドウが、閉じて開き直された・別のウィンドウに切り替わった、ときに、自動で見つけて、配信を続ける。

League of Legends のように、「クライアント(ロビー)」と「ゲーム」が、別のプロセス・別のウィンドウに分かれているゲームのために、
「追いかけるウィンドウ」を、優先順位つきの一覧(ルール)にする。上のルールほど、優先。
  例: 1. League of Legends.exe(ゲーム)  2. LeagueClientUx.exe(クライアント)
  → ゲームが始まれば、ゲームに切り替わり、ゲームが終われば、クライアントに戻る。どちらもなければ、待機の画像(または黒)を映す。

この部品は、ウィンドウの一覧(辞書のリスト)だけを見て決める。Windows の呼び出しは、engine.py 側(ほかのプロセスのハンドルは、開かない)。
ウィンドウの辞書: {"hwnd", "title", "exe", "cls", "w", "h"}(exe は小文字)
"""
from __future__ import annotations

import time
import unicodedata
from typing import Callable, Optional

MAX_RULES = 5
BLACKOUT_MAX = 24        # 見せたくないウィンドウの、登録の上限
PIN_GRACE_SEC = 3.0       # 選んだウィンドウが、これだけ見えなくなったら(閉じた・最小化したまま)、固定をやめて、自動の追従に戻る
UP_SEC = 1.2            # より優先のウィンドウが、これだけ続けて見えたら、切り替える(一瞬だけ見えるウィンドウで、行ったり来たりしない)
SWITCH_SEC = 0.5        # いまのウィンドウが消えてから、別のウィンドウに切り替えるまで(作り直しの一瞬を、待つ)
IDLE_SEC = 1.5          # いまのウィンドウが消えてから、待機の画像にするまで

# League of Legends: ゲームが優先、なければクライアント(ロビー)
LOL_RULES = [
    {"exe": "league of legends.exe", "cls": "", "title": "League of Legends (TM) Client", "label": "League of Legends(ゲーム)"},
    {"exe": "leagueclientux.exe", "cls": "", "title": "League of Legends", "label": "League of Legends(クライアント)"},
]


def _clean_text(v, limit: int) -> str:
    if not isinstance(v, str):
        return ""
    v = unicodedata.normalize("NFKC", v)
    v = v.translate({9: " ", 10: " ", 11: " ", 12: " ", 13: " "})
    v = "".join(ch for ch in v if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))
    return " ".join(v.split())[:limit]


def clean_rule(r) -> Optional[dict]:
    """1 つのルールを、安全な形にする。exe・クラス・タイトルのどれも空なら、None(どのウィンドウにも一致してしまうため、使えない)。"""
    if not isinstance(r, dict):
        return None
    exe = _clean_text(r.get("exe"), 64).lower()[:64]       # 小文字にすると、長くなる文字(İ など)がある
    cls = _clean_text(r.get("cls"), 64)
    title = _clean_text(r.get("title"), 120)
    label = _clean_text(r.get("label"), 60)
    if not (exe or cls or title):
        return None
    return {"exe": exe, "cls": cls, "title": title, "label": label or (exe or title or cls)}


def clean_rules(v, limit: int = MAX_RULES) -> list[dict]:
    out: list[dict] = []
    if isinstance(v, list):
        for r in v:
            c = clean_rule(r)
            if c is not None and c not in out and len(out) < limit:
                out.append(c)
    return out


def _fold(v) -> str:
    """比べるための、文字の形(全角・半角、大文字・小文字の違いを、なくす。見えない文字(ゼロ幅・向きの印)を除き、空白は、ひとつに)。
    ルールを保存するときの整え方(_clean_text)と、そろえてある。"""
    if not isinstance(v, str):
        return ""
    v = unicodedata.normalize("NFKC", v)
    v = "".join(ch for ch in v if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or ch in "\t\n\r\x0b\x0c")
    return " ".join(v.split()).casefold()


def matches_loose(rule: dict, win: dict) -> bool:
    """matches と同じ決まり(プログラム・種類は、完全一致。タイトルは、含む)に、全角・半角の違いを、なくして、比べる。
    見せたくないウィンドウの判定用: タイトルが、全角の文字で、出ていても、すり抜けない。"""
    r_exe, r_cls, r_title = _fold(rule.get("exe")), _fold(rule.get("cls")), _fold(rule.get("title"))
    if not (r_exe or r_cls or r_title):
        return False
    if r_exe and _fold(win.get("exe")) != r_exe:
        return False
    if r_cls and _fold(win.get("cls")) != r_cls:
        return False
    if r_title and r_title not in _fold(win.get("title")):
        return False
    return True


def _str(v) -> str:
    return v if isinstance(v, str) else ""


def _num(v) -> int:
    return max(0, v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf") else 0


def matches(rule: dict, win: dict) -> bool:
    """exe は、完全一致(大文字小文字は区別しない)。クラスも同じ。タイトルは、含んでいれば一致(大文字小文字は区別しない)。指定したものは、すべて満たす。"""
    r_exe, r_cls, r_title = _str(rule.get("exe")), _str(rule.get("cls")), _str(rule.get("title"))
    if r_exe and _str(win.get("exe")).casefold() != r_exe.casefold():
        return False
    if r_cls and _str(win.get("cls")).casefold() != r_cls.casefold():
        return False
    if r_title and r_title.casefold() not in _str(win.get("title")).casefold():
        return False
    return bool(r_exe or r_cls or r_title)


def best_for_rule(rule: dict, wins: list[dict], prefer_hwnd: int = 0, prefer_title: str = "") -> Optional[dict]:
    """ルールに一致するウィンドウのうち、いちばん「本物らしい」もの。いま映している・選んだタイトルと同じものを優先し、次に、いちばん大きいもの。"""
    hits = [w for w in wins if matches(rule, w)]
    if not hits:
        return None
    return max(hits, key=lambda w: (w.get("hwnd") == prefer_hwnd, bool(prefer_title) and w.get("title") == prefer_title,
                                    _num(w.get("w")) * _num(w.get("h")), -_num(w.get("hwnd"))))


def rule_rank(rules: list[dict], win: dict) -> Optional[int]:
    for i, r in enumerate(rules):
        if matches(r, win):
            return i
    return None


def auto_rule(win: dict) -> Optional[dict]:
    """ルールが 1 つもないとき、選んだウィンドウから作るルール: 同じプログラム・同じ種類(クラス)のウィンドウ。タイトルは、変わるので、条件にしない(優先だけ)。"""
    return clean_rule({"exe": win.get("exe"), "cls": win.get("cls"), "title": "", "label": win.get("exe") or win.get("title")})


class Follower:
    """いま映しているウィンドウと、切り替えの判断(ヒステリシス)を持つ。update() を、1 秒おきなどに呼ぶ。

    update の戻り値: (動作, ウィンドウ)
      "keep"    いまのまま(ウィンドウの辞書は、最新の情報)
      "switch"  このウィンドウに、切り替える(初めて見つけた・優先のものが現れた・いまのものが消えて別のものがある)
      "idle"    ウィンドウがなくなった(待機の画像にする)
      "wait"    まだ、なにもない(待機のまま)"""

    def __init__(self, rules: list[dict], prefer_title: str = "", now: Callable[[], float] = time.monotonic,
                 up_sec: float = UP_SEC, switch_sec: float = SWITCH_SEC, idle_sec: float = IDLE_SEC) -> None:
        self.rules = rules
        self.prefer_title = prefer_title
        self.now = now
        self.up_sec, self.switch_sec, self.idle_sec = up_sec, switch_sec, idle_sec
        self.current: Optional[dict] = None
        self.pinned: Optional[int] = None               # 配信中に、自分で選んだウィンドウ(hwnd)。閉じるまでは、優先順位より、こちらを映す
        self._pin_id: tuple = ("", "")                  # 選んだウィンドウの、プログラム・種類(同じ hwnd が、別のアプリに使い回されたときに、取り違えないため)
        self._pin_gone: Optional[float] = None
        self._higher_since: Optional[float] = None
        self._gone_since: Optional[float] = None
        self._idle_sent = False

    def _candidates(self, wins: list[dict]) -> list[tuple[int, dict]]:
        cur = (self.current or {}).get("hwnd", 0)
        out = []
        for i, r in enumerate(self.rules):
            w = best_for_rule(r, wins, cur, self.prefer_title)
            if w is not None:
                out.append((i, w))
        return out

    def adopt(self, win: Optional[dict]) -> None:
        """最初に映すウィンドウ(選んだもの)を、教える。"""
        self.current = win
        self.pinned, self._pin_gone = None, None
        self._higher_since = self._gone_since = None
        self._idle_sent = win is None

    def pin(self, win: dict) -> None:
        """配信中に、自分で選んだウィンドウに、固定する(ルールに合わなくてもよい)。閉じたら、自動の追従に戻る。"""
        h = win.get("hwnd")
        self.pinned = h if (isinstance(h, int) and not isinstance(h, bool) and h > 0) else None
        self._pin_id = (_str(win.get("exe")).casefold(), _str(win.get("cls")).casefold())
        self._pin_gone = None
        self.current = win
        self._higher_since = self._gone_since = None
        self._idle_sent = False

    def _same_program(self, w: dict) -> bool:
        """固定したウィンドウと、同じプログラム・同じ種類か(同じ hwnd を、別のアプリが使い始めたときに、取り違えない)。
        プログラム名は、どちらかが空(作りたてで、まだ調べられていない)のときは、種類だけで比べる。"""
        exe, cls = _str(w.get("exe")).casefold(), _str(w.get("cls")).casefold()
        return cls == self._pin_id[1] and (not exe or not self._pin_id[0] or exe == self._pin_id[0])

    def unpin(self) -> None:
        """固定をやめて、自動の追従に戻る(いまのウィンドウが、ルールに合わなければ、合うものに切り替わる)。"""
        self.pinned = None

    def update(self, wins: list[dict]) -> tuple[str, Optional[dict]]:
        t = self.now()
        if self.pinned is not None:
            fresh = next((w for w in wins if w.get("hwnd") == self.pinned and self._same_program(w)), None)
            if fresh is not None:
                if not self._pin_id[0]:
                    self._pin_id = (_str(fresh.get("exe")).casefold(), self._pin_id[1])      # 作りたてのウィンドウは、プログラム名が、まだ分からないことがある: 分かったら、覚える
                prev = (self.current or {}).get("hwnd")
                self.current = fresh
                self._higher_since = self._gone_since = self._pin_gone = None
                return ("keep" if prev == fresh.get("hwnd") else "switch"), fresh
            if self._pin_gone is None or t < self._pin_gone:
                self._pin_gone = t
            if t - self._pin_gone < PIN_GRACE_SEC and self.current is not None:
                return "keep", self.current                # 一瞬見えなくなっただけかもしれない(最小化・作り直し): 少し待つ
            self.pinned, self._pin_gone = None, None       # 閉じた(またはしばらく見えない): 自動の追従に戻る(下の「消えた」の処理へ)
        cands = self._candidates(wins)
        cur = self.current
        if cur is not None:
            fresh = next((w for w in wins if w.get("hwnd") == cur.get("hwnd")), None)
            rank = rule_rank(self.rules, fresh) if fresh is not None else None
            if fresh is not None and rank is not None:
                self._gone_since = None
                self.current = fresh
                higher = next(((i, w) for i, w in cands if i < rank and w.get("hwnd") != fresh.get("hwnd")), None)
                if higher is None:
                    self._higher_since = None
                    return "keep", fresh
                if self._higher_since is None or t < self._higher_since:      # 時計が戻っても、数え直す
                    self._higher_since = t
                    return "keep", fresh
                if t - self._higher_since >= self.up_sec:
                    self.current = higher[1]
                    self._higher_since = None
                    return "switch", higher[1]
                return "keep", fresh
            # いまのウィンドウが、消えた(または、どのルールにも合わなくなった)
            self._higher_since = None
            if self._gone_since is None or t < self._gone_since:
                self._gone_since = t
            gone = t - self._gone_since
            if cands and gone >= self.switch_sec:
                self.current = cands[0][1]
                self._gone_since = None
                return "switch", cands[0][1]
            if not cands and gone >= self.idle_sec:
                self.current = None
                self._gone_since = None
                self._idle_sent = True
                return "idle", None
            return "keep", cur                       # 作り直しの一瞬を、待つ(最後の映像のまま)
        if cands:
            self.current = cands[0][1]
            self._idle_sent = False
            return "switch", cands[0][1]
        return "wait", None
