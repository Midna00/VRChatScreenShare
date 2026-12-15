"""名前付きの設定セット(profiles.py)の単体テスト + 敵対的テスト。"""
import json
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import profiles  # noqa: E402


class NameTests(unittest.TestCase):
    def test_good_names(self):
        for n, e in (("ゲーム", "ゲーム"), ("  my  set  ", "my set"), ("ＡＢＣ１２３", "ABC123"), ("a" * 24, "a" * 24), ("映画　用", "映画 用")):
            self.assertEqual(profiles.clean_name(n), e)

    def test_hostile_names(self):
        self.assertEqual(profiles.clean_name("a‮b"), "ab")                 # 向きを変える文字(表示を偽装できる)は、取り除く
        self.assertEqual(profiles.clean_name("a​b"), "ab")                 # ゼロ幅
        self.assertEqual(profiles.clean_name("a\x00b\x1bc"), "abc")
        self.assertEqual(profiles.clean_name("a\nb\r\nc"), "a b c")
        for bad in ("", "   ", "​", "\x00", "a" * 25, "x" * 10000, None, 123, ["a"], b"abc"):
            self.assertEqual(profiles.clean_name(bad), "", repr(bad)[:30])

    def test_same_key_for_look_alike_names(self):
        self.assertEqual(profiles.key_of("Game"), profiles.key_of("ＧＡＭＥ"))
        self.assertEqual(profiles.key_of("Game"), profiles.key_of(" game "))
        self.assertNotEqual(profiles.key_of("Game"), profiles.key_of("Game2"))


class ExtractTests(unittest.TestCase):
    def test_extract_excludes_window_and_stale_fields(self):
        s = engine.Settings(source="window", window_hwnd=12345, window_title="秘密のウィンドウ", topaz_key="k1", topaz=True, auto_update=False)
        d = profiles.extract(s)
        self.assertNotIn("window_hwnd", d)
        self.assertNotIn("window_title", d)
        self.assertNotIn("auto_update", d)
        self.assertNotIn("source", d)                                            # ウィンドウ配信は、保存しない
        self.assertEqual(d["topaz_key"], "k1")
        self.assertTrue(d["topaz"])
        self.assertEqual(profiles.extract(engine.Settings(source="music"))["source"], "music")
        self.assertNotIn("source", profiles.extract(engine.Settings(source="test")))

    def test_every_saved_field_exists_in_settings(self):
        names = set(asdict(engine.Settings()))
        for f in profiles.FIELDS:
            self.assertIn(f, names)

    def test_summary(self):
        self.assertIn("高画質", profiles.summarize({"preset": "quality", "tunnel": True, "topaz": True}))
        self.assertIn("TopazChat", profiles.summarize({"preset": "quality", "tunnel": True, "topaz": True}))
        self.assertIn("この PC のみ", profiles.summarize({"preset": "recommended"}))
        self.assertIn("1080p 60fps", profiles.summarize({"preset": "custom", "height": 1080, "fps": 60, "bitrate_kbps": 14000}))
        self.assertEqual(profiles.summarize({"source": "music"}), "音楽モード")
        profiles.summarize({"preset": object(), "height": "x", "fps": None})      # 壊れた値でも、例外を出さないこと(下で確かめる)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "profiles.json"
        self.store = profiles.ProfileStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_list_get_delete(self):
        self.assertEqual(self.store.list(), [])
        ok, err = self.store.save("ゲーム", profiles.extract(engine.Settings(preset="quality", topaz=True)))
        self.assertTrue(ok, err)
        self.assertEqual([p["name"] for p in self.store.list()], ["ゲーム"])
        self.assertEqual(self.store.get("ゲーム")["preset"], "quality")
        self.assertEqual(self.store.get("ゲーム ")["preset"], "quality")            # 前後の空白は、無視
        self.assertIsNone(self.store.get("ない"))
        self.assertTrue(self.store.delete("ゲーム"))
        self.assertFalse(self.store.delete("ゲーム"))
        self.assertEqual(self.store.list(), [])

    def test_same_name_overwrites_even_with_different_width_or_case(self):
        self.store.save("Game", {"preset": "quality"})
        self.store.save("ＧＡＭＥ", {"preset": "compat"})
        items = self.store.list()
        self.assertEqual(len(items), 1)
        self.assertEqual(self.store.get("game")["preset"], "compat")

    def test_limit(self):
        for i in range(profiles.MAX_PROFILES):
            self.assertTrue(self.store.save(f"s{i}", {"preset": "compat"})[0])
        ok, err = self.store.save("one-more", {"preset": "compat"})
        self.assertFalse(ok)
        self.assertIn("20", err)
        self.assertTrue(self.store.save("s0", {"preset": "quality"})[0])               # 上書きは、できる

    def test_invalid_names_are_refused(self):
        for bad in ("", " ", "x" * 25, "​"):
            self.assertFalse(self.store.save(bad, {})[0])

    def test_unknown_fields_are_not_stored(self):
        self.store.save("a", {"preset": "compat", "window_hwnd": 99, "auto_update": False, "evil": 1, "source": "window"})
        d = self.store.get("a")
        self.assertEqual(set(d), {"preset"})
        self.store.save("m", {"source": "music"})
        self.assertEqual(self.store.get("m")["source"], "music")

    def test_corrupted_file_is_set_aside(self):
        for junk in ("", "{not json", "[1,2,3]", '{"profiles": "x"}', "\x00\x01"):
            self.path.write_text(junk, encoding="utf-8")
            self.assertEqual(self.store.list(), [], junk)
        self.path.write_text("{broken", encoding="utf-8")
        self.store.list()
        self.assertTrue(self.path.with_suffix(".bak").exists())
        self.assertTrue(self.store.save("ok", {"preset": "compat"})[0])               # そのあとも、使える

    def test_hostile_file_contents_are_filtered(self):
        big = [{"name": f"n{i}", "settings": {"preset": "compat"}} for i in range(500)]
        items = [None, 5, "x", {"name": 5, "settings": {}}, {"name": "a", "settings": "no"}, {"name": "dup", "settings": {"preset": "quality"}},
                 {"name": "ＤＵＰ", "settings": {"preset": "compat"}}, {"name": "x" * 99, "settings": {}},
                 {"name": "inj", "settings": {"window_hwnd": 1, "source": "window", "preset": "compat"}}] + big
        self.path.write_text(json.dumps({"profiles": items}), encoding="utf-8")
        out = self.store.list()
        names = [p["name"] for p in out]
        self.assertLessEqual(len(out), profiles.MAX_PROFILES)
        self.assertEqual(names.count("dup"), 1)
        self.assertNotIn("ＤＵＰ", names)
        self.assertEqual(set(self.store.get("inj")), {"preset"})

    def test_write_failure_is_reported_not_raised(self):
        bad = profiles.ProfileStore(Path(self.tmp.name) / "no_such_dir" / "profiles.json")
        ok, err = bad.save("a", {"preset": "compat"})
        self.assertFalse(ok)
        self.assertTrue(err)

    def test_atomic_write_leaves_no_tmp(self):
        self.store.save("a", {"preset": "compat"})
        self.assertFalse(self.path.with_suffix(".tmp").exists())
        json.loads(self.path.read_text(encoding="utf-8"))

    def test_unicode_roundtrip(self):
        self.store.save("🎮 ゲーム", {"preset": "compat", "topaz_key": "abc"})
        self.assertEqual(self.store.get("🎮 ゲーム")["topaz_key"], "abc")


class ApplyTests(unittest.TestCase):
    def test_applying_sanitizes_hostile_values(self):
        cur = engine.Settings(window_hwnd=777, window_title="keep", auto_update=False)
        evil = {"preset": "rm -rf", "bitrate_kbps": 10 ** 9, "fps": -5, "height": 99999, "topaz_key": "a/b?c", "tunnel": "yes",
                "encoder": "../../x", "segment": 1e9, "audio_delay_ms": 10 ** 9, "monitor_index": -3, "mix": "no"}
        s = engine.Settings.from_dict({**asdict(cur), **evil})
        self.assertEqual(s.preset, "compat")                         # S5: 既定は互換性優先
        self.assertLessEqual(s.bitrate_kbps, 30000)
        self.assertGreaterEqual(s.fps, 10)
        self.assertLessEqual(s.height, 2160)
        self.assertEqual(s.topaz_key, "")
        self.assertEqual(s.encoder, "auto")
        self.assertLessEqual(s.segment, 2.0)
        self.assertLessEqual(s.audio_delay_ms, 2000)
        self.assertGreaterEqual(s.monitor_index, 0)
        self.assertEqual(s.mix, {})
        self.assertEqual(s.window_hwnd, 777)                                      # 現在のウィンドウの指定は、そのまま


if __name__ == "__main__":
    unittest.main()
