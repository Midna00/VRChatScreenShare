"""隠れたブラウザも描き続ける設定(browserpolicy.py)を、仮のレジストリで確かめる。本物のレジストリには、触れない。"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import browserpolicy as bp  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402
import paths  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

CHROME, EDGE, BRAVE = bp.BROWSERS["chrome.exe"], bp.BROWSERS["msedge.exe"], bp.BROWSERS["brave.exe"]
SID = "S-1-5-21-111-222-333-1001"
ROOTKEY = f"HKU\\{SID}\\"


class FakeReg:
    """今のユーザーの鍵(HKCU)の代わり。{小文字のパス: {値の名前: (データ, 種類)}}。reg.exe の add / delete を、まねる。"""

    def __init__(self, keys: dict, writes: bool = True):
        self.keys = {k.lower(): dict(v) for k, v in keys.items()}
        self.names = {k.lower(): k for k in keys}
        self.calls: list = []
        self.writes = writes                          # False: 動いたが、何も書けなかった(失敗)

    def read(self, path: str):
        p = path.lower()
        if p not in self.keys:
            return None
        kids = sorted({self.names[k][len(path) + 1:].split("\\")[0] for k in self.keys if k.startswith(p + "\\")})
        return dict(self.keys[p]), kids

    def put(self, key: str, name: str, data, typ=bp.REG_DWORD):
        self._ensure(key)
        self.keys[key.lower()][name] = (data, typ)

    def _ensure(self, path: str):
        parts = path.split("\\")
        for i in range(1, len(parts) + 1):
            sub = "\\".join(parts[:i])
            if sub.lower() not in self.keys:
                self.keys[sub.lower()], self.names[sub.lower()] = {}, sub

    def elevate(self, cmds) -> str:
        self.calls.append(cmds)
        for c in cmds:
            assert c[0] in ("add", "delete") and c[1].startswith(ROOTKEY + "Software\\Policies\\") and c[-1] == "/f", c
            if not self.writes:
                continue
            key = c[1][len(ROOTKEY):]
            if c[0] == "add":
                self.put(key, c[3], int(c[7]))
            elif "/v" in c:
                self.keys.get(key.lower(), {}).pop(c[3], None)
            else:
                for k in [k for k in self.keys if k == key.lower() or k.startswith(key.lower() + "\\")]:
                    del self.keys[k]
        return "ok"

    def snapshot(self):
        return {k: dict(v) for k, v in self.keys.items()}


def clean_machine(**kw) -> FakeReg:
    return FakeReg({"Software": {}, "Software\\Policies": {}, "Software\\Policies\\Microsoft": {},
                    "Software\\Policies\\Microsoft\\Windows": {"x": (1, bp.REG_DWORD)}}, **kw)


class BrowserPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "browser_policy.json"

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, reg: FakeReg, elevate=None, sid=SID) -> bp.BrowserPolicy:
        return bp.BrowserPolicy(self.file, elevate or reg.elevate, reg.read, lambda: sid)

    @staticmethod
    def value(reg, key):
        cur = reg.read(key)
        return None if cur is None else cur[0].get(bp.VALUE, (None,))[0]

    def test_writes_only_the_captured_browser_and_restores_exactly(self):
        reg = clean_machine()
        before = reg.snapshot()
        pol = self.make(reg)
        self.assertEqual(pol.ensure("chrome.exe"), "applied")
        self.assertEqual(len(reg.calls), 1, "Windows の確認は、1 回だけ")
        self.assertEqual(self.value(reg, CHROME), 0)
        self.assertIsNone(reg.read(EDGE), "使っていないブラウザには、書かない")
        self.assertIsNone(reg.read(BRAVE))
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["sid"], SID)
        self.assertEqual(pol.ensure("CHROME.EXE"), "already")
        self.assertEqual(pol.ensure("vrchat.exe"), "skip")
        self.assertEqual(len(reg.calls), 1)
        self.assertTrue(pol.restore())
        self.assertEqual(reg.snapshot(), before, "作った鍵(Google)も消え、元のとおり")
        self.assertFalse(self.file.exists())

    def test_two_browsers_are_restored_in_one_prompt(self):
        reg = clean_machine()
        pol = self.make(reg)
        self.assertEqual(pol.ensure("chrome.exe"), "applied")
        self.assertEqual(pol.ensure("msedge.exe"), "applied")
        self.assertEqual(len(reg.calls), 2)
        self.assertTrue(pol.restore())
        self.assertEqual(len(reg.calls), 3, "戻すのは、まとめて 1 回")
        self.assertIsNone(reg.read(EDGE))
        self.assertIsNotNone(reg.read("Software\\Policies\\Microsoft"), "もとからあった親の鍵は、残す")

    def test_keeps_the_users_own_policies(self):
        reg = clean_machine()
        reg.put(CHROME, bp.VALUE, 1)
        reg.put(CHROME, "HomepageLocation", "https://example.com", 1)
        reg.put(EDGE, bp.VALUE, 0)
        pol = self.make(reg)
        self.assertEqual(pol.ensure("msedge.exe"), "already", "もともと 0 なら、確認を出さない")
        self.assertEqual(reg.calls, [])
        self.assertEqual(pol.ensure("chrome.exe"), "applied")
        self.assertTrue(pol.restore())
        self.assertEqual(self.value(reg, CHROME), 1, "もとの値に戻す")
        self.assertIn("HomepageLocation", reg.read(CHROME)[0], "ほかの設定は、そのまま")
        self.assertEqual(self.value(reg, EDGE), 0)

    def test_an_unknown_kind_of_value_is_left_alone(self):
        reg = clean_machine()
        reg.put(CHROME, bp.VALUE, "1", 1)                 # 文字列(REG_SZ)
        self.assertEqual(self.make(reg).ensure("chrome.exe"), "already")
        self.assertEqual(reg.calls, [])

    def test_a_declined_prompt_changes_nothing_and_is_asked_again_next_stream(self):
        reg = clean_machine()
        before = reg.snapshot()
        asked = []
        pol = self.make(reg, elevate=lambda cmds: asked.append(cmds) or "declined")
        self.assertEqual(pol.ensure("chrome.exe"), "declined")
        self.assertEqual(pol.ensure("chrome.exe"), "declined")
        self.assertEqual(len(asked), 1, "断られたら、もう聞かない")
        self.assertEqual(reg.snapshot(), before)
        self.assertFalse(self.file.exists())
        self.assertTrue(pol.restore(), "戻すものがなければ、確認を出さない")
        pol.declined = False                              # 次の配信
        self.assertEqual(pol.ensure("chrome.exe"), "declined")
        self.assertEqual(len(asked), 2)

    def test_a_failure_is_not_reported_as_declined(self):
        reg = clean_machine(writes=False)
        pol = self.make(reg)
        self.assertEqual(pol.ensure("chrome.exe"), "failed")
        self.assertFalse(pol.declined)
        self.assertFalse(self.file.exists())
        self.assertEqual(self.make(clean_machine(), elevate=lambda c: "error").ensure("chrome.exe"), "failed")

    def test_no_sid_means_no_prompt(self):
        reg = clean_machine()
        for sid in ("", "S-1-5-18", "S-1-5-21-1-2-3-4 & calc"):
            self.assertEqual(self.make(reg, sid=sid).ensure("chrome.exe"), "failed", sid)
        self.assertEqual(reg.calls, [])
        self.assertFalse(self.file.exists())

    def test_after_a_crash_the_original_state_is_kept_and_restored_later(self):
        reg = clean_machine()
        reg.put(CHROME, bp.VALUE, 1)
        self.assertEqual(self.make(reg).ensure("chrome.exe"), "applied")     # ここで落ちた(戻していない)
        again = self.make(reg)
        self.assertEqual(again.ensure("chrome.exe"), "already", "前の起動で入れたまま: 控えを書き換えない")
        self.assertTrue(again.restore())
        self.assertEqual(self.value(reg, CHROME), 1)

    def test_closing_while_the_prompt_is_open_keeps_the_record(self):
        """レビュー 1: 確認の答えを待っている間に閉じても、控えを消さない(あとで「はい」を押すと、設定が残るため)。"""
        reg = clean_machine()
        before = reg.snapshot()
        gate, out = threading.Event(), []
        pol = self.make(reg, elevate=lambda cmds: (gate.wait(5), reg.elevate(cmds))[1])
        t = threading.Thread(target=lambda: out.append(pol.ensure("chrome.exe")))
        t.start()
        for _ in range(100):
            if pol._busy:
                break
            time.sleep(0.01)
        self.assertFalse(pol.restore(), "答えを待っている間は、戻さない")
        self.assertTrue(self.file.exists(), "控えを残す")
        gate.set()
        t.join(5)
        self.assertEqual(out, ["applied"])
        self.assertTrue(self.make(reg).restore(), "次に閉じるときに戻せる")
        self.assertEqual(reg.snapshot(), before)

    def test_a_declined_restore_is_retried_next_time(self):
        reg = clean_machine()
        self.make(reg).ensure("chrome.exe")
        self.assertFalse(self.make(reg, elevate=lambda cmds: "declined").restore())
        self.assertTrue(self.file.exists(), "戻せなかったら、控えを残す")
        self.assertTrue(self.make(reg).restore())
        self.assertIsNone(self.value(reg, CHROME))

    def test_a_broken_record_does_not_crash_and_leans_to_the_safe_side(self):
        """レビュー 8: 壊れた控えでも、例外にしない。わからない値は「値を消す・鍵は残す」。"""
        reg = clean_machine()
        reg.put(CHROME, bp.VALUE, 0)
        reg.put(CHROME, "HomepageLocation", "x", 1)
        self.file.write_text(json.dumps({"sid": SID, "keys": {CHROME: {"existed": "?", "parent_existed": None, "prev": "abc"},
                                                              "Software\\Evil": {"prev": 1}}}), encoding="utf-8")
        self.assertTrue(self.make(reg).restore())
        self.assertIsNone(self.value(reg, CHROME), "値は消す")
        self.assertIn("HomepageLocation", reg.read(CHROME)[0], "鍵は残す")
        for broken in ("{", "[]", json.dumps({"sid": "x", "keys": {}}), json.dumps({"sid": SID, "keys": []}),
                       json.dumps({"sid": SID, "keys": {CHROME: {"prev": True}}})):
            self.file.write_text(broken, encoding="utf-8")
            self.make(reg).restore()                      # 例外にならない
        self.assertEqual(bp.clean_backup({"sid": SID, "keys": {CHROME: {"prev": 2 ** 40}}})["keys"][CHROME]["prev"], None)

    def test_a_record_for_another_user_is_ignored(self):
        """2 回目のレビュー: 控えの SID が書き換えられていても、ほかのユーザーの設定に触らない。"""
        reg = clean_machine()
        reg.put(CHROME, bp.VALUE, 0)
        self.file.write_text(json.dumps({"sid": "S-1-5-21-9-9-9-500", "keys": {CHROME: {"existed": False, "parent_existed": False,
                                                                                       "prev": None}}}), encoding="utf-8")
        self.assertTrue(self.make(reg).restore())
        self.assertEqual(reg.calls, [], "確認を出さない")
        self.assertEqual(self.value(reg, CHROME), 0)
        pol = self.make(reg)
        self.assertEqual(pol.ensure("chrome.exe"), "already")
        reg2 = clean_machine()
        pol2 = self.make(reg2)
        self.file.write_text(json.dumps({"sid": "S-1-5-21-9-9-9-500", "keys": {}}), encoding="utf-8")
        self.assertEqual(pol2.ensure("chrome.exe"), "applied")
        self.assertTrue(all(c[1].startswith(ROOTKEY) for cmds in reg2.calls for c in cmds), "書くのは、今のユーザーの分だけ")

    def test_tidy_removes_a_record_that_was_restored_after_closing(self):
        reg = clean_machine()
        pol = self.make(reg)
        pol.ensure("chrome.exe")
        bp.BrowserPolicy(self.file, reg.elevate, reg.read, lambda: SID).tidy()
        self.assertTrue(self.file.exists(), "まだ入っているなら、残す")
        reg.elevate([["delete", ROOTKEY + CHROME, "/v", bp.VALUE, "/f"]])   # 閉じたあとで、確認に答えて戻った
        calls = len(reg.calls)
        self.make(reg).tidy()
        self.assertFalse(self.file.exists())
        self.assertEqual(len(reg.calls), calls, "片付けでは、確認を出さない")

    def test_the_elevated_command_uses_system32_tools_and_fixed_text_only(self):
        _b, cmds = bp.plan_apply([CHROME, EDGE], clean_machine().read, f"HKU\\{SID}")
        exe, params = bp.command_line(cmds, Path(r"C:\Windows\System32"))
        self.assertEqual(exe, r"C:\Windows\System32\cmd.exe")
        self.assertTrue(params.startswith('/d /s /c "') and params.endswith('"'))
        self.assertEqual(params.count(r"C:\Windows\System32\reg.exe add "), 2)
        self.assertIn(rf"HKU\{SID}\Software\Policies\Google\Chrome /v WindowOcclusionEnabled /t REG_DWORD /d 0 /f /reg:64", params)
        self.assertTrue(params.endswith(r'C:\Windows\System32\gpupdate.exe /target:computer /force /wait:0"'),
                        "書いたあと、ブラウザに読み直させる(待たない)")
        self.assertNotRegex(params[len('/d /s /c "'):-1].replace(" & ", " "), r"[&|<>^%\"]", "つなぎ以外に、cmd の記号を含まない")

    def test_system32_comes_from_windows_not_the_environment(self):
        with mock.patch.dict("os.environ", {"SystemRoot": r"C:\Evil"}):
            self.assertTrue((paths.system32() / "cmd.exe").is_file())
            self.assertNotIn("evil", str(paths.system32()).lower())


class StreamerHookTests(unittest.TestCase):
    def test_setting_is_on_by_default_and_can_be_turned_off(self):
        self.assertTrue(engine.Settings().browser_keep_drawing)
        self.assertFalse(engine.Settings.from_dict({"browser_keep_drawing": False}).browser_keep_drawing)

    def _streamer(self, on=True, declined=False):
        s = engine.Streamer.__new__(engine.Streamer)
        s.settings = engine.Settings(browser_keep_drawing=on)
        s._settings_lock = threading.Lock()
        s._browser_policy = mock.Mock(declined=declined)
        s._policy_seen = set()
        s.warnings = {}
        return s

    def _ticks(self, s, wc, exes):
        started = []
        with mock.patch.object(engine.threading, "Thread", lambda target, args, daemon: mock.Mock(start=lambda: started.append(args))), \
                mock.patch.object(engine, "window_process", side_effect=lambda h: (1, exes.get(h, ""))):
            s._browser_policy_tick(wc)
            s._browser_policy_tick(wc)
        return started

    def test_only_browser_windows_trigger_it_once_per_window(self):
        for exe, want in (("chrome.exe", 1), ("msedge.exe", 1), ("brave.exe", 1), ("vrchat.exe", 0), ("firefox.exe", 0)):
            got = self._ticks(self._streamer(), mock.Mock(hwnd=100, monitor=-1, pip_hwnd=0), {100: exe})
            self.assertEqual(len(got), want, exe)
        got = self._ticks(self._streamer(), mock.Mock(hwnd=100, monitor=-1, pip_hwnd=200), {100: "vrchat.exe", 200: "chrome.exe"})
        self.assertEqual(got, [("chrome.exe",)], "重ねている窓のブラウザにも、入れる")
        got = self._ticks(self._streamer(), mock.Mock(hwnd=100, monitor=0, pip_hwnd=0), {100: "chrome.exe"})
        self.assertEqual(got, [], "画面(ディスプレイ)を映すときは、書かない")
        self.assertEqual(self._ticks(self._streamer(on=False), mock.Mock(hwnd=100, monitor=-1, pip_hwnd=0), {100: "chrome.exe"}), [])
        self.assertEqual(self._ticks(self._streamer(declined=True), mock.Mock(hwnd=100, monitor=-1, pip_hwnd=0), {100: "chrome.exe"}), [])

    def test_an_unknown_program_is_looked_up_again(self):
        s = self._streamer()
        wc = mock.Mock(hwnd=100, monitor=-1, pip_hwnd=0)
        self.assertEqual(self._ticks(s, wc, {}), [])
        self.assertEqual(self._ticks(s, wc, {100: "chrome.exe"}), [("chrome.exe",)])

    def test_the_messages_follow_the_result(self):
        for result, want in (("applied", None), ("already", None), ("declined", "次の配信"), ("failed", "入れられませんでした"),
                             ("busy", "タスクバー")):
            s = self._streamer()
            s._browser_policy.ensure.return_value = result
            s._log = lambda m: None
            s._apply_browser_policy("chrome.exe")
            got = s.warnings.get("browser")
            if want is None:
                self.assertIsNone(got, result)
            else:
                self.assertIn(want, got, result)

    def test_it_can_be_turned_on_and_off_while_streaming(self):
        s = self._streamer()
        s._policy_seen = {100}
        s.warnings["browser"] = "x"
        ok, _ = s.set_browser_keep_drawing(False)
        self.assertTrue(ok)
        self.assertFalse(s.settings.browser_keep_drawing)
        self.assertNotIn("browser", s.warnings)
        s.set_browser_keep_drawing(True)
        self.assertTrue(s.settings.browser_keep_drawing)
        self.assertEqual(s._policy_seen, set(), "いま映しているブラウザにも、すぐ入れる")

    def test_a_new_stream_asks_again(self):
        src = (ROOT / "engine.py").read_text(encoding="utf-8")
        start = src[src.index("    def start(self, settings: Settings) -> None:"):]
        self.assertIn("self._browser_policy.declined = False", start[:3000])


class ShutdownTests(unittest.TestCase):
    def test_closing_waits_only_so_long_for_the_prompt(self):
        gate = threading.Event()
        st = mock.Mock(restore_browser_policy=lambda: gate.wait(5))
        t0 = time.monotonic()
        main.restore_browser_policy(st, wait=0.2)
        self.assertLess(time.monotonic() - t0, 2.0, "答えを待ちきれなくても、終わる")
        gate.set()

    def test_closing_order_and_update(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        tail = src[src.index('log.info("終了処理")'):]
        self.assertLess(tail.index("app.stop()"), tail.index("restore_browser_policy(streamer)"), "画面の窓口を閉じてから、確認を待つ")
        self.assertLess(tail.index("remove_instance()"), tail.index("restore_browser_policy(streamer)"))
        self.assertIn("if not app.updating:", tail, "更新のときは、確認を待たない(更新が失敗するため)")
        self.assertIn("streamer.tidy_browser_policy()", src)


class RouteTests(ServerTestBase):
    def test_update_quit_skips_the_prompt(self):
        self.assertFalse(self.app.updating)
        self.app._quit_for_update()
        self.assertTrue(self.app.updating)
        self.assertTrue(self.quit_called.is_set())

    def test_browser_draw_validates_and_saves(self):
        calls = []
        self.streamer.set_browser_keep_drawing = lambda v: (calls.append(v), (True, "しました"))[1]
        st, obj, _r, _h = self.req("POST", "/api/browser-draw", {"on": False})
        self.assertEqual((st, obj["ok"]), (200, True))
        self.assertFalse(self.app.settings.browser_keep_drawing)
        self.assertEqual(calls, [False])
        for bad in ({}, {"on": "yes"}, {"on": 1}, {"on": None}):
            st, obj, _r, _h = self.req("POST", "/api/browser-draw", bad)
            self.assertEqual(st, 400, bad)
        self.assertEqual(calls, [False])


class PageTests(unittest.TestCase):
    def test_the_switch_works_while_streaming(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        i = html.index('id="set-browser-draw"')
        lock = html.index('id="lock-window"')
        self.assertGreater(i, html.index("</fieldset>", lock), "配信中に止まるページの枠の外に置く")
        self.assertIn("api('/api/browser-draw', { on })", js)
        self.assertIn("settings.browser_keep_drawing !== false", js)


if __name__ == "__main__":
    unittest.main()
