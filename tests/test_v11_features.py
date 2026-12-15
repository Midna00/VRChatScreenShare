"""v1.1.0 新機能 7 件 (#3, #4, #12, #14, #20, #23, #25) + 多言語歌詞オーバーレイ + 敵対的エッジケーステスト。"""
from __future__ import annotations

import http.client
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import engine
import music_overlay
import profiles
import server

ROOT = Path(__file__).resolve().parent.parent


class V11FeatureTests(unittest.TestCase):
    def test_settings_validation_and_profiles_for_new_fields(self) -> None:
        s = engine.Settings.from_dict({
            "music_source": "invalid",
            "lyric_style": "bogus",
            "music_blur_bg": False,
            "music_visualizer": False,
            "music_progress": False,
            "show_cursor": False,
            "adaptive_bitrate": False,
            "notify_sound": False,
        })
        self.assertEqual(s.music_source, "auto")
        self.assertEqual(s.lyric_style, "standard")
        self.assertFalse(s.music_blur_bg)
        self.assertFalse(s.music_visualizer)
        self.assertFalse(s.music_progress)
        self.assertFalse(s.show_cursor)
        self.assertFalse(s.adaptive_bitrate)
        self.assertFalse(s.notify_sound)

        s2 = engine.Settings.from_dict({
            "music_source": "spotify",
            "lyric_style": "karaoke",
            "show_cursor": False,
            "adaptive_bitrate": False,
            "notify_sound": False,
            "music_blur_bg": False,
        })
        extracted = profiles.extract(s2)
        for key in ("music_source", "lyric_style", "music_blur_bg", "music_visualizer",
                    "music_progress", "show_cursor", "adaptive_bitrate", "notify_sound"):
            self.assertIn(key, extracted, f"profiles.FIELDS missing {key}")
        self.assertEqual(extracted["music_source"], "spotify")
        self.assertEqual(extracted["lyric_style"], "karaoke")
        self.assertFalse(extracted["show_cursor"])

    def test_feature_04_smtc_app_mapping_and_adversarial_cases(self) -> None:
        self.assertEqual(engine.smtc_app_to_exe("Spotify.exe"), "Spotify.exe")
        self.assertEqual(engine.smtc_app_to_exe("Brave.Q2QWMIZJL5YV7357"), "brave.exe")
        self.assertEqual(engine.smtc_app_to_exe("Chrome"), "chrome.exe")
        self.assertEqual(engine.smtc_app_to_exe("MSEdge"), "msedge.exe")
        self.assertEqual(engine.smtc_app_to_exe("AppleInc.AppleMusicWin_nzyj5cx40ttqa!App"), "AppleMusic.exe")
        self.assertEqual(engine.smtc_app_to_exe("Microsoft.ZuneMusic_8wekyb3d8bbwe!Microsoft.ZuneMusic"), "Microsoft.Media.Player.exe")
        self.assertEqual(engine.smtc_app_label("Brave.Q2QWMIZJL5YV7357"), "Brave")
        self.assertEqual(engine.smtc_app_label("AppleInc.AppleMusicWin_nzyj5cx40ttqa!App"), "Apple Music")
        self.assertEqual(engine.smtc_app_to_exe(r"C:\Apps\MyPlayer.exe"), "MyPlayer.exe")
        # 敵対的ケース: "edge" を含む無関係アプリが Edge に誤爆しないこと
        self.assertEqual(engine.smtc_app_to_exe("KnowledgeBase.exe"), "KnowledgeBase.exe")
        # 敵対的ケース: DateTimeOffset.MinValue (負の大きな upd) で再生位置が曲末に張り付かないこと
        now = 1796000000.0
        pos = engine.estimate_position({"pos": 42.0, "end": 200.0, "upd": -62135596800.0, "status": "Playing"}, now)
        self.assertAlmostEqual(pos, 42.0, places=2)
        # 正常な upd は現在時刻まで補間されること
        pos2 = engine.estimate_position({"pos": 42.0, "end": 200.0, "upd": now - 3.5, "status": "Playing"}, now)
        self.assertAlmostEqual(pos2, 45.5, places=2)

    def test_multilingual_overlay_and_real_ffmpeg_all_styles(self) -> None:
        """韓国語・日本語・中国語・タイ語・ロシア語・アラビア語混在の多言語オーバーレイ PNG を描画し、
        実 ffmpeg でぼかし背景 + 再生バー + 波形ビジュアライザー + 歌詞 4 スタイルすべてがエラーなく合成できること。"""
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        if not Path(ff).is_file():
            self.skipTest("bundled ffmpeg not found")

        prog_bar = engine.format_music_progress(83.0, 225.0)
        self.assertIn("1:23", prog_bar)
        self.assertIn("3:45", prog_bar)
        self.assertIn("━", prog_bar)
        self.assertEqual(engine.format_music_progress(None, 200.0), "")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            t_f = p / "title.txt"
            a_f = p / "artist.txt"
            l1_f = p / "l1.txt"
            l2_f = p / "l2.txt"
            pr_f = p / "prog.txt"
            cov_f = p / "cover.png"
            ov_f = p / "overlay.png"
            t_f.write_text("봄날 (Spring Day)", encoding="utf-8")
            a_f.write_text("BTS & NewJeans", encoding="utf-8")
            l1_f.write_text("보고 싶다 会いたい", encoding="utf-8")
            l2_f.write_text("简体繁體 Привет สวัสดี مرحبا", encoding="utf-8")
            pr_f.write_text(prog_bar, encoding="utf-8")
            cov_f.write_bytes(engine.make_placeholder_png(rgb=(80, 120, 200)))

            empty_len = len(music_overlay.make_empty_overlay_png())
            for style in engine.LYRIC_STYLES:
                ov_bytes = music_overlay.render_overlay_png(
                    title="봄날 (Spring Day) · 日本語 & 中文",
                    artist="방탄소년단 (BTS) · NewJeans (뉴진스)",
                    lyric1="보고 싶다 이렇게 말하니까 더 보고 싶다 (会いたい)",
                    lyric2="简体中文 繁體中文 · Привет · สวัสดี · مرحبا",
                    pos=83.0, end=225.0,
                    show_progress=True, show_lyrics=True, lyric_style=style,
                    blur_bg=True, visualizer=True, app_label="YouTube Music",
                )
                self.assertTrue(ov_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertGreater(len(ov_bytes), empty_len + 2000, f"style={style} overlay looks blank")
                ov_f.write_bytes(ov_bytes)

                # 新多言語オーバーレイ合成パス (overlay_index=3)
                fg = engine.build_music_filter(
                    True, engine.music_font(), str(t_f), str(a_f), 2,
                    str(l1_f), str(l2_f),
                    audio_filter="aresample=async=1:first_pts=0",
                    blur_bg=True, visualizer=True,
                    progress_file=str(pr_f), lyric_style=style, fps=15,
                    overlay_index=3,
                )
                self.assertIn("gblur=", fg)
                self.assertIn("showwaves=", fg)
                self.assertIn("[3:v]overlay=0:0", fg)
                r = subprocess.run(
                    [
                        ff, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=0x0f0f12:s=1280x720:r=15:d=0.4",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=0.4",
                        "-loop", "1", "-framerate", "15", "-t", "0.4", "-i", str(cov_f),
                        "-loop", "1", "-framerate", "15", "-t", "0.4", "-i", str(ov_f),
                        "-filter_complex", fg,
                        "-map", "[v]", "-map", "[a]",
                        "-t", "0.3", "-f", "null", "-",
                    ],
                    capture_output=True, text=True, timeout=15, creationflags=engine.CREATE_NO_WINDOW,
                )
                self.assertEqual(r.returncode, 0, f"overlay style={style} failed: {r.stderr}")

    def test_feature_14_show_cursor_flag_in_ddagrab_and_window_capture(self) -> None:
        ports = engine.Ports(rtsp=8554, hls=8888, internal=8889, rtmp=1935)
        s_off = engine.Settings.from_dict({"source": "monitor", "show_cursor": False}).effective()
        args_off = engine.build_ffmpeg_args("ffmpeg", s_off, "h264_nvenc", ports)
        self.assertTrue(any("draw_mouse=0" in x for x in args_off))

        s_on = engine.Settings.from_dict({"source": "monitor", "show_cursor": True}).effective()
        args_on = engine.build_ffmpeg_args("ffmpeg", s_on, "h264_nvenc", ports)
        self.assertTrue(any("draw_mouse=1" in x for x in args_on))

        wc_off = engine.WindowCapture("ffmpeg", 0, 30, 720, canvas=(1280, 720), monitor=0, monitor_dim=(1920, 1080), show_cursor=False)
        self.assertIn("draw_mouse=0", wc_off._primary_graph())
        wc_win = engine.WindowCapture("ffmpeg", 0, 30, 720, canvas=(1280, 720), show_cursor=False)
        wc_win.hwnd = 12345
        wc_win.monitor = -1
        self.assertIn("capture_cursor=0", wc_win._primary_graph())

    def test_feature_12_camera_pip_args_api_and_privacy_hide(self) -> None:
        wc = engine.WindowCapture("ffmpeg", 0, 30, 720, canvas=(1280, 720), monitor=0, monitor_dim=(1920, 1080))
        wc.pip_camera = "OBS Virtual Camera"
        wc.pip_dim = (16, 9)
        wc.pip_corner = "tr"
        wc.pip_scale = 0.25
        spec = wc._pip_capture_args()
        self.assertIsNotNone(spec)
        args, geom = spec
        self.assertIn("-f", args)
        self.assertIn("dshow", args)
        self.assertIn("video=OBS Virtual Camera", args)
        self.assertTrue(any("fps=30," in a for a in args))
        self.assertEqual(geom[0] % 2, 0)
        self.assertEqual(geom[1] % 2, 0)

        # 敵対的ケース: 映像を隠す(_do_hide)でカメラ PiP も必ず解除されること(プライバシー保護)
        st = engine.Streamer()
        st.phase = "live"
        st._wincap = wc
        st._pip_title = "カメラ: OBS Virtual Camera"
        ok, _ = st._do_hide(wc)
        self.assertTrue(ok)
        self.assertEqual(wc.pip_camera, "")
        self.assertEqual(st._pip_title, "")

        # 敵対的ケース: DirectShow 区切り文字 ':' インジェクションを拒否すること
        streamer = mock.MagicMock(spec=engine.Streamer)
        streamer.phase = "live"
        streamer.set_pip.return_value = (True, "カメラ「OBS Virtual Camera」を重ねました")
        app = server.AppServer(streamer, ROOT / "ui", server.LogBuffer())
        app.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", app.port, timeout=5)
            headers = {
                "Host": f"127.0.0.1:{app.port}",
                "X-Token": app.token,
                "Origin": f"http://127.0.0.1:{app.port}",
                "Content-Type": "application/json",
            }
            conn.request("POST", "/api/pip", body=json.dumps({"hwnd": 0, "camera": "OBS:audio=Mic", "corner": "br", "size": 25}), headers=headers)
            r_bad = conn.getresponse()
            r_bad.read()
            self.assertEqual(r_bad.status, 400)

            conn.request("POST", "/api/pip", body=json.dumps({"hwnd": 0, "camera": "OBS Virtual Camera", "corner": "br", "size": 25}), headers=headers)
            r = conn.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            conn.close()
            self.assertEqual(r.status, 200)
            self.assertTrue(data["ok"])
            streamer.set_pip.assert_called_once_with(0, "br", 25, camera="OBS Virtual Camera")
        finally:
            app.stop()

    def test_feature_23_adaptive_bitrate_avoids_brief_glitches_and_recovers(self) -> None:
        st = engine.Streamer()
        st.phase = "live"
        st._gen = 1
        st.settings = engine.Settings.from_dict({"preset": "quality", "adaptive_bitrate": True}).effective()
        st._ffmpeg_ctx = ("ffmpeg", st.settings, "h264_nvenc", None)
        st._adaptive_base_kbps = 16000
        st._adaptive_cur_kbps = 16000
        st._adaptive_step = 0
        st._adaptive_last_change = 0.0

        applied: list[tuple[int, int]] = []
        def fake_apply(_gen, step, kbps):
            applied.append((step, kbps))
            st._adaptive_step = step
            st._adaptive_cur_kbps = kbps
            st._adaptive_last_change = 0.0
            st._adaptive_busy = False
            return True
        st._apply_adaptive_bitrate = fake_apply

        # 一瞬(4 秒)の高負荷では ffmpeg を再起動しないこと(VRChat プレイヤー保護)
        st._watch_adaptive_bitrate(1, 0.70)
        st._adaptive_bad_since -= 4.0
        st._watch_adaptive_bitrate(1, 0.70)
        time.sleep(0.05)
        self.assertEqual(applied, [])

        # 15 秒連続で speed < 0.78 → Step 1 (約 65% = 10400 kbps)
        st._adaptive_bad_since -= 12.0
        st._watch_adaptive_bitrate(1, 0.70)
        for _ in range(20):
            if applied:
                break
            time.sleep(0.02)
        self.assertEqual(applied, [(1, 10400)])

        # 180 秒間安定 (speed >= 0.98) → Step 0 (16000 kbps) へ復帰
        st._watch_adaptive_bitrate(1, 1.0)
        st._adaptive_good_since -= 181.0
        st._watch_adaptive_bitrate(1, 1.0)
        for _ in range(20):
            if len(applied) >= 2:
                break
            time.sleep(0.02)
        self.assertEqual(applied, [(1, 10400), (0, 16000)])

    def test_feature_25_tunnel_health_probe_checks_local_hls_before_restart(self) -> None:
        st = engine.Streamer()
        st.phase = "live"
        st._gen = 1
        st.tunnel_state = "ok"
        st.urls["public_hls"] = "https://example.trycloudflare.com/tok/live/index.m3u8"
        st._probe_public = lambda _u: False
        restarted = []
        st._restart_tunnel = lambda: (restarted.append(True), st._emit_tunnel_event("reconnecting"))

        # 敵対的ケース: ローカル HLS 自体が落ちているときはトンネルのせいにしない(URL を壊さない)
        st._probe_local_hls = lambda: False
        st._run_tunnel_probe(1, st.urls["public_hls"])
        st._run_tunnel_probe(1, st.urls["public_hls"])
        self.assertEqual(restarted, [])
        self.assertEqual(st._tunnel_probe_fails, 0)

        # ローカル HLS は正常なのに公開 URL だけ 2 回連続失敗 → トンネル自動再接続
        st._probe_local_hls = lambda: True
        st._run_tunnel_probe(1, st.urls["public_hls"])
        self.assertEqual(restarted, [])
        self.assertEqual(st._tunnel_probe_fails, 1)

        st._run_tunnel_probe(1, st.urls["public_hls"])
        self.assertEqual(restarted, [True])
        self.assertEqual(st._tunnel_event_kind, "reconnecting")
        self.assertEqual(st._tunnel_event_seq, 1)

    def test_code_review_h1_owned_cleanup_and_l7_audio_buffer_cap(self) -> None:
        # H1: start() 中にキャンセルされても _track_owned で登録したリソースが確実に解放されること
        st = engine.Streamer()
        stopped: list[str] = []

        class FakeRes:
            def __init__(self, name: str):
                self.name = name
            def stop(self):
                stopped.append(self.name)

        class FakeClosable:
            def close(self):
                stopped.append("proxy")

        st._tls.owned = []
        st._track_owned(FakeRes("wincap").stop)
        st._track_owned(FakeClosable().close)
        st._cleanup_owned()
        self.assertEqual(stopped, ["proxy", "wincap"])
        self.assertEqual(st._tls.owned, [])

        # L7: ProcessFeeder / LoopbackFeeder の _buf が 2 秒上限で頭切りされること
        pf = engine.ProcessFeeder.__new__(engine.ProcessFeeder)
        pf.rate = 48000
        pf.ch = 2
        pf.sample_bytes = 4
        pf._buf = bytearray()
        pf._lock = threading.Lock()
        pf._stop = threading.Event()
        pf._proc = mock.MagicMock()
        max_bytes = pf.rate * pf.ch * pf.sample_bytes * 2  # 2 秒分 (48kHz stereo int32)
        chunk = b"\x01\x02\x03\x04" * (48000 * 3)          # 3 秒分 (s16le → s32le 変換後は 3 秒分)
        pf._proc.stdout.read = mock.MagicMock(side_effect=[chunk, b""])
        pf._read_pcm(pf._proc)
        self.assertLessEqual(len(pf._buf), max_bytes)
        self.assertEqual(len(pf._buf) % (pf.ch * pf.sample_bytes), 0)

    def test_music_visual_gimmicks_palette_beat_transition_and_real_ffmpeg(self) -> None:
        """v1.2.0 音楽モード 3 ギミック(代表色テーマ・ビート連動・曲切替演出)と実 ffmpeg 24fps エンコード検証。"""
        import array
        import math

        # 1) Settings & profiles 永続化
        s = engine.Settings.from_dict({
            "source": "music",
            "music_color_theme": False,
            "music_beat_react": False,
            "music_transition": False,
        })
        self.assertFalse(s.music_color_theme)
        self.assertFalse(s.music_beat_react)
        self.assertFalse(s.music_transition)
        ext = profiles.extract(s)
        self.assertEqual((ext["music_color_theme"], ext["music_beat_react"], ext["music_transition"]), (False, False, False))

        # 2) ジャケット代表色 2〜3 色抽出(赤×青 2 色ジャケット vs モノクロ)
        w, h = 64, 64
        half = (w * h) // 2
        cov_rb = (bytes((30, 50, 235, 255)) * half) + (bytes((235, 110, 30, 255)) * half)
        bg_dark, acc1, acc2 = music_overlay.extract_cover_palette(cov_rb, w, h)
        self.assertLess(max(bg_dark), 80)        # 背景は白文字可読のため暗め
        self.assertGreater(max(acc1), 180)       # 主アクセント色は鮮やか
        self.assertNotEqual(acc1, acc2)          # 2 色目が別クラスタから抽出される
        mono = bytes((120, 120, 120, 255)) * (w * h)
        self.assertEqual(music_overlay.extract_cover_palette(mono, w, h), music_overlay.DEFAULT_PALETTE)

        # 3) BeatAnalyzer: 無音 → 低音 65Hz キックバースト → 減衰
        ba = music_overlay.BeatAnalyzer(rate=48000)
        b0, bass0, bars0 = ba.snapshot(now=1.0)
        self.assertEqual((b0, bass0), (0.0, 0.0))
        self.assertTrue(all(v == 0.0 for v in bars0))
        # 無音 2 チャンクで平均低音を慣らしてから強い 65Hz サイン波キックを投入
        ba.feed(bytes(48000 * 4 // 25), sample_bytes=2, ch=2, now=1.00)
        n_fr = 48000 // 20  # 50ms
        pcm_kick = array.array("h")
        for i in range(n_fr):
            v = int(26000 * math.sin(2.0 * math.pi * 65.0 * i / 48000.0))
            pcm_kick.append(v)
            pcm_kick.append(v)
        ba.feed(pcm_kick.tobytes(), sample_bytes=2, ch=2, now=1.20)
        b1, bass1, bars1 = ba.snapshot(now=1.21)
        self.assertGreater(b1, 0.25)
        self.assertGreater(bass1, 0.15)
        self.assertGreater(max(bars1), 0.20)
        # 2 秒後は無音減衰して 0 に戻る
        b2, bass2, _ = ba.snapshot(now=3.50)
        self.assertEqual((b2, bass2), (0.0, 0.0))

        # 4) MusicCanvas: ビート連動・代表色テーマ・曲切替(クロスフェード+スライドイン+NEXT)でフレームが変化すること
        beat_state = [0.0]
        mc = music_overlay.MusicCanvas(
            str(ROOT / "bin" / "ffmpeg.exe"), fps=24,
            beat_fn=lambda: (beat_state[0], beat_state[0] * 0.8, [beat_state[0]] * 16),
            color_theme=True, beat_react=True, transition=True,
        )
        cov1 = bytes((40, 70, 230, 255)) * (music_overlay.COVER_PX * music_overlay.COVER_PX)
        cov2 = bytes((230, 180, 30, 255)) * (music_overlay.COVER_PX * music_overlay.COVER_PX)
        mc.update_cover(None, bgra_override=cov1, now=10.0)
        mc.update_state("曲1", "Artist A", "日本語と한국어歌詞", "次の行", pos=30.0, end=180.0, app_label="Spotify", track_key="t1", now=10.0)
        f_calm = mc.render_frame_bgra(now=13.0)
        self.assertEqual(len(f_calm), 1280 * 720 * 4)

        beat_state[0] = 0.9
        f_beat = mc.render_frame_bgra(now=13.05)
        self.assertNotEqual(f_calm, f_beat)  # ビート拡大・明滅・波形が反映される

        beat_state[0] = 0.0
        mc.update_state("曲2", "Artist B", "新しい歌詞", "", pos=1.0, end=200.0, app_label="Spotify", track_key="t2", now=14.0)
        mc.update_cover(None, bgra_override=cov2, now=14.0)
        f_next_mid = mc.render_frame_bgra(now=14.35)   # NEXT + スライドイン + クロスフェード中
        f_settled = mc.render_frame_bgra(now=16.20)    # 遷移完了後(NOW PLAYING + 新色)
        self.assertNotEqual(f_next_mid, f_settled)
        self.assertNotEqual(f_calm, f_settled)

        # 回帰テスト: update_cover() が update_state() より先に呼ばれても旧ジャケット/旧パレットが上書きされないこと
        pal_before = mc.current_palette
        mc.update_cover(None, bgra_override=cov1, now=20.0)
        mc.update_state("曲3", "Artist C", "", "", pos=0.0, end=150.0, app_label="Spotify", track_key="t3", now=20.01)
        self.assertEqual(mc._prev_palette, pal_before)
        self.assertEqual(mc._prev_cover, cov2)

        # 5) build_ffmpeg_args の live MusicCanvas 経路 + 実 ffmpeg エンコード確認
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        if Path(ff).is_file():
            ports = engine.Ports(rtsp=8554, hls=8888, internal=8889, rtmp=1935)
            s_music = engine.Settings.from_dict({"source": "music", "audio_device": engine.TONE_AUDIO}).effective()
            port = mc.start()
            try:
                ff_args = engine.build_ffmpeg_args(
                    ff, s_music, "libx264", ports,
                    capture={"port": port, "w": 1280, "h": 720, "pix_fmt": "bgra", "fps": 24},
                )
                self.assertIn("bgra", ff_args)
                self.assertIn(f"tcp://127.0.0.1:{port}", ff_args)
                self.assertIn("24", ff_args)
                self.assertIn("192k", ff_args)
                # 実 ffmpeg で TCP rawvideo(BGRA) を 8 フレーム読んで yuv420p 変換(+利用可能な H.264 エンコーダ)できること
                encs = engine.usable_encoders(ff)
                enc_args = ["-c:v", encs[0]] if encs else ["-c:v", "rawvideo"]
                r = subprocess.run(
                    [ff, "-hide_banner", "-loglevel", "error",
                     "-f", "rawvideo", "-pixel_format", "bgra", "-video_size", "1280x720", "-framerate", "24",
                     "-i", f"tcp://127.0.0.1:{port}",
                     "-frames:v", "8", "-vf", "format=yuv420p", *enc_args, "-f", "null", "-"],
                    capture_output=True, timeout=15, creationflags=engine.CREATE_NO_WINDOW,
                )
                self.assertEqual(r.returncode, 0, r.stderr.decode(errors="replace"))
                self.assertGreaterEqual(mc.frames, 8)
            finally:
                mc.stop()

    def test_audio_equalizer_presets_custom_validation_and_real_ffmpeg(self) -> None:
        """イコライザー(複数プリセット＋5バンドカスタム)の検証・フィルタ生成・実 ffmpeg 動作確認。"""
        # 1) 不正入力のクランプ・サニタイズ
        s_bad = engine.Settings.from_dict({
            "audio_eq_preset": "evil;rm",
            "audio_eq_bands": [99, -99, True, float("nan"), "bad"],
        })
        self.assertEqual(s_bad.audio_eq_preset, "flat")
        self.assertEqual(s_bad.audio_eq_bands, [12, -12, 0, 0, 0])
        self.assertNotIn("equalizer=", engine.audio_chain(s_bad))

        # 2) カスタム 5 バンド(0 dB バンドは省略、リミッターの前に配置) + profiles 保存
        s_cust = engine.Settings.from_dict({
            "audio_eq_preset": "custom",
            "audio_eq_bands": [6, 0, -3, 4, 12],
        })
        chain = engine.audio_chain(s_cust)
        self.assertIn("equalizer=f=60:t=q:w=0.9:g=6", chain)
        self.assertNotIn("equalizer=f=230:", chain)
        self.assertIn("equalizer=f=910:t=q:w=1.0:g=-3", chain)
        self.assertIn("equalizer=f=3600:t=q:w=1.0:g=4", chain)
        self.assertIn("equalizer=f=12000:t=q:w=0.8:g=12", chain)
        self.assertLess(chain.index("equalizer="), chain.index("alimiter="))
        ext = profiles.extract(s_cust)
        self.assertEqual(ext["audio_eq_preset"], "custom")
        self.assertEqual(ext["audio_eq_bands"], [6, 0, -3, 4, 12])

        # 3) 全プリセット + カスタムを実 ffmpeg で実行してエラーが出ないこと
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        if Path(ff).is_file():
            for preset_name in (*engine.EQ_PRESETS.keys(), "custom"):
                st = engine.Settings.from_dict({
                    "audio_eq_preset": preset_name,
                    "audio_eq_bands": [12, -6, 0, 6, -12],
                })
                af = engine.audio_chain(st)
                r = subprocess.run(
                    [ff, "-hide_banner", "-loglevel", "error",
                     "-f", "lavfi", "-i", "sine=frequency=440:duration=0.1",
                     "-af", af, "-f", "null", "-"],
                    capture_output=True, timeout=10, creationflags=engine.CREATE_NO_WINDOW,
                )
                self.assertEqual(r.returncode, 0, f"preset={preset_name}: {r.stderr.decode(errors='replace')}")


if __name__ == "__main__":
    unittest.main()
