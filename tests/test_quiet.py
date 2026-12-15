"""「PC では鳴らさない(VRChat の中で聞く)」の約束。本物の音の機器には触れない(proccap を偽物にする)。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import quiet  # noqa: E402

SPK, CHAT, STEAM, HDMI, PICO, OTHER = "{spk}", "{chat}", "{steam}", "{hdmi}", "{pico}", "{other}"


class FakeAudio:
    """proccap.exe の代わり。機器・セッション・出力先・ミュートを覚える。"""

    def __init__(self, vrchat=True, steam=True, hdmi=True):
        self.devices = {SPK: ["スピーカー (Realtek(R) Audio)", True, False],
                        CHAT: ["ヘッドセット (USB)", True, False],
                        PICO: ["スピーカー (Pico Streaming Speaker)", False, False],
                        OTHER: ["スピーカー (USB Audio)", False, False]}
        if steam:
            self.devices[STEAM] = ["スピーカー (Steam Streaming Speakers)", False, False]
        if hdmi:
            self.devices[HDMI] = ["27G1S (NVIDIA High Definition Audio)", False, False]
        self.route = {}                    # pid -> 機器(移したもの)
        self.procs = {101: "Spotify.exe", 102: "Spotify.exe", 200: "Discord.exe"}
        if vrchat:
            self.procs[300] = "VRChat.exe"
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[0] == "--route-state":
            out = [f"D\t{i}\t{n}\t{int(d)}\t{int(m)}" for i, (n, d, m) in self.devices.items()]
            for pid, exe in self.procs.items():
                out.append(f"S\t{self.route.get(pid, SPK)}\t{pid}\t{exe}\t1")
            return 0, "\n".join(out) + "\n"
        if args[0] == "--route":
            for pid in args[2:]:
                assert self.procs[int(pid)] != "VRChat.exe", "VRChat に触れてはいけない"
                if args[1] == "default":
                    self.route.pop(int(pid), None)
                else:
                    self.route[int(pid)] = args[1]
            return 0, "ok\n"
        if args[0] == "--mute":
            self.devices[args[1]][2] = args[2] == "1"
            return 0, "ok\n"
        return 2, ""


class QuietTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "audio_quiet.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_moves_the_app_to_a_silent_device_and_restores(self):
        a = FakeAudio()
        q = quiet.QuietLocal(a, self.file)
        st = q.tick("auto", "spotify.exe")
        self.assertTrue(st["on"])
        self.assertIn("Steam Streaming Speakers", st["device"])           # 仮想の機器を優先
        self.assertEqual(a.route, {101: STEAM, 102: STEAM})
        self.assertTrue(a.devices[STEAM][2])                              # 移した先をミュート
        self.assertFalse(a.devices[SPK][2])                               # ふだんのスピーカーは触らない
        self.assertTrue(self.file.exists())                               # 落ちたときに戻せるよう、記録がある
        q.tick("auto", "spotify.exe")                                     # 2 回目は、何もしない
        self.assertEqual([c for c in a.calls if c[0] == "--route"], [["--route", STEAM, "101", "102"]])
        q.stop()
        self.assertEqual(a.route, {})
        self.assertFalse(a.devices[STEAM][2])
        self.assertFalse(self.file.exists())

    def test_auto_waits_for_vrchat(self):
        a = FakeAudio(vrchat=False)
        st = quiet.QuietLocal(a, self.file).tick("auto", "spotify.exe")
        self.assertFalse(st["on"])
        self.assertIn("VRChat", st["reason"])
        self.assertEqual(a.route, {})
        self.assertTrue(quiet.QuietLocal(a, self.file).tick("always", "spotify.exe")["on"])

    def test_off_and_no_app_capture(self):
        a = FakeAudio()
        q = quiet.QuietLocal(a, self.file)
        q.tick("auto", "spotify.exe")
        st = q.tick("off", "spotify.exe")                                  # 切ったら、すぐ戻す
        self.assertFalse(st["on"])
        self.assertEqual(a.route, {})
        st = q.tick("auto", "")
        self.assertIn("アプリの音", st["reason"])
        self.assertEqual(quiet.QuietLocal(a, self.file).tick("always", "vrchat.exe")["on"], False)   # VRChat 自身は対象にしない

    def test_falls_back_to_hdmi_and_never_picks_headsets_or_unknown(self):
        a = FakeAudio(steam=False)
        st = quiet.QuietLocal(a, self.file).tick("auto", "spotify.exe")
        self.assertIn("NVIDIA", st["device"])
        a2 = FakeAudio(steam=False, hdmi=False)                           # Pico(聞こえる)と、正体のわからない USB は選ばない
        st2 = quiet.QuietLocal(a2, Path(self.tmp.name) / "b.json").tick("auto", "spotify.exe")
        self.assertFalse(st2["on"])
        self.assertIn("出力機器", st2["reason"])
        self.assertEqual(a2.route, {})

    def test_user_choice_and_busy_devices(self):
        a = FakeAudio()
        a.route[200] = STEAM                                               # Discord が Steam の機器で鳴っている
        st = quiet.QuietLocal(a, self.file).tick("auto", "spotify.exe")
        self.assertIn("NVIDIA", st["device"])                              # ほかのアプリが鳴らしている機器は避ける
        a2 = FakeAudio()
        st2 = quiet.QuietLocal(a2, Path(self.tmp.name) / "c.json").tick("auto", "spotify.exe", preferred=OTHER)
        self.assertEqual(a2.route[101], OTHER)                             # 利用者が選んだ機器
        self.assertTrue(st2["on"])
        a3 = FakeAudio()
        st3 = quiet.QuietLocal(a3, Path(self.tmp.name) / "d.json").tick("auto", "spotify.exe", preferred=SPK)
        self.assertFalse(st3["on"])                                        # 既定の機器は選べない

    def test_does_not_unmute_what_the_user_muted(self):
        a = FakeAudio()
        a.devices[STEAM][2] = True
        q = quiet.QuietLocal(a, self.file)
        q.tick("auto", "spotify.exe")
        q.stop()
        self.assertTrue(a.devices[STEAM][2])

    def test_switching_apps_restores_the_previous_one(self):
        a = FakeAudio()
        a.procs[400] = "chrome.exe"
        q = quiet.QuietLocal(a, self.file)
        q.tick("auto", "spotify.exe")
        q.tick("auto", "chrome.exe")
        self.assertEqual(a.route, {400: STEAM})
        q.stop()
        self.assertEqual(a.route, {})

    def test_recovers_after_a_crash(self):
        a = FakeAudio()
        quiet.QuietLocal(a, self.file).tick("auto", "spotify.exe")       # ここで落ちた(stop されない)
        del a.procs[101], a.procs[102]                                     # 次の起動のときは、まだ Spotify がない
        q = quiet.QuietLocal(a, self.file)
        self.assertFalse(q.release())
        self.assertFalse(a.devices[STEAM][2])                              # ミュートは、先に戻す
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["exes"], ["spotify.exe"])
        a.procs[103] = "Spotify.exe"                                       # Spotify が起動した
        a.route = {103: STEAM}                                             # (Windows が覚えている出力先。終わったプロセスの分は消える)
        self.assertTrue(q.release())
        self.assertEqual(a.route, {})
        self.assertFalse(self.file.exists())

    def test_unsupported_windows(self):
        st = quiet.QuietLocal(lambda args: (-1, ""), self.file).tick("always", "spotify.exe")
        self.assertFalse(st["on"])
        self.assertIn("使えません", st["reason"])

    def test_parse_state_ignores_bad_lines(self):
        d, s = quiet.parse_state("D\t{a}\tX\t1\t0\nS\t{a}\tnope\tx.exe\t1\ngarbage\nS\t{a}\t5\tX.EXE\t0\n")
        self.assertEqual(len(d), 1)
        self.assertEqual([(x.pid, x.exe, x.active) for x in s], [(5, "x.exe", False)])


class SettingsTests(unittest.TestCase):
    def test_defaults_and_validation(self):
        self.assertEqual((engine.Settings().quiet_local, engine.Settings().quiet_device), ("auto", ""))
        self.assertEqual(engine.Settings.from_dict({"quiet_local": "evil"}).quiet_local, "auto")
        self.assertEqual(engine.Settings.from_dict({"quiet_device": "x" * 500}).quiet_device, "")


class ServerTests(unittest.TestCase):
    def setUp(self):
        from tests.test_server import ServerTestBase
        self.base = ServerTestBase()
        self.base.setUp()

    def tearDown(self):
        self.base.tearDown()

    def test_quiet_endpoint_while_live(self):
        import server
        self.base.streamer.phase = "live"
        req = self.base.req
        self.assertEqual(req("POST", "/api/quiet", body={"mode": "off"})[0], 200)
        self.assertEqual(self.base.streamer.quiet, ("off", None))
        self.assertEqual(server.load_settings().quiet_local, "off")
        self.assertEqual(req("POST", "/api/quiet", body={"device": "{steam}"})[0], 200)
        self.assertEqual(server.load_settings().quiet_device, "{steam}")
        for bad in ({"mode": "loud"}, {"device": 5}, {"device": "x" * 500}):
            self.assertEqual(req("POST", "/api/quiet", body=bad)[0], 400)
        self.assertEqual(req("POST", "/api/quiet", body={"mode": "off"}, token=False)[0], 403)


if __name__ == "__main__":
    unittest.main()
