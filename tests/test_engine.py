"""エンジンの単体テスト(実際の ffmpeg や配信は起動しない)。"""
import http.client
import json
import socket
import sys
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import struct
import subprocess
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        s = engine.Settings()
        self.assertEqual(s.source, "monitor")
        self.assertEqual(s.audio_device, engine.AUTO_AUDIO)
        self.assertTrue(s.tunnel)
        self.assertFalse(s.lan)

    def test_from_dict_ignores_unknown_and_bad_types(self):
        s = engine.Settings.from_dict({"fps": "abc", "bitrate_kbps": None, "unknown": 1, "tunnel": "yes", "lan": True})
        self.assertEqual(s.fps, 30)               # 不正な型 → 既定値
        self.assertEqual(s.bitrate_kbps, 4000)
        self.assertTrue(s.tunnel)                 # bool 以外 → 既定値(True)
        self.assertTrue(s.lan)

    def test_from_dict_clamps_ranges(self):
        s = engine.Settings.from_dict({"fps": 999, "bitrate_kbps": 1, "height": 5, "segment": 99, "monitor_index": -3})
        self.assertEqual(s.fps, 60)
        self.assertEqual(s.bitrate_kbps, 500)
        self.assertEqual(s.height, 240)
        self.assertEqual(s.segment, 2.0)
        self.assertEqual(s.monitor_index, 0)

    def test_from_dict_rejects_unknown_enums(self):
        s = engine.Settings.from_dict({"source": "evil", "preset": "x", "encoder": "rm -rf", "profile": "ultra"})
        self.assertEqual((s.source, s.preset, s.encoder, s.profile), ("monitor", "compat", "auto", "high"))

    def test_height_zero_means_original(self):
        self.assertEqual(engine.Settings.from_dict({"height": 0}).height, 0)

    def test_from_dict_never_crashes_on_garbage(self):
        for garbage in ({}, {"fps": []}, {"source": 5}, {"height": {}}, {"segment": "nan"}):
            engine.Settings.from_dict(garbage)

    def test_effective_applies_preset(self):
        s = engine.Settings.from_dict({"preset": "compat", "height": 1080, "fps": 60}).effective()
        self.assertEqual((s.height, s.fps, s.bitrate_kbps, s.profile), (720, 30, 3000, "main"))

    def test_presets_quality_per_frame_is_ordered(self):
        # 画質は「1 フレームあたりのビットレート」で決まる。高画質 > おすすめ > 互換性優先(画素数も考慮)の順であること
        def bits_per_pixel(p):
            h = p["height"]
            w = h * 16 // 9
            return p["bitrate_kbps"] * 1000 / p["fps"] / (w * h)
        r, c, q = (bits_per_pixel(engine.PRESETS[k]) for k in ("recommended", "compat", "quality"))
        self.assertGreater(q, r)
        self.assertGreaterEqual(c, r * 0.9)   # 互換性優先は解像度が低い分、1 画素あたりは同等以上

    def test_effective_custom_keeps_values(self):
        s = engine.Settings.from_dict({"preset": "custom", "height": 480, "fps": 15, "bitrate_kbps": 1200}).effective()
        self.assertEqual((s.height, s.fps, s.bitrate_kbps), (480, 15, 1200))


class FfmpegArgsTests(unittest.TestCase):
    ports = engine.Ports(8554, 8888, 8889)

    def args(self, **kw):
        s = engine.Settings.from_dict(kw).effective()
        return engine.build_ffmpeg_args("ffmpeg", s, kw.get("_enc", "h264_nvenc"), self.ports, kw.get("_loop"))

    def test_monitor_uses_ddagrab(self):
        a = self.args(source="monitor", monitor_index=2, audio_device="")
        joined = " ".join(a)
        self.assertIn("ddagrab=output_idx=2:framerate=30", joined)
        self.assertIn("hwdownload,format=bgra", joined)
        self.assertNotIn("-map 1:a", joined)

    def test_window_uses_hwnd(self):
        a = self.args(source="window", window_hwnd=123456, audio_device="")
        self.assertIn("hwnd=123456", a)
        self.assertIn("gdigrab", a)

    def test_test_source_is_realtime(self):
        a = self.args(source="test", audio_device="")
        src = next(x for x in a if x.startswith("testsrc2=size=1280x720:rate=30"))
        self.assertEqual(a[a.index(src) - 4], "-re")  # -re -f lavfi -i testsrc2

    def test_test_source_shows_the_current_time_so_the_delay_can_be_measured_in_vrchat(self):
        a = self.args(source="test", audio_device="")
        src = next(x for x in a if x.startswith("testsrc2="))
        self.assertIn("drawtext", src)
        self.assertIn("%{localtime}", src)

    def test_auto_audio_placeholder_is_not_passed_to_ffmpeg(self):
        a = self.args(source="test", audio_device=engine.AUTO_AUDIO)
        self.assertNotIn("dshow", a)
        self.assertNotIn("-c:a", a)

    def test_dshow_audio(self):
        a = self.args(source="test", audio_device="MIC (X)")
        self.assertIn("audio=MIC (X)", a)
        self.assertIn("-c:a", a)

    def test_tone_audio_for_connection_test(self):
        a = self.args(source="test", audio_device=engine.TONE_AUDIO)
        joined = " ".join(a)
        self.assertIn("sine=frequency=880:beep_factor=4", joined)
        self.assertIn("-c:a", a)
        self.assertEqual(a.count("-map"), 2)

    def test_test_source_with_audio_uses_tone_but_none_stays_silent(self):
        s = engine.Streamer()
        with_audio, loop = s._resolve_audio(engine.Settings(source="test", audio_device=engine.AUTO_AUDIO), "ffmpeg")
        self.assertEqual(with_audio.audio_device, engine.TONE_AUDIO)
        self.assertIsNone(loop)
        self.assertEqual(s.audio_mode, "tone")
        s2 = engine.Streamer()
        silent, _ = s2._resolve_audio(engine.Settings(source="test", audio_device=""), "ffmpeg")
        self.assertEqual(silent.audio_device, "")
        self.assertEqual(s2.audio_mode, "none")

    def test_loopback_audio_uses_stdin_pipe(self):
        loop = {"defaultSampleRate": 48000, "maxInputChannels": 2}
        a = self.args(source="test", audio_device="loopback:SPK", _loop=loop)
        self.assertIn("pipe:0", a)
        self.assertEqual(a[a.index("-ar") + 1], "48000")
        self.assertIn("-map", a)
        self.assertEqual(a.count("-map"), 2)

    def test_output_goes_to_local_rtsp_only(self):
        a = self.args(source="test", audio_device="")
        self.assertEqual(a[-1], "rtsp://127.0.0.1:8554/live")

    def test_keyframe_interval_matches_segment(self):
        a = self.args(source="test", audio_device="", preset="recommended")
        self.assertEqual(a[a.index("-g") + 1], "30")             # 30fps × 1.0s(v1.5.1 から、どのプリセットも区間 1.0 秒)
        self.assertIn("expr:gte(t,n_forced*1.0)", a)
        b = self.args(source="test", audio_device="", preset="compat")
        self.assertEqual(b[b.index("-g") + 1], "30")             # 30fps × 1.0s

    def test_encoder_specific_args(self):
        self.assertIn("h264_nvenc", self.args(source="test", audio_device="", _enc="h264_nvenc"))
        x = self.args(source="test", audio_device="", _enc="libx264")
        self.assertIn("libx264", x)
        self.assertIn("zerolatency", x)

    def test_hardware_encoders_force_idr(self):
        # AMF は指定しないと IDR ではない I フレームを出し、HLS が始まらない(実機で確認した不具合の再発防止)
        for enc in ("h264_amf", "h264_nvenc", "h264_qsv"):
            a = self.args(source="test", audio_device="", _enc=enc)
            self.assertEqual(a[a.index("-forced_idr") + 1], "1", enc)
        self.assertNotIn("-forced_idr", self.args(source="test", audio_device="", _enc="libx264"))

    def test_downscale_uses_bicubic_not_bilinear(self):
        self.assertIn("flags=bicubic", " ".join(self.args(source="test", audio_device="")))
        self.assertNotIn("fast_bilinear", " ".join(self.args(source="test", audio_device="")))

    def test_gpu_encoders_use_vbr_with_headroom(self):
        # 実機の画面での比較(SSIM)で、CBR より VBR + 高品質設定の方が高画質だった
        n = self.args(source="test", audio_device="", preset="recommended", _enc="h264_nvenc")
        self.assertEqual(n[n.index("-rc") + 1], "vbr")
        self.assertEqual(n[n.index("-tune") + 1], "hq")
        self.assertEqual(n[n.index("-maxrate") + 1], "9000k")        # 6000k の 1.5 倍
        a = self.args(source="test", audio_device="", _enc="h264_amf")
        self.assertEqual(a[a.index("-rc") + 1], "vbr_peak")
        self.assertEqual(a[a.index("-quality") + 1], "quality")
        self.assertEqual(n[n.index("-bf") + 1], "0")                 # 遅延と互換性のため B フレームは使わない

    def test_software_and_qsv_stay_cbr(self):
        for enc in ("h264_qsv", "libx264"):
            a = self.args(source="test", audio_device="", _enc=enc)
            self.assertEqual(a[a.index("-maxrate") + 1], a[a.index("-b:v") + 1], enc)

    def test_even_dimensions_filter(self):
        a = self.args(source="test", audio_device="", height=0, preset="custom")
        self.assertIn("trunc(iw/2)*2", " ".join(a))
        b = self.args(source="test", audio_device="", height=720, preset="custom")
        self.assertIn("min(720,ih)", " ".join(b))


class MediaMtxConfigTests(unittest.TestCase):
    def test_ports_and_segment(self):
        cfg = engine.mediamtx_config(False, 0.5, engine.Ports(9001, 9002, 9003))
        self.assertIn("rtspAddress: 127.0.0.1:9001", cfg)
        self.assertIn("hlsAddress: 127.0.0.1:9003", cfg)
        self.assertIn("hlsSegmentDuration: 500ms", cfg)

    def test_lan_exposes_only_rtsp(self):
        cfg = engine.mediamtx_config(True, 1.0, engine.Ports())
        self.assertIn("rtspAddress: :8554", cfg)
        self.assertIn("hlsAddress: 127.0.0.1:8889", cfg)   # HLS は常に内部専用(外向きは中継が担当)

    def test_publish_is_localhost_only(self):
        cfg = engine.mediamtx_config(True, 1.0, engine.Ports())
        self.assertIn('ips: ["127.0.0.1", "::1"]', cfg)
        self.assertIn("action: publish", cfg)

    def test_unneeded_protocols_disabled(self):
        cfg = engine.mediamtx_config(False, 1.0, engine.Ports())
        for key in ("rtmp: false", "webrtc: false", "srt: false", "moq: false", "api: false"):
            self.assertIn(key, cfg)


class PortTests(unittest.TestCase):
    def test_pick_ports_avoids_busy_port(self):
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        try:
            p = engine.pick_ports(False, (port, 41001, 41002))
            self.assertNotEqual(p.rtsp, port)
            self.assertEqual(len({p.rtsp, p.hls, p.internal}), 3)
        finally:
            busy.close()

    def test_out_of_range_port_is_treated_as_unavailable(self):
        self.assertFalse(engine._can_bind("127.0.0.1", 70000))
        p = engine.pick_ports(False, (70001, 70002, 70003))
        self.assertTrue(all(0 < x < 65536 for x in (p.rtsp, p.hls, p.internal)))

    def test_pick_ports_returns_distinct(self):
        p = engine.pick_ports(False)
        self.assertEqual(len({p.rtsp, p.hls, p.internal}), 3)


class ExplainTests(unittest.TestCase):
    def test_window_gone(self):
        s = engine.Settings(source="window")
        self.assertIn("ウィンドウ", engine.explain_ffmpeg_failure(["Can't find window 'hwnd=1'"], s))

    def test_screen_capture_denied(self):
        s = engine.Settings(source="monitor")
        self.assertIn("画面を取り込めません", engine.explain_ffmpeg_failure(["ddagrab: Failed to duplicate output"], s))

    def test_encoder_problem(self):
        s = engine.Settings()
        self.assertIn("エンコーダ", engine.explain_ffmpeg_failure(["OpenEncodeSessionEx failed: out of memory (10)"], s))

    def test_unknown_falls_back_to_generic_with_detail(self):
        s = engine.Settings()
        msg = engine.explain_ffmpeg_failure(["something odd"], s)
        self.assertIn("配信を開始できませんでした", msg)
        self.assertIn("something odd", msg)

    def test_empty(self):
        self.assertIn("配信を開始できませんでした", engine.explain_ffmpeg_failure([], engine.Settings()))


class FakeMediaMtx(ThreadingHTTPServer):
    """MediaMTX の HLS の挙動(cookieCheck のリダイレクトと hlsSession クッキー必須)を真似る。"""

    def __init__(self):
        self.session = "s1"
        self.hits = []

        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, body=b"", headers=None):
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.hits.append(self.path)
                cookie = self.headers.get("Cookie", "")
                if self.path.startswith("/live/index.m3u8"):
                    if "cookieCheck=1" not in self.path:
                        return self._send(302, headers={"Location": "/live/index.m3u8?cookieCheck=1"})
                    return self._send(200, b"#EXTM3U\nmain_stream.m3u8\n",
                                      {"Set-Cookie": f"hlsSession={outer.session}; HttpOnly; Secure"})
                if f"hlsSession={outer.session}" not in cookie:
                    return self._send(401, b'{"status":"error","error":"session not found"}')
                if self.path == "/live/main_stream.m3u8":
                    return self._send(200, b"#EXTM3U\n#EXTINF:0.5,\nseg1.ts\n")
                if self.path == "/live/seg1.ts":
                    return self._send(200, b"\x47" * 188)
                return self._send(404, b"nope")

        super().__init__(("127.0.0.1", 0), H)
        self.daemon_threads = True


class HlsProxyTests(unittest.TestCase):
    def setUp(self):
        self.up = FakeMediaMtx()
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.proxy_port = engine._free_port()
        self.proxy = engine.HlsProxy("127.0.0.1", self.proxy_port, self.up.server_address[1])

    def tearDown(self):
        self.proxy.close()
        self.up.shutdown()
        self.up.server_close()

    def get(self, path, method="GET"):
        c = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=5)
        c.request(method, path)
        r = c.getresponse()
        body = r.read()
        headers = dict(r.getheaders())
        c.close()
        return r.status, body, headers

    def test_index_served_without_redirect_or_cookie(self):
        status, body, _ = self.get("/live/index.m3u8")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"#EXTM3U"))

    def test_resolved_url_works_without_any_cookie(self):
        # VRChat の yt-dlp は index.m3u8 を main_stream.m3u8 に解決し、クッキー無しで取得する
        self.get("/live/index.m3u8")
        status, body, _ = self.get("/live/main_stream.m3u8")
        self.assertEqual(status, 200)
        self.assertIn(b"seg1.ts", body)

    def test_segment_served(self):
        status, body, _ = self.get("/live/seg1.ts")
        self.assertEqual((status, len(body)), (200, 188))

    def test_session_expiry_recovers(self):
        self.get("/live/main_stream.m3u8")
        self.up.session = "s2"          # 上流のセッションが切れた
        status, _, _ = self.get("/live/main_stream.m3u8")
        self.assertEqual(status, 200)

    def test_only_live_path_is_proxied(self):
        for p in ("/", "/api/state", "/other/index.m3u8", "/../etc/passwd"):
            status, _, _ = self.get(p)
            self.assertEqual(status, 404, p)

    def test_head_and_cors(self):
        status, body, headers = self.get("/live/main_stream.m3u8", "HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")

    def test_upstream_down_gives_502_not_crash(self):
        self.up.shutdown()
        self.up.server_close()
        status, _, _ = self.get("/live/main_stream.m3u8")
        self.assertEqual(status, 502)
        self.up = FakeMediaMtx()  # tearDown 用
        threading.Thread(target=self.up.serve_forever, daemon=True).start()

    def test_many_parallel_clients(self):
        results = []

        def worker():
            results.append(self.get("/live/main_stream.m3u8")[0])
        ts = [threading.Thread(target=worker) for _ in range(20)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count(200), 20)


class StreamerStateTests(unittest.TestCase):
    def test_initial_state(self):
        s = engine.Streamer()
        snap = s.snapshot()
        self.assertEqual(snap["phase"], "idle")
        self.assertEqual(snap["urls"], {})
        json.dumps(snap)  # JSON にできること

    def test_stop_when_idle_is_noop(self):
        s = engine.Streamer()
        s.stop()
        s.stop()
        self.assertEqual(s.phase, "idle")

    def test_start_fails_cleanly_when_window_missing(self):
        s = engine.Streamer()
        with self.assertRaises(RuntimeError) as cm:
            s.start(engine.Settings(source="window", window_hwnd=0xFFFFFF))
        self.assertIn("ウィンドウ", str(cm.exception))
        self.assertEqual(s.phase, "idle")
        self.assertIn("ウィンドウ", s.snapshot()["error"])

    def test_dismiss_removes_warning(self):
        s = engine.Streamer()
        s.warnings["x"] = "y"
        s.dismiss("x")
        s.dismiss("nope")
        self.assertEqual(s.warnings, {})


class MusicModeTests(unittest.TestCase):
    """音楽モード(曲名 + 波形の映像)。画面の取り込みはせず、軽い映像を作る。"""
    ports = engine.Ports(8554, 8888, 8889)
    LOOP = {"defaultSampleRate": 48000, "maxInputChannels": 2}

    def args(self, audio="loopback:SPK", loop=True, enc="h264_nvenc", **extra):
        s = engine.Settings.from_dict({"source": "music", "audio_device": audio, "preset": "quality", **extra}).effective()
        files = {"title": r"C:\Temp\np.txt", "artist": r"C:\Temp\ar.txt", "cover": r"C:\Temp\cv.png"}
        return engine.build_ffmpeg_args("ffmpeg", s, enc, self.ports, self.LOOP if loop else None, files)

    def test_audio_is_passed_through_without_visualization(self):
        a = self.args(music_visualizer=False)
        g = a[a.index("-filter_complex") + 1]
        self.assertIn("[1:a]aresample=async=1:first_pts=0", g)
        self.assertIn("alimiter=limit=0.891:level_out=0.891", g)    # 音割れの防止(最後)
        self.assertTrue(g.endswith("[a]"))

    def test_source_is_accepted_and_ignores_quality_presets(self):
        s = engine.Settings.from_dict({"source": "music", "preset": "quality", "fps": 60}).effective()
        self.assertEqual(s.source, "music")
        self.assertEqual((s.height, s.fps, s.bitrate_kbps, s.profile), (720, 15, 1200, "main"))

    def test_no_screen_capture_in_music_mode(self):
        joined = " ".join(self.args())
        self.assertNotIn("ddagrab", joined)
        self.assertNotIn("gdigrab", joined)
        self.assertIn("color=c=0x0f0f12:s=1280x720:r=15", joined)

    def test_graph_draws_title_cover_and_no_waveform(self):
        a = self.args(music_visualizer=False, music_blur_bg=False, music_progress=False)
        g = a[a.index("-filter_complex") + 1]
        self.assertNotIn("showwaves", g)                # ビジュアライザー無効時は波形を出さない
        self.assertNotIn("asplit", g)
        self.assertIn("reload=1", g)                  # 曲名のファイルを、毎フレーム読み直す
        self.assertIn("expansion=none", g)            # 曲名の % などを展開しない
        self.assertIn("C\\\\:/Temp/np.txt", g)        # ドライブ名の : はエスケープされる
        self.assertIn("C\\\\:/Temp/ar.txt", g)        # アーティスト名のファイルも、毎フレーム読み直す
        self.assertIn("[2:v]scale=312:312", g)         # ジャケット(入力 2 = 音声の次)を cover_layout に収める
        self.assertIn("overlay=484:28", g)

    def test_cover_image_is_read_repeatedly_so_it_can_be_replaced(self):
        a = self.args()
        i = a.index("image2")
        # 画像を 1 秒ごとに読み直す入力(-loop 1)。ファイルを差し替えれば、曲が変わったときに反映される
        self.assertEqual(a[i - 1], "-f")
        self.assertEqual(a[i + 1:i + 5], ["-loop", "1", "-framerate", "15"])   # 背景と同じ fps(1fps だと実時間で流れない)
        self.assertEqual(a[i - 2], "-re")
        self.assertEqual(a[a.index(r"C:\Temp\cv.png") - 1], "-i")

    def test_cover_input_index_follows_audio_presence(self):
        with_audio = self.args()
        self.assertIn("[2:v]", with_audio[with_audio.index("-filter_complex") + 1])
        no_audio = self.args(audio="", loop=False)
        g = no_audio[no_audio.index("-filter_complex") + 1]
        self.assertIn("[1:v]", g)
        self.assertIn("scale=284:284", g)
        self.assertNotIn("showwaves", g)

    def test_both_outputs_are_mapped_and_audio_is_not_filtered_twice(self):
        a = self.args()
        self.assertEqual(a[a.index("-map") + 1], "[v]")
        self.assertIn("[a]", a)
        self.assertNotIn("-vf", a)
        self.assertNotIn("-af", a)                    # aresample は graph の中で済ませている
        self.assertEqual(a[a.index("-b:a") + 1], "192k")

    def test_without_audio_only_the_title_is_drawn(self):
        a = self.args(audio="", loop=False)
        g = a[a.index("-filter_complex") + 1]
        self.assertNotIn("showwaves", g)
        self.assertEqual(a.count("-map"), 1)
        self.assertNotIn("-c:a", a)

    def test_ff_path_escapes_drive_colon(self):
        self.assertEqual(engine.ff_path(r"C:\Windows\Fonts\YuGothM.ttc"), r"C\\:/Windows/Fonts/YuGothM.ttc")

    def test_truncate_title(self):
        self.assertEqual(engine.truncate_title("YOASOBI - アイドル"), "YOASOBI - アイドル")
        long = engine.truncate_title("あ" * 60)
        self.assertTrue(long.endswith("…"))
        self.assertLessEqual(engine.title_width(long), 46)
        self.assertEqual(engine.truncate_title("a\nb\tc"), "a b c")       # 改行・制御文字は消す
        self.assertEqual(engine.truncate_title("  "), "")

    def test_pick_spotify_track(self):
        pick = engine.pick_spotify_track
        self.assertEqual(pick([("YOASOBI - アイドル", "Spotify.exe")]), (True, "YOASOBI - アイドル"))
        self.assertEqual(pick([("Spotify Premium", "Spotify.exe")]), (True, ""))        # 一時停止中・未再生
        self.assertEqual(pick([("Spotify Free", "spotify.exe")]), (True, ""))
        self.assertEqual(pick([("GDI+ Window (Spotify.exe)", "Spotify.exe")]), (True, ""))
        self.assertEqual(pick([("Chrome - 何か", "chrome.exe")]), (False, ""))           # 他のアプリは無視
        self.assertEqual(pick([]), (False, ""))
        # ヘルパーのウィンドウが先にあっても、曲名のウィンドウを見つける
        self.assertEqual(pick([("Default IME", "Spotify.exe"), ("Aimer - 茜さす", "Spotify.exe")]), (True, "Aimer - 茜さす"))

    def test_win32_enumeration_does_not_crash_and_filters_by_exe(self):
        wins = engine._list_windows_with_exe("explorer.exe")
        self.assertTrue(all(exe.lower() == "explorer.exe" for _, exe in wins))
        self.assertEqual(engine._list_windows_with_exe("definitely-not-running.exe"), [])
        self.assertEqual(engine.pick_spotify_track(engine._list_windows_with_exe("definitely-not-running.exe")), (False, ""))

    def _streamer_in(self, d):
        s = engine.Streamer()
        s._music_file = Path(d) / "nowplaying.txt"
        s._artist_file = Path(d) / "nowplaying_artist.txt"
        s._cover_file = Path(d) / "nowplaying_cover.png"
        return s

    def test_title_and_artist_files_are_replaced_atomically_and_truncated(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            s = self._streamer_in(d)
            s._write_music_text("茜さす", "Aimer")
            self.assertEqual(s._music_file.read_text(encoding="utf-8"), "茜さす")
            self.assertEqual(s._artist_file.read_text(encoding="utf-8"), "Aimer")
            s._write_music_text("", "")
            self.assertEqual(s._music_file.read_text(encoding="utf-8"), " ")      # 空だと drawtext が困るので、空白 1 つ
            self.assertEqual(s._artist_file.read_text(encoding="utf-8"), " ")
            s._write_music_text("あ" * 80, "x" * 200)
            self.assertTrue(s._music_file.read_text(encoding="utf-8").endswith("…"))
            self.assertTrue(s._artist_file.read_text(encoding="utf-8").endswith("…"))
            self.assertFalse(s._music_file.with_suffix(".tmp").exists())

    def test_placeholder_png_is_a_valid_png(self):
        png = engine.make_placeholder_png(300)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        import struct
        w, h = struct.unpack(">II", png[16:24])
        self.assertEqual((w, h), (300, 300))
        ff = engine.find_ffmpeg()
        if ff:   # 実際にデコードできること
            import subprocess, tempfile
            with tempfile.TemporaryDirectory() as d:
                f = Path(d) / "p.png"
                f.write_bytes(png)
                r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-i", str(f), "-f", "null", "-"], capture_output=True)
                self.assertEqual(r.returncode, 0, r.stderr.decode(errors="replace"))

    def test_install_cover_uses_given_image_or_a_placeholder(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            s = self._streamer_in(d)
            s._install_cover(None)
            placeholder = s._cover_file.read_bytes()
            self.assertEqual(placeholder, engine.make_placeholder_png())
            self.assertFalse(s.cover_ok)
            src = Path(d) / "cover_new.png"
            src.write_bytes(engine.make_placeholder_png(64, (200, 10, 10)))
            s._install_cover(src)
            # 元の画像(64x64)は、どの曲でも同じ大きさ・形式(640x640 の RGBA)にそろえて使う
            self.assertEqual(struct.unpack(">II", s._cover_file.read_bytes()[16:24]), (engine.COVER_SIZE, engine.COVER_SIZE))
            self.assertTrue(s.cover_ok)
            s._install_cover(Path(d) / "missing.png")                 # 読めないときは無地に戻る
            self.assertEqual(s._cover_file.read_bytes(), placeholder)
            self.assertFalse(s.cover_ok)

    def test_media_watcher_parses_lines_and_reports_staleness(self):
        import io
        w = engine.MediaWatcher(Path("."))

        class P:
            stdout = io.StringIO('garbage\n{"found": true, "title": "ユメマカセ", "artist": "SOIL", "status": "Paused", "cover_key": "k"}\n{bad json\n')
        w._read(P())
        info = w.latest()
        self.assertEqual((info["title"], info["status"]), ("ユメマカセ", "Paused"))
        w._at = engine.time.time() - 30                               # 監視が止まって古くなったら、使わない
        self.assertIsNone(w.latest())

    def test_media_watcher_without_script_does_not_crash(self):
        w = engine.MediaWatcher(Path("."))
        orig = engine.paths.resource_dir
        engine.paths.resource_dir = lambda: Path("Z:/definitely/missing")
        try:
            self.assertFalse(w.start())
            self.assertIsNone(w.latest())
            w.stop()
        finally:
            engine.paths.resource_dir = orig

    def test_music_loop_prefers_windows_media_info_and_installs_cover(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            s = self._streamer_in(d)
            s.phase = "live"

            class FakeWatcher:
                cover_path = Path(d) / "cover_new.png"

                def latest(self, max_age=5.0):
                    return {"found": True, "title": "茜さす", "artist": "Aimer", "status": "Paused", "cover_key": "k1"}
            FakeWatcher.cover_path.write_bytes(engine.make_placeholder_png(64, (10, 200, 10)))
            s._media_watcher = FakeWatcher()
            real_sleep = engine.time.sleep
            engine.time.sleep = lambda x: real_sleep(0.01)
            try:
                t = threading.Thread(target=s._music_loop, args=(s._gen,), daemon=True)
                t.start()
                for _ in range(100):
                    if s.cover_ok and s._artist_file.exists():
                        break
                    real_sleep(0.02)
                self.assertEqual((s.now_title, s.now_artist, s.now_status), ("茜さす", "Aimer", "Paused"))
                self.assertEqual(s.now_playing, "Aimer - 茜さす")
                self.assertTrue(s.cover_ok)
                self.assertEqual(struct.unpack(">II", s._cover_file.read_bytes()[16:24]), (engine.COVER_SIZE, engine.COVER_SIZE))
                self.assertEqual(s._music_file.read_text(encoding="utf-8"), "茜さす")
                self.assertEqual(s._artist_file.read_text(encoding="utf-8"), "Aimer")
                s._gen += 1
                t.join(2)
                self.assertFalse(t.is_alive())
            finally:
                engine.time.sleep = real_sleep

    def test_music_loop_publishes_track_and_stops_with_generation(self):
        import tempfile
        orig = engine.current_track
        tracks = iter([(True, "A - 1"), (True, "B - 2")] + [(True, "B - 2")] * 50)
        engine.current_track = lambda: next(tracks)
        try:
            s = engine.Streamer()
            s.phase = "live"
            with tempfile.TemporaryDirectory() as d:
                s._music_file = Path(d) / "nowplaying.txt"
                s._artist_file = Path(d) / "nowplaying_artist.txt"
                s._cover_file = Path(d) / "nowplaying_cover.png"
                real_sleep = engine.time.sleep
                engine.time.sleep = lambda x: real_sleep(0.01)
                try:
                    t = threading.Thread(target=s._music_loop, args=(s._gen,), daemon=True)
                    t.start()
                    def published() -> bool:              # 曲名を出してから、ファイルに書くまでの、わずかな間に見に行かない
                        try:
                            return s.now_playing == "B - 2" and s._music_file.read_text(encoding="utf-8") == "B - 2"
                        except OSError:
                            return False
                    for _ in range(100):
                        if published():
                            break
                        real_sleep(0.02)
                    self.assertEqual(s.now_playing, "B - 2")
                    self.assertEqual(s._music_file.read_text(encoding="utf-8"), "B - 2")
                    self.assertTrue(s.spotify_found)
                    s._gen += 1                                   # 配信が終わった → ループも終わる
                    t.join(2)
                    self.assertFalse(t.is_alive())
                finally:
                    engine.time.sleep = real_sleep
        finally:
            engine.current_track = orig

    def test_set_music_look_reaches_settings_and_canvas(self):
        st = engine.Streamer()
        st.settings = engine.Settings(source="music")
        seen = []
        st._music_canvas = type("MC", (), {"set_look": lambda self, **kw: seen.append(kw)})()
        st.set_music_look(lyric_style="side", music_progress=False, source="monitor")
        self.assertEqual((st.settings.lyric_style, st.settings.music_progress, st.settings.source), ("side", False, "music"))
        self.assertEqual(seen, [{"lyric_style": "side", "show_progress": False}])
        st._music_canvas = None
        st.set_music_look(music_blur_bg=False)                 # 音楽モード以外の配信でも、設定だけは変わる
        self.assertFalse(st.settings.music_blur_bg)

    def test_snapshot_has_music_state(self):
        snap = engine.Streamer().snapshot()
        self.assertEqual(snap["music"], {"track": "", "spotify": False, "title": "", "artist": "", "status": "", "cover": False,
                                         "app": "", "lyrics": "idle", "lyric": "", "lyric_offset": 0.0})

    def test_explain_font_failure(self):
        s = engine.Settings(source="music")
        self.assertIn("文字", engine.explain_ffmpeg_failure(["Cannot load font: drawtext fontfile"], s))


class LyricsTests(unittest.TestCase):
    """歌詞: LRC の解析、再生位置の推定、LRCLIB の検索(手元の模擬サーバー)、曲が変わったときの扱い。"""

    def test_parse_lrc(self):
        got = engine.parse_lrc("[ar:Artist]\n[ti:Title]\n[00:12.50] 1行目\n[00:20.00][01:05.5] くりかえし\n[00:30:10]  コロン形式\nただの行\n")
        self.assertEqual(got, [(12.5, "1行目"), (20.0, "くりかえし"), (30.1, "コロン形式"), (65.5, "くりかえし")])
        self.assertEqual(engine.parse_lrc(""), [])
        self.assertEqual(engine.parse_lrc(None), [])
        self.assertEqual(engine.parse_lrc("[00:05.00]"), [(5.0, "")])               # 間奏(空の行)

    def test_lyric_at(self):
        lines = [(10.0, "A"), (20.0, "B"), (30.0, "C")]
        self.assertEqual(engine.lyric_at(lines, 5), ("", "A"))                     # 歌い出し前
        self.assertEqual(engine.lyric_at(lines, 10.0), ("A", "B"))
        self.assertEqual(engine.lyric_at(lines, 19.9), ("B", "C"))                 # 0.2 秒早く切り替わる
        self.assertEqual(engine.lyric_at(lines, 99), ("C", ""))                    # 最後の行
        self.assertEqual(engine.lyric_at([], 5), ("", ""))

    def test_estimate_position(self):
        base = 1_700_000_100.0
        info = {"pos": 182.4, "upd": base, "status": "Playing", "end": 217.3}
        self.assertAlmostEqual(engine.estimate_position(info, base + 3.8), 186.2)
        self.assertEqual(engine.estimate_position({**info, "status": "Paused"}, base + 3.8), 182.4)   # 止まっているときは進めない
        self.assertEqual(engine.estimate_position(info, base + 900.0), 217.3)                          # 曲の長さを超えない
        self.assertAlmostEqual(engine.estimate_position(info, base - 10.0), 182.4)                     # 時計がずれても戻さない
        self.assertAlmostEqual(engine.estimate_position({**info, "upd": 0.0}, base + 3.8), 182.4)      # MinValue/未設定 upd では外挿しない
        self.assertIsNone(engine.estimate_position({"status": "Playing"}, 1.0))

    def test_title_variants(self):
        self.assertEqual(engine.title_variants("ユメマカセ feat. Yojiro Noda"), ["ユメマカセ feat. Yojiro Noda", "ユメマカセ"])
        self.assertEqual(engine.title_variants("Song (Remastered 2011)")[-1], "Song")
        self.assertEqual(engine.title_variants("Song - 2011 Remaster")[-1], "Song")
        self.assertEqual(engine.title_variants("Plain"), ["Plain"])
        self.assertEqual(engine.title_variants("娑婆堕罵 -Shabadaba-")[-1], "娑婆堕罵")        # 日本の曲の副題
        self.assertEqual(engine.title_variants("曲名 〜副題〜")[-1], "曲名")

    # ---- LRCLIB の模擬サーバー ----
    def serve(self, routes):
        from urllib.parse import urlparse, parse_qs
        calls = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                calls.append((u.path, q))
                body = routes(u.path, q)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return f"http://127.0.0.1:{srv.server_address[1]}", calls

    def test_lookup_exact_match(self):
        base, calls = self.serve(lambda p, q: {"syncedLyrics": "[00:01.00] a\n[00:03.00] b"} if p == "/api/get" else None)
        res = engine.lrclib_lookup("A", "T", "Al", 200.4, base=base)
        self.assertTrue(res.synced)
        self.assertEqual(res.lines, [(1.0, "a"), (3.0, "b")])
        self.assertEqual(calls[0][1], {"artist_name": "A", "track_name": "T", "album_name": "Al", "duration": "200"})

    def test_lookup_retries_with_cleaned_title_and_unicode(self):
        base, calls = self.serve(lambda p, q: {"syncedLyrics": "[00:01.00] こんにちは"} if (p == "/api/get" and q["track_name"] == "ユメマカセ") else None)
        res = engine.lrclib_lookup("SOIL", "ユメマカセ feat. Yojiro Noda", "DAPPER", 217, base=base)
        self.assertEqual(res.lines[0][1], "こんにちは")
        self.assertEqual([c[1]["track_name"] for c in calls], ["ユメマカセ feat. Yojiro Noda", "ユメマカセ"])

    def test_lookup_search_fallback_picks_closest_duration(self):
        items = [{"duration": 250, "syncedLyrics": "[00:01.00] far"}, {"duration": 201, "syncedLyrics": "[00:01.00] near"},
                 {"duration": 200, "plainLyrics": "plain only"}]
        base, _ = self.serve(lambda p, q: items if p == "/api/search" else None)
        res = engine.lrclib_lookup("A", "T", "", 200, base=base)
        self.assertEqual(res.lines, [(1.0, "near")])

    def test_lookup_search_ignores_other_versions_by_duration(self):
        base, _ = self.serve(lambda p, q: [{"duration": 300, "syncedLyrics": "[00:01.00] other version"}] if p == "/api/search" else None)
        self.assertIsNone(engine.lrclib_lookup("A", "T", "", 200, base=base))

    def test_lookup_plain_only_is_reported_as_unsynced(self):
        base, _ = self.serve(lambda p, q: {"plainLyrics": "line1\nline2"} if p == "/api/get" else None)
        res = engine.lrclib_lookup("A", "T", "", 200, base=base)
        self.assertFalse(res.synced)
        self.assertEqual([x[1] for x in res.lines], ["line1", "line2"])

    def test_lookup_instrumental_and_missing(self):
        base, _ = self.serve(lambda p, q: {"instrumental": True, "syncedLyrics": "[00:01.00] x"} if p == "/api/get" else None)
        self.assertIsNone(engine.lrclib_lookup("A", "T", "", 200, base=base))

    def test_lookup_title_only_finds_romanized_artist(self):
        # Spotify は「藤井 風」、データベースは「Fujii Kaze」。曲名と長さで見つける(インストゥルメンタル・別の長さの版は使わない)
        items = [{"artistName": "Fujii Kaze", "trackName": "旅路 (Instrumental)", "duration": 277, "instrumental": True, "syncedLyrics": "[00:01.00] no"},
                 {"artistName": "Fujii Kaze", "trackName": "旅路", "duration": 91, "syncedLyrics": "[00:01.00] short"},
                 {"artistName": "Fujii Kaze", "trackName": "旅路", "duration": 277.4, "syncedLyrics": "[00:01.00] a"}]
        base, calls = self.serve(lambda p, q: (items if "q" in q else []) if p == "/api/search" else None)
        self.assertEqual(engine.lrclib_lookup("藤井 風", "旅路", "", 277, base=base).lines, [(1.0, "a")])
        self.assertEqual(calls[-1][1], {"q": "旅路"})

    def test_lookup_title_only_refuses_unsafe_matches(self):
        cases = [
            ("Radwimps", "Lullaby", [{"artistName": "Britti", "trackName": "Lullaby", "duration": 216}]),                 # 英語のありふれた曲名
            ("SUPER BEAVER", "クライマックス", [{"artistName": "スガシカオ", "trackName": "クライマックス", "duration": 216}]),  # 別の歌手
            ("藤井 風", "旅路", [{"artistName": "Fujii Kaze", "trackName": "旅路", "duration": 218}]),                     # 長さが違う
            ("トンボコープ", "フラッシュバック", [{"artistName": "Band A", "trackName": "フラッシュバック", "duration": 216},
                                              {"artistName": "Band B", "trackName": "フラッシュバック", "duration": 216.5}]),  # どれか分からない
        ]
        for artist, title, items in cases:
            items = [{**i, "syncedLyrics": "[00:01.00] x"} for i in items]
            base, _ = self.serve(lambda p, q, items=items: (items if "q" in q else []) if p == "/api/search" else None)
            self.assertIsNone(engine.lrclib_lookup(artist, title, "", 216, base=base), (artist, title))

    def test_lookup_apple_music_artist_field(self):
        base, calls = self.serve(lambda p, q: {"syncedLyrics": "[00:01.00] a"} if p == "/api/get" else None)
        engine.lrclib_lookup("A — Album", "T", "Album", 200, base=base)
        self.assertEqual(calls[0][1]["artist_name"], "A")         # Apple Music は、歌手名の欄に「歌手 — アルバム」を入れる

    def test_lookup_network_error_raises(self):
        with self.assertRaises(Exception):
            engine.lrclib_lookup("A", "T", "", 200, base="http://127.0.0.1:9", timeout=1)

    def wait_status(self, feed, want, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end and feed.status != want:
            time.sleep(0.01)
        return feed.status

    def test_feed_statuses(self):
        feed = engine.LyricsFeed(fetch=lambda *a: engine.Lyrics([(1.0, "x")], True))
        self.assertEqual(feed.status, "idle")
        feed.request("k1", "A", "T", "", 100)
        self.assertEqual(self.wait_status(feed, "synced"), "synced")
        self.assertIsNone(engine.LyricsFeed(fetch=lambda *a: None).lyrics)
        f2 = engine.LyricsFeed(fetch=lambda *a: None)
        f2.request("k", "A", "T", "", 1)
        self.assertEqual(self.wait_status(f2, "missing"), "missing")
        f3 = engine.LyricsFeed(fetch=lambda *a: engine.Lyrics([(0.0, "x")], False))
        f3.request("k", "A", "T", "", 1)
        self.assertEqual(self.wait_status(f3, "plain"), "plain")

    def test_feed_network_failure_does_not_crash_and_reports_error(self):
        def boom(*a):
            raise OSError("offline")
        feed = engine.LyricsFeed(fetch=boom)
        feed.request("k", "A", "T", "", 1)
        self.assertEqual(self.wait_status(feed, "error"), "error")

    def test_feed_does_not_refetch_same_track_and_ignores_stale_results(self):
        calls = []
        gate = threading.Event()

        def slow(artist, title, album, dur):
            calls.append(title)
            if title == "old":
                gate.wait(2)
            return engine.Lyrics([(1.0, title)], True)
        feed = engine.LyricsFeed(fetch=slow)
        feed.request("k-old", "A", "old", "", 1)
        feed.request("k-old", "A", "old", "", 1)               # 同じ曲: 再検索しない
        feed.request("k-new", "A", "new", "", 1)               # 曲が変わった
        self.assertEqual(self.wait_status(feed, "synced"), "synced")
        gate.set()
        time.sleep(0.1)
        self.assertEqual(feed.lyrics.lines[0][1], "new")       # 遅れて届いた古い曲の歌詞で、上書きされない
        self.assertEqual(sorted(calls), ["new", "old"])

    def test_update_lyrics_writes_current_and_next_lines(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            s = engine.Streamer()
            s._lyric_file, s._lyric2_file = Path(d) / "l1.txt", Path(d) / "l2.txt"
            s.settings = engine.Settings.from_dict({"source": "music"})
            s._lyrics_feed = engine.LyricsFeed(fetch=lambda *a: engine.Lyrics([(0.0, "first"), (10.0, "second"), (20.0, "third")], True))
            info = {"found": True, "title": "T", "artist": "A", "album": "", "app": "x", "pos": 11.0, "upd": engine.time.time(),
                    "status": "Playing", "end": 100.0}
            s._update_lyrics(info, None)
            self.wait_status(s._lyrics_feed, "synced")
            last = s._update_lyrics(info, None)
            self.assertEqual(last, ("second", "third"))
            self.assertEqual(s._lyric_file.read_text(encoding="utf-8"), "second")
            self.assertEqual(s._lyric2_file.read_text(encoding="utf-8"), "third")
            self.assertEqual(s.now_lyric, "second")
            # 一時停止中は進まない
            paused = {**info, "status": "Paused", "pos": 25.0}
            self.assertEqual(s._update_lyrics(paused, last), ("third", ""))

    def test_lyric_nudge_per_song_is_applied_and_remembered(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            s = engine.Streamer()
            s._lyric_file, s._lyric2_file = Path(d) / "l1.txt", Path(d) / "l2.txt"
            s._lyric_offsets_file = Path(d) / "offsets.json"
            s.settings = engine.Settings.from_dict({"source": "music"})
            self.assertFalse(s.control("lyrics_later")[0])                    # 歌詞が出ていないときは、使えない
            s._lyrics_feed = engine.LyricsFeed(fetch=lambda *a: engine.Lyrics([(0.0, "first"), (10.0, "second"), (20.0, "third")], True))
            info = {"found": True, "title": "T", "artist": "A", "album": "", "app": "x", "pos": 9.0, "upd": 0, "status": "Paused", "end": 100.0}
            s.now_title, s.now_artist = "T", "A"
            s._update_lyrics(info, None)
            self.wait_status(s._lyrics_feed, "synced")
            self.assertEqual(s._update_lyrics(info, None), ("first", "second"))
            self.assertTrue(s.control("lyrics_earlier")[0])
            ok, msg = s.control("lyrics_earlier")
            self.assertTrue(ok)
            self.assertIn("1.0 秒早めて", msg)
            self.assertEqual(s._update_lyrics(info, None), ("second", "third"))   # 1 秒早く出る
            other = engine.Streamer()
            other._lyric_offsets_file = s._lyric_offsets_file
            self.assertEqual(other.lyric_offset("A", "T"), -1.0)                # 次に流れたときも、使う
            self.assertEqual(other.lyric_offset("A", "U"), 0.0)                 # ほかの曲には、効かない
            s.control("lyrics_later")
            s.control("lyrics_later")
            self.assertEqual(json.loads(s._lyric_offsets_file.read_text(encoding="utf-8")), {})   # 0 に戻すと、消える
            s._lyric_offsets_file.write_text("{broken", encoding="utf-8")
            broken = engine.Streamer()
            broken._lyric_offsets_file = s._lyric_offsets_file
            self.assertEqual(broken.lyric_offset("A", "T"), 0.0)                # 壊れたファイルは、空とみなす

    def test_update_lyrics_off_clears_lines_and_never_searches(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            s = engine.Streamer()
            s._lyric_file, s._lyric2_file = Path(d) / "l1.txt", Path(d) / "l2.txt"
            s.settings = engine.Settings.from_dict({"source": "music", "lyrics": False})
            called = []
            s._lyrics_feed = engine.LyricsFeed(fetch=lambda *a: called.append(1))
            info = {"found": True, "title": "T", "artist": "A", "pos": 1.0, "upd": 1.0, "status": "Playing"}
            self.assertEqual(s._update_lyrics(info, None), ("", ""))
            time.sleep(0.1)
            self.assertEqual(called, [])                       # オフのときは、曲名などを外部に送らない
            self.assertEqual(s._lyrics_feed.status, "idle")

    def test_filter_has_lyric_lines_only_when_files_are_given(self):
        g = engine.build_music_filter(True, "F.ttc", "t.txt", "a.txt", 2, "l1.txt", "l2.txt")
        self.assertIn("l1.txt", g)
        self.assertIn("l2.txt", g)
        self.assertNotIn("showwaves", g)
        off = engine.build_music_filter(True, "F.ttc", "t.txt", "a.txt", 2)
        self.assertNotIn("l1.txt", off)

    def test_settings_lyrics_flag(self):
        self.assertTrue(engine.Settings().lyrics)
        self.assertFalse(engine.Settings.from_dict({"lyrics": False}).lyrics)
        self.assertTrue(engine.Settings.from_dict({"lyrics": "no"}).lyrics)        # 不正な値は既定値に戻る

    def test_snapshot_reports_lyrics_state(self):
        s = engine.Streamer()
        self.assertEqual(s.snapshot()["music"]["lyrics"], "idle")
        s.settings = engine.Settings.from_dict({"lyrics": False})
        self.assertEqual(s.snapshot()["music"]["lyrics"], "off")


class IsolationTests(unittest.TestCase):
    """複数のアプリ(または開発用のプログラム)が同時に動いても、互いの配信・ファイルに干渉しない。"""

    def test_mediamtx_does_not_let_a_second_publisher_override_the_first(self):
        cfg = engine.mediamtx_config(False, 0.5, engine.Ports())
        self.assertIn("overridePublisher: false", cfg)

    def test_can_bind_detects_a_wildcard_listener(self):
        # 相手が 0.0.0.0 で待ち受けていても、127.0.0.1 の同じポートを「使用中」と判定できる(専有指定)
        srv = socket.socket()
        srv.bind(("0.0.0.0", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            self.assertFalse(engine._can_bind("127.0.0.1", port))
        finally:
            srv.close()

    def test_preferred_ports_can_be_overridden_for_tests(self):
        orig = engine.PREFERRED_PORTS
        try:
            a, b, c = engine._free_port(), engine._free_port(), engine._free_port()
            engine.PREFERRED_PORTS = (a, b, c)
            ports = engine.pick_ports(False)
            self.assertEqual((ports.rtsp, ports.hls, ports.internal), (a, b, c))
        finally:
            engine.PREFERRED_PORTS = orig

    def test_runtime_files_live_in_a_per_process_folder(self):
        import os
        d = engine.paths.instance_dir()
        self.assertEqual(d.name, f"run-{os.getpid()}")
        self.assertEqual(d.parent, engine.paths.runtime_dir())
        st = engine.Streamer()
        for f in (st._music_file, st._artist_file, st._cover_file, st._lyric_file, st._lyric2_file):
            self.assertEqual(f.parent, d)

    def test_mediamtx_start_retries_with_new_ports_when_a_port_is_taken(self):
        mtx = engine.BIN / "mediamtx.exe"
        if not mtx.exists():
            self.skipTest("mediamtx.exe がありません")
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen(5)
        taken = busy.getsockname()[1]
        seq = iter([engine.Ports(taken, engine._free_port(), engine._free_port()),
                    engine.Ports(engine._free_port(), engine._free_port(), engine._free_port())])
        orig = engine.pick_ports
        engine.pick_ports = lambda lan, preferred=None: next(seq)
        st = engine.Streamer()
        try:
            st._start_mediamtx(engine.Settings(), mtx)
            self.assertNotEqual(st.ports.rtsp, taken)             # 1 回目は、使用中のポートに当たり、選び直した
            self.assertTrue(st._procs["mediamtx"].poll() is None)  # 自分の配信サーバーが、実際に動いている
        finally:
            engine.pick_ports = orig
            st._teardown()
            busy.close()


class AppAudioTests(unittest.TestCase):
    """特定のアプリ(Spotify など)の音だけを取り込む。"""

    def _resolve(self, **kw):
        st = engine.Streamer()
        return st, st._resolve_audio(engine.Settings(**kw), "ffmpeg")

    def test_music_mode_auto_captures_only_spotify(self):
        orig = engine.app_audio_supported
        engine.app_audio_supported = lambda: True
        try:
            st, (s, info) = self._resolve(source="music", audio_device=engine.AUTO_AUDIO)
        finally:
            engine.app_audio_supported = orig
        self.assertEqual(s.audio_device, "app:Spotify.exe")
        self.assertEqual(info["app"], "Spotify.exe")
        self.assertEqual((st.audio_mode, st.audio_device), ("app", "Spotify の音だけ"))

    def test_explicit_app_is_used_for_any_source(self):
        orig = engine.app_audio_supported
        engine.app_audio_supported = lambda: True
        try:
            st, (s, info) = self._resolve(source="monitor", audio_device="app:chrome.exe")
        finally:
            engine.app_audio_supported = orig
        self.assertEqual(info["app"], "chrome.exe")
        self.assertEqual(st.audio_device, "Chrome の音だけ")

    def test_falls_back_to_whole_pc_audio_when_unsupported(self):
        orig, det = engine.app_audio_supported, engine.detect_audio
        engine.app_audio_supported = lambda: False
        engine.detect_audio = lambda ff: ("", {})
        try:
            st, (s, info) = self._resolve(source="monitor", audio_device="app:Spotify.exe")
        finally:
            engine.app_audio_supported, engine.detect_audio = orig, det
        self.assertNotIn("app", info)                        # アプリ指定は、使わない
        self.assertTrue(info.get("silence"))                 # 取り込める出力デバイスもないので、無音のトラックで続ける
        self.assertIn("audio", st.warnings)

    def test_ffmpeg_reads_the_app_audio_as_48k_stereo_pipe(self):
        info = {"app": "Spotify.exe", "defaultSampleRate": 48000, "maxInputChannels": 2}
        a = engine.build_ffmpeg_args("ffmpeg", engine.Settings(source="music", audio_device="app:Spotify.exe"),
                                     "libx264", engine.Ports(), info,
                                     {"title": "t", "artist": "a", "cover": "c", "lyric": "", "lyric2": ""})
        i = a.index("pipe:0")
        j = a.index("s16le")
        self.assertEqual(a[j - 1:j + 5], ["-f", "s16le", "-ar", "48000", "-ac", "2"])
        self.assertLess(j, i)

    def test_helper_waits_quietly_when_the_app_is_not_running_and_feeds_silence(self):
        if not engine.proccap_path():
            self.skipTest("proccap.exe がありません")
        import io
        out = io.BytesIO()

        class Sink:
            def write(self, b): out.write(b)
            def flush(self): pass
            def close(self): pass
        f = engine.ProcessFeeder({"app": "no-such-app-xyz.exe"}, Sink())
        f.start()
        try:
            time.sleep(1.2)
            self.assertEqual(f.state, "waiting")
        finally:
            f.stop()
        data = out.getvalue()
        self.assertGreater(len(data), 48000 * 4 * 0.5)       # 待っている間も、無音を流して、映像との同期を止めない
        self.assertFalse(any(data))
        self.assertIsNone(f._proc)


class WindowAppAudioTests(unittest.TestCase):
    """ウィンドウの配信では、「自動」で、そのウィンドウのアプリの音だけを取り込む。画面の配信では、アプリを選べる。"""

    def setUp(self):
        self._orig = (engine.app_audio_supported, engine.window_process, engine.list_windows, engine.detect_audio)
        engine.app_audio_supported = lambda: True

    def tearDown(self):
        engine.app_audio_supported, engine.window_process, engine.list_windows, engine.detect_audio = self._orig

    def test_window_auto_captures_the_windows_app_by_pid(self):
        engine.window_process = lambda hwnd: (4321, "Game.exe")
        st = engine.Streamer()
        s, info = st._resolve_audio(engine.Settings(source="window", window_hwnd=77, window_follow=False, audio_device=engine.AUTO_AUDIO), "ffmpeg")
        self.assertEqual(info["app"], "Game.exe")
        self.assertEqual(info["pid"], 4321)
        self.assertEqual(s.audio_device, "app:Game.exe")
        self.assertEqual((st.audio_mode, st.audio_device), ("app", "Game の音だけ"))

    def test_window_of_a_host_process_falls_back_to_the_mixer_not_whole_pc_audio(self):
        engine.window_process = lambda hwnd: (10, "ApplicationFrameHost.exe")
        engine.detect_audio = lambda ff: self.fail("PC 全体の音(通話・通知音も入る)には、しない")
        st = engine.Streamer()
        s, info = st._resolve_audio(engine.Settings(source="window", window_hwnd=77, window_follow=False, audio_device=engine.AUTO_AUDIO), "ffmpeg")
        self.assertNotIn("app", info)
        self.assertTrue(info["mix"])                          # 既定でミュートの一覧が効くミキサーにする
        self.assertEqual(s.audio_device, engine.MIX_AUDIO)
        self.assertIn("audio", st.warnings)

    def test_monitor_auto_mixes_the_apps_individually(self):
        st = engine.Streamer()
        s, info = st._resolve_audio(engine.Settings(source="monitor", audio_device=engine.AUTO_AUDIO,
                                                    mix={"discord.exe": {"vol": 40, "mute": False}}), "ffmpeg")
        self.assertTrue(info["mix"])
        self.assertEqual(info["fmt"], "s32le")
        self.assertEqual(info["gains"], {"discord.exe": {"vol": 40, "mute": False}})
        self.assertEqual((st.audio_mode, s.audio_device), ("mix", engine.MIX_AUDIO))

    def test_monitor_auto_falls_back_when_per_app_capture_is_unsupported(self):
        engine.app_audio_supported = lambda: False
        engine.detect_audio = lambda ff: ("", {})
        st = engine.Streamer()
        s, info = st._resolve_audio(engine.Settings(source="monitor", audio_device=engine.AUTO_AUDIO), "ffmpeg")
        self.assertFalse(info.get("mix"))

    def test_explicit_app_works_for_the_monitor(self):
        st = engine.Streamer()
        s, info = st._resolve_audio(engine.Settings(source="monitor", audio_device="app:Discord.exe"), "ffmpeg")
        self.assertEqual(info["app"], "Discord.exe")
        self.assertNotIn("pid", info)
        self.assertEqual(st.audio_device, "Discord の音だけ")

    def test_app_list_has_spotify_first_hides_system_apps_and_keeps_the_selection(self):
        engine.list_windows = lambda *a, **k: [(1, "a"), (2, "b"), (3, "c"), (4, "d")]
        engine.window_process = lambda h: {1: (1, "chrome.exe"), 2: (2, "explorer.exe"), 3: (3, "Game.exe"), 4: (4, "VRChatScreenShare.exe")}[h]
        apps = engine.list_audio_apps("app:Gone.exe")
        ids = [i for i, _ in apps]
        self.assertEqual(ids[0], "app:Spotify.exe")
        self.assertIn("app:chrome.exe", ids)
        self.assertIn("app:Game.exe", ids)
        self.assertIn("app:Gone.exe", ids)                      # 起動していなくても、選んだものは残る
        self.assertNotIn("app:explorer.exe", ids)
        self.assertNotIn("app:VRChatScreenShare.exe", ids)      # このアプリ自身は出さない
        self.assertEqual(dict(apps)["app:chrome.exe"], "Chrome の音だけ")

    def test_process_feeder_targets_the_pid_when_given(self):
        calls = []

        class FakePopen:
            def __init__(self, args, **kw):
                calls.append(args)
                import io
                self.stdout, self.stderr = io.BytesIO(b""), io.BytesIO(b"")
                self.stdin = None

            def wait(self):
                return 0

            def poll(self):
                return 0

            def kill(self):
                pass
        orig = engine.subprocess.Popen
        engine.subprocess.Popen = FakePopen
        try:
            f = engine.ProcessFeeder({"app": "Game.exe", "pid": 4321}, type("S", (), {"write": lambda s, b: None, "flush": lambda s: None, "close": lambda s: None})())
            f._spawn()
            g = engine.ProcessFeeder({"app": "Game.exe"}, f.out)
            g._spawn()
        finally:
            engine.subprocess.Popen = orig
        self.assertEqual(calls[0][1:], ["--pid", "4321"])
        self.assertEqual(calls[1][1:], ["--exe", "Game.exe"])


class ProcessFeederResilienceTests(unittest.TestCase):
    """音声の取り込み(proccap)が、途中で落ちても、配信が無音のまま戻らない状態にならない。"""

    class _Sink:
        def __init__(self):
            self.data = bytearray()

        def write(self, b):
            self.data += b

        def flush(self):
            pass

        def close(self):
            pass

    def test_pcm_stays_aligned_to_whole_frames_even_when_reads_split_a_frame(self):
        import io
        f = engine.ProcessFeeder({"app": "x.exe"}, self._Sink())

        class P:
            stdout = io.BytesIO(bytes(range(256)) * 40)     # 10240 バイト
        # 4096 バイトごとの読み取りでは、きれいに割れるので、あえて半端な大きさで返す入力にする
        chunks = [3, 5, 4093, 7, 1000, 4096, 5000]
        data = bytes(range(256)) * 40

        class Odd:
            def __init__(self):
                self.pos, self.i = 0, 0

            def read(self, n):
                if self.pos >= len(data):
                    return b""
                size = chunks[self.i % len(chunks)]
                self.i += 1
                out = data[self.pos:self.pos + size]
                self.pos += len(out)
                return out
        P.stdout = Odd()
        f._read_pcm(P())
        got = bytes(f._buf)                                  # 32bit に変換されて入る(16bit の 2 倍の長さ)
        self.assertEqual(len(got) % 8, 0)
        n16 = len(got) // 2
        self.assertEqual(got, engine.s16_to_s32(data[:n16]))     # 欠けも、ずれもない
        self.assertGreaterEqual(n16, len(data) - 3)

    def test_helper_is_restarted_after_it_dies(self):
        if not engine.proccap_path():
            self.skipTest("proccap.exe がありません")
        f = engine.ProcessFeeder({"app": "no-such-app-xyz.exe"}, self._Sink())
        f.start()
        try:
            first = f._proc
            self.assertTrue(wait_until(lambda: f.state == "waiting", 5))
            first.kill()
            self.assertTrue(wait_until(lambda: f._proc is not None and f._proc is not first and f._proc.poll() is None, 8))
            self.assertTrue(wait_until(lambda: f.state == "waiting", 5))
        finally:
            f.stop()
        self.assertIsNone(f._proc)
        time.sleep(0.5)
        self.assertIsNotNone(first.poll())

    def test_stop_does_not_restart_the_helper(self):
        if not engine.proccap_path():
            self.skipTest("proccap.exe がありません")
        f = engine.ProcessFeeder({"app": "no-such-app-xyz.exe"}, self._Sink())
        f.start()
        p = f._proc
        f.stop()
        time.sleep(1.5)
        self.assertIsNotNone(p.poll())
        self.assertIsNone(f._proc)


def wait_until(cond, timeout, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


class PlaylistTrimTests(unittest.TestCase):
    """見る人に見せる再生リストを、新しい数個に短くする(遅延を小さくする)。"""

    @staticmethod
    def playlist(n=5, first=14, extra_header="", tail=""):
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-ALLOW-CACHE:NO", "#EXT-X-TARGETDURATION:1", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
        if extra_header:
            lines.append(extra_header)
        for i in range(n):
            lines += [f"#EXT-X-PROGRAM-DATE-TIME:2026-11-29T04:33:{23 + i // 2:02d}.{(i % 2) * 5}00+09:00", "#EXTINF:0.50000,", f"seg{first + i}.ts"]
        return "\n".join(lines + ([tail] if tail else [])) + "\n"

    def test_keeps_only_the_newest_segments_and_advances_the_media_sequence(self):
        out = engine.trim_playlist(self.playlist(5, 14), 4)
        self.assertEqual([l for l in out.splitlines() if l.endswith(".ts")], ["seg15.ts", "seg16.ts", "seg17.ts", "seg18.ts"])
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:15", out)
        self.assertNotIn("seg14.ts", out)
        self.assertEqual(out.count("#EXTINF"), 4)
        self.assertEqual(out.count("#EXT-X-PROGRAM-DATE-TIME"), 4)         # 各セグメントの時刻は、そのセグメントについたまま

    def test_each_segment_keeps_its_own_program_date_time(self):
        out = engine.trim_playlist(self.playlist(5, 14), 4).splitlines()
        i = out.index("seg15.ts")
        self.assertTrue(out[i - 2].startswith("#EXT-X-PROGRAM-DATE-TIME"))
        self.assertTrue(out[i - 1].startswith("#EXTINF"))

    def test_short_playlists_and_other_inputs_are_returned_unchanged(self):
        short = self.playlist(4)
        self.assertEqual(engine.trim_playlist(short, 4), short)
        master = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmain_stream.m3u8\n"
        self.assertEqual(engine.trim_playlist(master, 4), master)
        self.assertEqual(engine.trim_playlist("", 4), "")
        self.assertEqual(engine.trim_playlist(self.playlist(6), 0), self.playlist(6))       # 0 = 無効
        self.assertEqual(engine.trim_playlist(self.playlist(6), 2), self.playlist(6))       # 2 個以下は、途切れやすいので、しない

    def test_endlist_and_header_tags_survive(self):
        out = engine.trim_playlist(self.playlist(6, 3, tail="#EXT-X-ENDLIST"), 4)
        self.assertTrue(out.rstrip().endswith("#EXT-X-ENDLIST"))
        self.assertIn("#EXT-X-TARGETDURATION:1", out)
        self.assertIn("#EXT-X-ALLOW-CACHE:NO", out)

    def test_discontinuity_sequence_is_advanced_for_dropped_discontinuities(self):
        pl = ("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:10\n#EXT-X-DISCONTINUITY-SEQUENCE:2\n"
              "#EXT-X-DISCONTINUITY\n#EXTINF:0.5,\na10.ts\n#EXTINF:0.5,\na11.ts\n#EXTINF:0.5,\na12.ts\n#EXTINF:0.5,\na13.ts\n#EXTINF:0.5,\na14.ts\n")
        out = engine.trim_playlist(pl, 4)
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:3", out)
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:11", out)

    def test_corrupt_sequence_number_returns_the_original(self):
        pl = self.playlist(6).replace("#EXT-X-MEDIA-SEQUENCE:14", "#EXT-X-MEDIA-SEQUENCE:abc")
        self.assertEqual(engine.trim_playlist(pl, 4), pl)

    def test_proxy_trims_media_playlists_but_not_master_or_segments(self):
        up = FakeMediaMtx()
        threading.Thread(target=up.serve_forever, daemon=True).start()
        port = engine._free_port()
        proxy = engine.HlsProxy("127.0.0.1", port, up.server_address[1], keep_segments=4)
        try:
            def get(path):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request("GET", path)
                r = c.getresponse()
                return r.status, r.read()
            st, master = get("/live/index.m3u8")
            self.assertEqual(st, 200)
            self.assertTrue(master.startswith(b"#EXTM3U"))
            st, seg = get("/live/seg1.ts")
            self.assertEqual((st, len(seg)), (200, 188))
        finally:
            proxy.close()
            up.shutdown()
            up.server_close()


class WindowCaptureTests(unittest.TestCase):
    """ウィンドウ配信: Windows Graphics Capture + 一定の間隔での送り直し(GPU で描かれるウィンドウが黒くならない)。"""

    def test_output_size_is_even_keeps_aspect_and_caps_the_height(self):
        self.assertEqual(engine.window_output_size(2560, 1392, 1080), (1986, 1080))
        self.assertEqual(engine.window_output_size(640, 360, 1080), (640, 360))
        w, h = engine.window_output_size(801, 451, 0)
        self.assertEqual((w % 2, h % 2), (0, 0))

    def test_stream_reads_the_relayed_frames_over_tcp(self):
        s = engine.Settings(source="window", window_hwnd=5, audio_device="").effective()
        a = engine.build_ffmpeg_args("ffmpeg", s, "libx264", engine.Ports(), None, None, {"port": 5555, "w": 1280, "h": 720})
        self.assertNotIn("gdigrab", a)
        self.assertIn("tcp://127.0.0.1:5555", a)
        self.assertEqual(a[a.index("-video_size") + 1], "1280x720")
        self.assertEqual(a[a.index("-pixel_format") + 1], "yuv420p")

    def test_falls_back_to_the_old_method_when_the_new_one_is_unavailable(self):
        s = engine.Settings(source="window", window_hwnd=5, audio_device="").effective()
        a = engine.build_ffmpeg_args("ffmpeg", s, "libx264", engine.Ports())
        self.assertIn("gdigrab", a)

    def test_capture_command_uses_gfxcapture_and_outputs_every_frame_as_it_comes(self):
        wc = engine.WindowCapture.__new__(engine.WindowCapture)
        wc.ffmpeg, wc.hwnd, wc.fps, wc.in_w, wc.in_h, wc.w, wc.h = "ffmpeg", 77, 30, 2560, 1392, 1986, 1080
        a = wc.capture_args()
        g = a[a.index("-i") + 1]
        self.assertIn("gfxcapture=hwnd=77", g)
        self.assertIn("resize_mode=scale_aspect", g)               # 途中でウィンドウの大きさが変わっても、映像の大きさは変えない
        self.assertIn("width=1986:height=1080", g)                 # 枠に収める縮小は、GPU(gfxcapture)で
        self.assertNotIn("scale=", g.replace("resize_mode=scale_aspect", "").replace("scale_mode=", ""))
        self.assertEqual(a[a.index("-fps_mode") + 1], "passthrough")   # 来たフレームを、そのまま出す(数合わせをしない)
        wc.gpu_scale = False                                          # 元の方式(GPU で始まらなかったとき): CPU で縮める
        g = wc.capture_args()[a.index("-i") + 1]
        self.assertIn("width=2560:height=1392", g)
        self.assertIn("scale=1986:1080", g)

    def test_relay_resends_the_latest_frame_at_a_steady_rate_even_when_the_window_is_static(self):
        wc = engine.WindowCapture.__new__(engine.WindowCapture)
        wc.fps, wc.frame_bytes = 20, 1000
        wc._latest = bytes([7]) * 1000
        wc._lock = threading.Lock()
        wc._stop = threading.Event()
        wc.sent = 0
        wc._srv = socket.socket()
        wc._srv.bind(("127.0.0.1", 0))
        wc._srv.listen(2)
        wc._srv.settimeout(0.5)
        port = wc._srv.getsockname()[1]
        th = threading.Thread(target=wc._serve, daemon=True)
        th.start()
        c = socket.create_connection(("127.0.0.1", port), timeout=3)
        got = b""
        t0 = time.time()
        while time.time() - t0 < 1.0:
            got += c.recv(100000)
        c.close()
        # 2 つ目の接続(ffmpeg の再起動を想定)でも、つながる
        c2 = socket.create_connection(("127.0.0.1", port), timeout=3)
        again = c2.recv(1000)
        c2.close()
        wc._stop.set()
        wc._srv.close()
        th.join(2)
        frames = len(got) // 1000
        self.assertTrue(14 <= frames <= 26, frames)                # 1 秒に約 20 枚(静止していても)
        self.assertTrue(set(got) == {7} and len(again) > 0)

    def test_minimized_or_tiny_window_gives_a_clear_error(self):
        orig = engine.window_client_size
        engine.window_client_size = lambda h: (0, 0)
        try:
            with self.assertRaises(RuntimeError) as cm:
                engine.WindowCapture("ffmpeg", 5, 30, 1080)
        finally:
            engine.window_client_size = orig
        self.assertIn("最小化", str(cm.exception))


class AutoRestartTests(unittest.TestCase):
    """配信の途中で ffmpeg だけが止まったときの、自動再開の条件。"""

    def _streamer(self):
        st = engine.Streamer()
        st.phase = "live"
        st._ffmpeg_ctx = ("ffmpeg", engine.Settings(), "h264_nvenc", None)
        calls = []
        st._kill_ffmpeg = lambda: calls.append("kill")
        st._spawn_ffmpeg = lambda *a: calls.append("spawn") or type("P", (), {"poll": lambda self: None})()
        st._wait_hls_ready = lambda f, timeout=12.0: True
        st._calls = calls
        return st

    def test_restarts_with_the_same_conditions(self):
        orig = engine.time.sleep
        engine.time.sleep = lambda x: None
        try:
            st = self._streamer()
            self.assertTrue(st._try_restart_ffmpeg(st._gen, "エンコードに失敗しました"))
        finally:
            engine.time.sleep = orig
        self.assertEqual(st._calls, ["kill", "spawn"])
        self.assertNotIn("restart", st.warnings)

    def test_gives_up_after_three_restarts_in_five_minutes(self):
        orig = engine.time.sleep
        engine.time.sleep = lambda x: None
        try:
            st = self._streamer()
            results = [st._try_restart_ffmpeg(st._gen, "x") for _ in range(4)]
        finally:
            engine.time.sleep = orig
        self.assertEqual(results, [True, True, True, False])

    def test_old_restarts_are_forgotten_after_five_minutes(self):
        orig = engine.time.sleep
        engine.time.sleep = lambda x: None
        try:
            st = self._streamer()
            st._ff_restart_times = [time.time() - 400, time.time() - 350, time.time() - 301]
            self.assertTrue(st._try_restart_ffmpeg(st._gen, "x"))
        finally:
            engine.time.sleep = orig

    def test_does_not_restart_when_the_source_is_gone_or_nothing_to_restart(self):
        st = self._streamer()
        self.assertFalse(st._try_restart_ffmpeg(st._gen, "選んだウィンドウを取り込めません。ウィンドウが閉じられていないか"))
        self.assertFalse(st._try_restart_ffmpeg(st._gen, "画面を取り込めません"))
        st._ffmpeg_ctx = None
        self.assertFalse(st._try_restart_ffmpeg(st._gen, "x"))
        self.assertEqual(st._calls, [])

    def test_a_restart_that_races_with_stop_leaves_nothing_running(self):
        orig = engine.time.sleep
        engine.time.sleep = lambda x: None
        try:
            st = self._streamer()
            gen = st._gen
            st._gen += 1                      # 再開している間に、止める操作があった
            self.assertTrue(st._try_restart_ffmpeg(gen, "x"))
        finally:
            engine.time.sleep = orig
        self.assertEqual(st._calls[-1], "kill")


class CoverNormalizationTests(unittest.TestCase):
    """曲が変わってジャケットの大きさ・形式が変わっても、ffmpeg のフィルタが作り直されない(音声の時刻が 0 に戻らない)。"""

    @staticmethod
    def _png_info(path):
        d = path.read_bytes()
        w, h = struct.unpack(">II", d[16:24])
        return w, h, d[25]    # 幅, 高さ, 色の形式(6 = RGBA)

    def _make(self, tmp, name, size, pix):
        ff = engine.find_ffmpeg()
        if not ff:
            self.skipTest("ffmpeg がありません")
        out = tmp / name
        subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=orange:s={size}", "-frames:v", "1",
                        "-update", "1", "-pix_fmt", pix, str(out)], check=True, creationflags=engine.CREATE_NO_WINDOW)
        return out

    def test_every_cover_becomes_the_same_size_and_format(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for name, size, pix in (("sq.png", "640x640", "rgb24"), ("small.png", "300x300", "rgb24"),
                                    ("wide.png", "800x450", "rgba"), ("tall.png", "200x500", "pal8")):
                src = self._make(tmp, name, size, pix)
                dst = tmp / ("n_" + name)
                self.assertTrue(engine.normalize_cover(src, dst, engine.find_ffmpeg()), name)
                self.assertEqual(self._png_info(dst), (engine.COVER_SIZE, engine.COVER_SIZE, 6), name)

    def test_placeholder_has_the_same_format_as_a_normalized_cover(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "p.png"
            p.write_bytes(engine.make_placeholder_png())
            self.assertEqual(self._png_info(p), (engine.COVER_SIZE, engine.COVER_SIZE, 6))

    def test_broken_image_falls_back_to_the_placeholder(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.png"
            bad.write_bytes(b"not an image")
            st = engine.Streamer()
            st._cover_file = Path(td) / "cover.png"
            st._install_cover(bad)
            self.assertFalse(st.cover_ok)
            self.assertEqual(self._png_info(st._cover_file), (engine.COVER_SIZE, engine.COVER_SIZE, 6))

    def test_missing_ffmpeg_is_not_fatal(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(engine.normalize_cover(Path(td) / "none.png", Path(td) / "o.png", None))

    def test_cover_input_never_rebuilds_the_filter_graph(self):
        a = engine.build_ffmpeg_args("ffmpeg", engine.Settings(source="music", audio_device=""), "libx264", engine.Ports(), None,
                                     {"title": "t", "artist": "a", "cover": "c.png", "lyric": "", "lyric2": ""})
        i = a.index("c.png")
        self.assertEqual(a[i - 3:i], ["-reinit_filter", "0", "-i"])


class LoadDetectionTests(unittest.TestCase):
    """「PC の負荷が高い」の判定。起動時に遅れても、その後が実時間どおりなら、警告しない(誤検出の再発防止)。"""

    def feed(self, s, points):
        base = engine.time.time() - 100
        s._out_samples.clear()
        for wall, out in points:
            s._out_samples.append((base + wall, out))

    def test_steady_realtime_is_ok(self):
        s = engine.Streamer()
        self.feed(s, [(i * 0.5, i * 0.5) for i in range(40)])
        self.assertAlmostEqual(s._instant_speed(), 1.0, places=2)

    def test_startup_lag_is_not_overload(self):
        # 起動から 5 秒遅れて始まり、その後は実時間どおり。累積の速度は 0.7 台だが、直近は 1.0
        s = engine.Streamer()
        self.feed(s, [(i * 0.5, max(0.0, i * 0.5 - 5.0)) for i in range(40)])
        self.assertAlmostEqual(s._instant_speed(), 1.0, places=2)

    def test_real_overload_is_detected(self):
        s = engine.Streamer()
        self.feed(s, [(i * 0.5, i * 0.5 * 0.7) for i in range(40)])
        self.assertLess(s._instant_speed(), 0.75)

    def test_not_enough_data_gives_none(self):
        s = engine.Streamer()
        self.assertIsNone(s._instant_speed())
        self.feed(s, [(i * 0.5, i * 0.5) for i in range(4)])
        self.assertIsNone(s._instant_speed())

    def test_progress_lines_feed_the_samples(self):
        s = engine.Streamer()
        s._on_progress("out_time_us=2500000")
        s._on_progress("out_time_us=N/A")
        s._on_progress("speed=0.9x")
        self.assertEqual(len(s._out_samples), 1)
        self.assertEqual(s.stats["speed"], "0.9x")


class TunnelPublishTests(unittest.TestCase):
    """外部リンクは、接続が確立し、外部から実際に取得できると確かめてから公開する。
    (リンクの名前は接続の確立より数秒早く出る。その時点で共有すると、VRChat が 530 を受け取り、プレイヤーが諦めた)"""

    URL_LINE = "2026-11-28T13:07:13Z INF |  https://ins-television-sales-reggae.trycloudflare.com  |"
    REG_LINE = "2026-11-28T13:07:19Z INF Registered tunnel connection connIndex=0 connection=abc ip=1.2.3.4"
    PUBLIC = "https://ins-television-sales-reggae.trycloudflare.com/live/index.m3u8"

    def make(self):
        s = engine.Streamer()
        s.phase = "live"
        return s

    def test_url_line_alone_does_not_publish(self):
        s = self.make()
        started = []
        s._publish_tunnel = lambda url, gen, **kw: started.append(url)
        s._on_tunnel_line(self.URL_LINE, s._gen)
        self.assertNotIn("public_hls", s.urls)
        self.assertEqual(started, [])

    def test_registered_connection_starts_publishing_once(self):
        s = self.make()
        started = []
        s._publish_tunnel = lambda url, gen, **kw: started.append(url)
        for line in (self.URL_LINE, self.REG_LINE, self.REG_LINE.replace("connIndex=0", "connIndex=1")):
            s._on_tunnel_line(line, s._gen)
        for _ in range(50):
            if started:
                break
            time.sleep(0.02)
        self.assertEqual(started, [self.PUBLIC])
        self.assertNotIn("public_hls", s.urls)     # 公開は _publish_tunnel(取得確認後)が行う

    def test_registered_before_url_does_not_publish_garbage(self):
        s = self.make()
        started = []
        s._publish_tunnel = lambda url, gen, **kw: started.append(url)
        s._on_tunnel_line(self.REG_LINE, s._gen)   # リンクの名前がまだ無い
        time.sleep(0.1)
        self.assertEqual(started, [])

    def test_publish_waits_until_reachable(self):
        s = self.make()
        results = iter([False, False, True])
        calls = []
        s._probe_public = lambda url: (calls.append(url), next(results))[1]
        s._publish_tunnel(self.PUBLIC, s._gen, interval=0.01, timeout=5, grace=0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(s.urls["public_hls"], self.PUBLIC)
        self.assertEqual(s.tunnel_state, "ok")

    def test_publish_gives_up_with_clear_warning(self):
        s = self.make()
        s._probe_public = lambda url: False
        s._publish_tunnel(self.PUBLIC, s._gen, interval=0.01, timeout=0.1, grace=0)
        self.assertNotIn("public_hls", s.urls)
        self.assertEqual(s.tunnel_state, "failed")
        self.assertIn("外部公開", s.warnings["tunnel"])

    def test_publish_is_cancelled_when_a_new_session_started(self):
        s = self.make()
        old_gen = s._gen
        s._gen += 1                                # 配信が止まり、別の配信が始まった
        s._probe_public = lambda url: True
        s._publish_tunnel(self.PUBLIC, old_gen, interval=0.01, timeout=1, grace=0)
        self.assertNotIn("public_hls", s.urls)

    def test_publish_stops_when_streamer_is_idle(self):
        s = self.make()
        s.phase = "idle"
        s._probe_public = lambda url: True
        s._publish_tunnel(self.PUBLIC, s._gen, interval=0.01, timeout=1, grace=0)
        self.assertNotIn("public_hls", s.urls)

    def test_restart_marks_url_as_changed(self):
        s = self.make()
        s._tunnel_restarts = 1
        s._probe_public = lambda url: True
        s._publish_tunnel(self.PUBLIC, s._gen, interval=0.01, timeout=1, grace=0)
        self.assertIn("url_changed", s.warnings)

    def test_probe_public_returns_false_on_unreachable_host(self):
        s = self.make()
        self.assertFalse(s._probe_public("http://127.0.0.1:9/live/index.m3u8"))

    def _doh(self, status):
        import io, json as _json
        body = _json.dumps({"Status": status, "Answer": [{"type": 1, "data": "104.16.230.132"}] if status == 0 else []}).encode()
        return lambda req, timeout=0: io.BytesIO(body)

    def test_doh_tells_a_name_cloudflare_never_made(self):
        s = self.make()
        with mock.patch.object(engine.urllib.request, "urlopen", self._doh(3)), mock.patch.object(engine.time, "sleep"):
            self.assertIs(s._wait_doh_ready(self.PUBLIC, s._gen, None, max_wait=0.05), False)
        with mock.patch.object(engine.urllib.request, "urlopen", self._doh(0)), mock.patch.object(engine.time, "sleep"):
            self.assertIs(s._wait_doh_ready(self.PUBLIC, s._gen, None, max_wait=1), True)
        self.assertIsNone(s._wait_doh_ready("https://example.com/x", s._gen, None))

    def test_a_missing_name_is_remade_at_once_then_reported_and_retried_later(self):
        # 実機(2026-12): リンクの名前が、Cloudflare の権威 DNS に何分も載らなかった。80 秒待たずに作り直し、最後は理由を出して、5 分ごとに試す
        s = self.make()
        s._wait_doh_ready = lambda *a, **k: False
        probes, restarts = [], []
        s._probe_public = lambda url: probes.append(url) or True
        s._restart_tunnel = lambda *a, **k: restarts.append(1)
        s._publish_tunnel(self.PUBLIC, s._gen, interval=0.01, timeout=5, grace=0, dns_prewait=True)
        self.assertEqual((probes, restarts), ([], [1]))          # 確かめに行かず、すぐ作り直す
        s._tunnel_restarts = 2
        t0 = time.time()
        s._publish_tunnel(self.PUBLIC, s._gen, interval=0.01, timeout=5, grace=0, dns_prewait=True)
        self.assertEqual((s.tunnel_state, s.tunnel_fail_kind), ("failed", "cf_name"))
        self.assertIn("Cloudflare 側", s.warnings["tunnel"])
        self.assertGreaterEqual(s._tunnel_slow_retry_at, t0 + engine.TUNNEL_SLOW_RETRY_SEC - 1)

    def test_topaz_takes_over_when_the_link_does_not_come(self):
        s = self.make()
        st = engine.Settings(tunnel=True)
        started = []
        s._start_topaz = lambda: started.append(s._topaz_key())
        s.tunnel_state = "connecting"
        with mock.patch.object(engine.time, "time", return_value=1000.0):
            s._topaz_fallback_tick(st)                               # 待ち始め
        with mock.patch.object(engine.time, "time", return_value=1000.0 + engine.TOPAZ_FALLBACK_SEC - 1):
            s._topaz_fallback_tick(st)
        self.assertEqual(started, [])                                # まだ待つ
        with mock.patch.object(engine.time, "time", return_value=1000.0 + engine.TOPAZ_FALLBACK_SEC + 1):
            s._topaz_fallback_tick(st)
            s._topaz_fallback_tick(st)                               # 2 度は始めない
        self.assertEqual(len(started), 1)
        self.assertRegex(started[0], r"^vrcss[0-9a-f]{16}$")          # キーがなければ、この配信だけのキー
        self.assertTrue(s.snapshot()["topaz"]["auto"])

    def test_topaz_fallback_uses_the_saved_key_and_skips_when_not_needed(self):
        s = self.make()
        started = []
        s._start_topaz = lambda: started.append(s._topaz_key())
        s.settings = engine.Settings(tunnel=True, topaz_key="mykey")
        s.tunnel_state = "failed"
        s._tunnel_down_since = 1.0
        s._topaz_fallback_tick(s.settings)
        self.assertEqual(started, ["mykey"])
        s2 = self.make()
        s2._start_topaz = lambda: started.append("x")
        s2.tunnel_state = "ok"
        s2._tunnel_down_since = 1.0
        s2._topaz_fallback_tick(engine.Settings(tunnel=True))         # リンクが出ているなら、使わない
        self.assertEqual((started, s2._tunnel_down_since), (["mykey"], 0.0))
        s2.tunnel_state = "failed"
        s2._tunnel_down_since = 1.0
        s2._topaz_fallback_tick(engine.Settings(tunnel=True, topaz=True))   # もともと TopazChat に送っているなら、何もしない
        self.assertEqual(started, ["mykey"])

    def test_the_reconnect_note_says_why_when_the_name_is_missing(self):
        s = self.make()
        s._last_probe_err = engine.CF_NAME_MISSING
        with mock.patch.object(engine.threading, "Thread"):
            s._restart_tunnel()
        self.assertIn("名前ができない", s.warnings["tunnel"])


if __name__ == "__main__":
    unittest.main()
