"""音声パイプラインの網羅テスト: pipe:0 入力で無音(-91dB)にならないことを実 ffmpeg で検証する。"""
import math
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import engine


class AudioPipelineRegressionTests(unittest.TestCase):
    def test_pipe_audio_does_not_use_wallclock_timestamps(self):
        """pipe:0 音声に -use_wallclock_as_timestamps 1 を付けると aresample=first_pts=0 で完全無音になる再発防止。"""
        for src in ("monitor", "music", "window"):
            s = engine.Settings.from_dict({"source": src, "audio_device": "app:Spotify.exe"}).effective()
            loop_info = {**engine.S32_INFO, "app": "Spotify.exe"}
            args = engine.build_ffmpeg_args("ffmpeg", s, "h264_nvenc", engine.Ports(), loop_info=loop_info)
            pipe_idx = args.index("pipe:0")
            audio_in_flags = args[max(0, pipe_idx - 10):pipe_idx]
            self.assertNotIn("-use_wallclock_as_timestamps", audio_in_flags, f"source={src}")

    def test_real_ffmpeg_pipe_audio_s32le_and_s16le_preserve_volume(self):
        """実 ffmpeg で s32le(ミキサー/アプリ別)と s16le(ループバック)が audio_chain 経由で音量を保って出力されること。"""
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        if not Path(ff).is_file():
            self.skipTest("bundled ffmpeg.exe not found")
        rate = 48000
        s16 = struct.pack(f"<{rate * 2}h", *[int(12000 * math.sin(2 * math.pi * 440 * (i // 2) / rate)) for i in range(rate * 2)])
        s32 = engine.s16_to_s32(s16)

        with tempfile.TemporaryDirectory(prefix="audioreg_") as td:
            for label, fmt, raw, loop_info in (
                ("s32le_mix_or_app", "s32le", s32, {**engine.S32_INFO, "app": "Spotify.exe"}),
                ("s16le_loopback", "s16le", s16, {"defaultSampleRate": 48000, "maxInputChannels": 2, "fmt": "s16le"}),
            ):
                out_aac = Path(td) / f"{label}.aac"
                af = engine.audio_chain(engine.Settings(audio_level=True, audio_compress=True, audio_delay_ms=50), loop_info)
                cmd = [ff, "-hide_banner", "-loglevel", "warning", "-y",
                       "-f", fmt, "-ar", "48000", "-ac", "2", "-thread_queue_size", "1024", "-i", "pipe:0",
                       "-af", af, "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-t", "1.0", str(out_aac)]
                p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                     creationflags=engine.CREATE_NO_WINDOW)
                err_lines = []
                te = threading.Thread(target=lambda: [err_lines.append(l.decode("utf-8", "replace").strip()) for l in p.stderr], daemon=True)
                te.start()
                p.stdin.write(raw)
                p.stdin.close()
                p.wait(timeout=15)
                te.join(2)
                self.assertEqual(p.returncode, 0, f"{label} stderr={err_lines}")
                self.assertFalse(any("Failed to compensate" in l for l in err_lines), f"{label} SWR delta error: {err_lines}")

                vd = subprocess.run([ff, "-hide_banner", "-i", str(out_aac), "-af", "volumedetect", "-f", "null", "-"],
                                    capture_output=True, text=True, creationflags=engine.CREATE_NO_WINDOW)
                m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", vd.stderr)
                self.assertIsNotNone(m, f"{label} volumedetect missing: {vd.stderr}")
                mean_db = float(m.group(1))
                self.assertGreater(mean_db, -30.0, f"{label} audio went silent: {mean_db} dB")

    def test_mix_feeder_out_of_phase_apps_have_zero_midstream_dropouts(self):
        """複数アプリの proccap が位相違いで到着しても、20ms 無音ギャップ(ぶつぶつ)が混入しないこと。"""
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        if not Path(ff).is_file():
            self.skipTest("bundled ffmpeg.exe not found")
        rate = 48000
        s16_20ms = struct.pack(f"<{960 * 2}h", *[int(12000 * math.sin(2 * math.pi * 440 * (i // 2) / rate)) for i in range(960 * 2)])
        sil_20ms = bytes(960 * 4)

        def run_once():
            chunks = []
            lk = threading.Lock()

            class Sink:
                def write(self, b):
                    with lk:
                        chunks.append(bytes(b))
                def flush(self): pass
                def close(self): pass

            mf = engine.MixFeeder({"gains": {"spotify.exe": {"vol": 100, "mute": False}, "brave.exe": {"vol": 100, "mute": False}}}, Sink())
            sp, br = engine._MixSource("Spotify.exe"), engine._MixSource("brave.exe")
            mf._src["spotify.exe"], mf._src["brave.exe"] = sp, br
            t_mix = threading.Thread(target=mf._mix_loop, daemon=True)
            t_run = threading.Thread(target=mf._run, daemon=True)
            t_mix.start(); t_run.start()
            stop = threading.Event()

            def feed(src, blk, offset):
                time.sleep(offset)
                t0 = time.monotonic()
                n = 0
                while not stop.is_set():
                    with src.lock:
                        src.buf += blk
                    n += 1
                    w = t0 + n * 0.02 - time.monotonic()
                    if w > 0:
                        time.sleep(w)

            t1 = threading.Thread(target=feed, args=(sp, s16_20ms, 0.0), daemon=True)
            t2 = threading.Thread(target=feed, args=(br, sil_20ms, 0.01), daemon=True)
            t1.start(); t2.start()
            time.sleep(2.2)
            stop.set()
            mf._stop.set()
            t_mix.join(1); t_run.join(1)

            raw = b"".join(chunks)
            dur = len(raw) / (rate * 8)
            with tempfile.TemporaryDirectory(prefix="mixreg_") as td:
                pcm = Path(td) / "mixed.s32"
                pcm.write_bytes(raw[:len(raw) - len(raw) % 8])
                vd = subprocess.run([ff, "-hide_banner", "-f", "s32le", "-ar", "48000", "-ac", "2", "-i", str(pcm),
                                     "-af", "volume=12dB,silencedetect=noise=-50dB:d=0.010", "-f", "null", "-"],
                                    capture_output=True, text=True, creationflags=engine.CREATE_NO_WINDOW)
                mid_gaps = [float(m.group(1)) for m in re.finditer(r"silence_start:\s*(\d+(?:\.\d+)?)", vd.stderr) if float(m.group(1)) > 0.15]
            return dur, mid_gaps

        for _attempt in range(2):   # 実時間の試験: PC が一瞬だけ忙しくて起きる、まれな途切れでは落とさない(2 回続けて起きたら、落とす)
            dur, mid_gaps = run_once()
            if not mid_gaps:
                break
        self.assertGreater(dur, 1.8)
        self.assertLess(dur, 2.6, f"audio stretched: {dur:.2f}s in 2.2s")
        self.assertEqual(mid_gaps, [], f"unexpected midstream silence dropouts at: {mid_gaps}")

    def test_rtmp_internal_publish_keeps_av_lip_sync_tight(self):
        """内部 RTMP(127.0.0.1)経由で MediaMTX→HLS 出力したとき、映像と音声の開始時刻ズレ・物理リップシンクズレが 120ms 未満であること。"""
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        mtx_exe = str(ROOT / "bin" / "mediamtx.exe")
        if not Path(ff).is_file() or not Path(mtx_exe).is_file():
            self.skipTest("bundled ffmpeg/mediamtx not found")
        encs = engine.usable_encoders(ff)
        if not encs:
            self.skipTest("no usable encoder")

        # 引数と設定のセキュリティ契約確認(127.0.0.1 限定・パスワード秘匿)
        p_check = engine.Ports(rtsp=19954, hls=19988, internal=19989, rtmp=19935)
        cfg_txt = engine.mediamtx_config(True, 1.0, p_check, "sec123")
        self.assertIn("rtmp: true", cfg_txt)
        self.assertIn("rtmpAddress: 127.0.0.1:19935", cfg_txt)
        s = engine.Settings.from_dict({"preset": "quality", "source": "monitor", "audio_device": "app:Spotify.exe"}).effective()
        loop_info = {**engine.S32_INFO, "app": "Spotify.exe"}
        a_chk = engine.build_ffmpeg_args(ff, s, encs[0], p_check, loop_info=loop_info,
                                         capture={"port": 5555, "w": 640, "h": 360}, publish_pass="sec123")
        self.assertEqual(a_chk[-1], "rtmp://127.0.0.1:19935/live?user=pub&pass=sec123")
        self.assertNotIn("sec123", engine.scrub_secret(a_chk[-1], "sec123"))

        # 実機フラッシュ+ビープ同時発生クラップボード検証
        import http.client
        ports = engine.pick_ports(False, preferred=(19954, 19988, 19989))
        ports.rtmp = engine._free_port()
        with tempfile.TemporaryDirectory(prefix="avsync_") as td:
            tdp = Path(td)
            pw = "syncpass1234"
            (tdp / "mediamtx.yml").write_text(engine.mediamtx_config(False, 1.0, ports, pw), encoding="utf-8")
            mtx = subprocess.Popen([mtx_exe, str(tdp / "mediamtx.yml")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=engine.CREATE_NO_WINDOW)
            wc = engine.WindowCapture(ff, 0, 60, 360, canvas=(640, 360))
            wc.start()
            black = engine.black_frame(640, 360)
            white = bytes([235]) * (640 * 360) + bytes([128]) * (640 * 360 // 2)
            beep = struct.pack("<1920h", *[int(24000 * math.sin(2 * math.pi * 1000 * (i // 2) / 48000)) for i in range(1920)])
            sil = bytes(960 * 4)
            args = engine.build_ffmpeg_args(ff, s, encs[0], ports, loop_info=loop_info,
                                            capture={"port": wc.port, "w": wc.w, "h": wc.h}, publish_pass=pw)
            time.sleep(0.4)
            fp = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  creationflags=engine.CREATE_NO_WINDOW)
            mf = engine.MixFeeder({"gains": {"test.exe": {"vol": 100, "mute": False}}}, fp.stdin)
            src = engine._MixSource("test.exe")
            mf._src["test.exe"] = src
            threading.Thread(target=mf._mix_loop, daemon=True).start()
            threading.Thread(target=mf._run, daemon=True).start()
            stop = threading.Event()
            t_clap = time.monotonic() + 2.5

            def v_feed():
                nxt = time.monotonic()
                while not stop.is_set():
                    fr = white if (t_clap <= time.monotonic() < t_clap + 0.12) else black
                    with wc._lock:
                        wc._latest = fr
                        wc._q.append(fr)
                    nxt += 1.0 / 60.0
                    d = nxt - time.monotonic()
                    if d > 0:
                        time.sleep(d)

            def a_feed():
                nxt = time.monotonic()
                while not stop.is_set():
                    blk = beep if (t_clap <= time.monotonic() < t_clap + 0.12) else sil
                    with src.lock:
                        src.buf += blk
                    nxt += 0.02
                    d = nxt - time.monotonic()
                    if d > 0:
                        time.sleep(d)

            tv = threading.Thread(target=v_feed, daemon=True)
            ta = threading.Thread(target=a_feed, daemon=True)
            tv.start()
            ta.start()
            try:
                c = http.client.HTTPConnection("127.0.0.1", ports.internal, timeout=5)
                segs = []
                cookie = ""
                child = ""
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    time.sleep(0.4)
                    try:
                        if not child:
                            c.request("GET", "/live/index.m3u8?cookieCheck=1", headers={"Cookie": "cookieCheck=1"})
                            r = c.getresponse()
                            body = r.read().decode()
                            if r.status == 200 and body.startswith("#EXTM3U"):
                                for sc in r.msg.get_all("Set-Cookie") or []:
                                    m = re.match(r"hlsSession=([^;\s,]+)", sc)
                                    if m:
                                        cookie = f"hlsSession={m.group(1)}; cookieCheck=1"
                                child = next((l.strip() for l in body.splitlines() if l.strip() and not l.startswith("#")), "")
                        if child:
                            c.request("GET", f"/live/{child}", headers={"Cookie": cookie})
                            r2 = c.getresponse()
                            pl = r2.read().decode()
                            if r2.status == 200 and pl.startswith("#EXTM3U"):
                                segs = [l.strip() for l in pl.splitlines() if l.strip() and not l.startswith("#")]
                                if len(segs) >= 4 and time.monotonic() >= t_clap + 1.5:
                                    break
                    except OSError:
                        pass
                stop.set()
                mf._stop.set()
                self.assertGreaterEqual(len(segs), 3)
                all_ts = tdp / "all.ts"
                buf = bytearray()
                for sg in segs:
                    c.request("GET", f"/live/{sg}", headers={"Cookie": cookie})
                    buf += c.getresponse().read()
                c.close()
                all_ts.write_bytes(buf)
                info = subprocess.run([ff, "-hide_banner", "-i", str(all_ts), "-f", "null", "-"],
                                      capture_output=True, text=True, creationflags=engine.CREATE_NO_WINDOW).stderr
                vm = re.search(r"Video:.*?start\s+(\d+\.\d+)", info)
                am = re.search(r"Audio:.*?start\s+(\d+\.\d+)", info)
                vs = float(vm.group(1)) if vm else 0.0
                as_ = float(am.group(1)) if am else 0.0
                self.assertLess(abs(as_ - vs), 0.05, f"header A/V start skew too big: V={vs} A={as_}")

                vout = subprocess.run([ff, "-hide_banner", "-i", str(all_ts), "-vf",
                                       "scale=32:18,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-", "-f", "null", "-"],
                                      capture_output=True, text=True, creationflags=engine.CREATE_NO_WINDOW).stdout
                v_flash = cur = None
                for line in vout.splitlines():
                    m1 = re.search(r"pts_time:(\d+(?:\.\d+)?)", line)
                    if m1:
                        cur = float(m1.group(1))
                    m2 = re.search(r"YAVG=(\d+(?:\.\d+)?)", line)
                    if m2 and float(m2.group(1)) > 150 and cur is not None:
                        v_flash = cur
                        break

                aout = subprocess.run([ff, "-hide_banner", "-i", str(all_ts), "-af",
                                       "astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.Peak_level:file=-", "-f", "null", "-"],
                                      capture_output=True, text=True, creationflags=engine.CREATE_NO_WINDOW).stdout
                a_beep = cur = None
                for line in aout.splitlines():
                    m1 = re.search(r"pts_time:(\d+(?:\.\d+)?)", line)
                    if m1:
                        cur = float(m1.group(1))
                    m2 = re.search(r"Peak_level=(-?\d+(?:\.\d+)?)", line)
                    if m2 and float(m2.group(1)) > -20.0 and cur is not None:
                        a_beep = cur
                        break

                self.assertIsNotNone(v_flash, "video flash not found in HLS")
                self.assertIsNotNone(a_beep, "audio beep not found in HLS")
                self.assertLess(abs(a_beep - v_flash), 0.12, f"A/V lip-sync off: v={v_flash} a={a_beep} diff={(a_beep-v_flash)*1000:+.1f}ms")
            finally:
                stop.set()
                mf._stop.set()
                fp.kill()
                mtx.kill()
                wc.stop()
                fp.wait(2)
                mtx.wait(2)

    def test_ts_av_drift_parser_and_periodic_auto_resync(self):
        """MPEG-TS の 90kHz PTS 差パーサーと、250ms 以上連続検知時の自動再同期・手動 resync_av を検証する。"""
        def make_pes_pkt(pid: int, sid: int, pts_90k: int) -> bytes:
            pts_90k &= (1 << 33) - 1
            b0 = 0x21 | (((pts_90k >> 30) & 0x07) << 1)
            b1 = (pts_90k >> 22) & 0xFF
            b2 = 0x01 | (((pts_90k >> 15) & 0x7F) << 1)
            b3 = (pts_90k >> 7) & 0xFF
            b4 = 0x01 | ((pts_90k & 0x7F) << 1)
            pes = bytes([0x00, 0x00, 0x01, sid, 0x00, 0x10, 0x80, 0x80, 0x05, b0, b1, b2, b3, b4])
            hdr = bytes([0x47, 0x40 | ((pid >> 8) & 0x1F), pid & 0xFF, 0x10])
            return hdr + pes + bytes(188 - 4 - len(pes))

        # +320ms ズレ (28800 ticks @ 90kHz)
        ts_pos = make_pes_pkt(0x100, 0xE0, 90000) + make_pes_pkt(0x101, 0xC0, 90000 + 28800)
        self.assertAlmostEqual(engine._ts_av_drift_ms(ts_pos), 320.0, delta=0.1)
        # -150ms ズレ
        ts_neg = make_pes_pkt(0x100, 0xE0, 90000) + make_pes_pkt(0x101, 0xC0, 90000 - 13500)
        self.assertAlmostEqual(engine._ts_av_drift_ms(ts_neg), -150.0, delta=0.1)

        # 周期監視: 1 回目の 300ms では自動再同期せず、2 回連続で自動 resync_av が呼ばれること
        st = engine.Streamer()
        st.phase = "live"
        st._gen = 1
        st.settings = engine.Settings.from_dict({"preset": "quality"}).effective()
        st._ffmpeg_ctx = ("ffmpeg", st.settings, "h264_nvenc", {"fmt": "s32le"})
        called = []
        st._probe_local_ts_drift = lambda: 310.0
        st.resync_av = lambda auto=False: (called.append(auto), (True, "ok"))[1]
        st._av_last_check = 0.0
        st._watch_av_sync(1)
        self.assertEqual(called, [])
        self.assertEqual(st._av_drift_bad, 1)
        st._av_last_check = 0.0
        st._watch_av_sync(1)
        for _ in range(100):                                       # M26: 合わせ直しは、別のスレッドで動く
            if called:
                break
            time.sleep(0.01)
        self.assertEqual(called, [True])

    def test_resync_av_hot_swaps_pipe_feeder_without_killing_ffmpeg(self):
        """パイプ音声の resync_av は ffmpeg を落とさず(HLS muxer を維持したまま)音声 feeder と映像キューだけ再同期する。"""
        import io
        from collections import deque
        from unittest import mock

        st = engine.Streamer()
        st.phase = "live"
        st._gen = 1
        st.settings = engine.Settings.from_dict({"preset": "quality"}).effective()
        info = {**engine.S32_INFO, "app": "Spotify.exe"}
        st._ffmpeg_ctx = ("ffmpeg", st.settings, "h264_nvenc", info)

        fake_ff = mock.MagicMock()
        fake_ff.poll.return_value = None
        fake_ff.stdin = mock.MagicMock()
        fake_ff.stdin.buffer = io.BytesIO()
        st._procs["ffmpeg"] = fake_ff

        old_feeder = mock.MagicMock()
        old_feeder.close_out = True
        st._feeder = old_feeder

        fake_wc = mock.MagicMock()
        fake_wc._lock = threading.Lock()
        fake_wc._q = deque([b"frame1", b"frame2"])
        st._wincap = fake_wc

        killed = []
        st._kill_ffmpeg = lambda: killed.append(True)
        new_feeder = mock.MagicMock()
        with mock.patch("engine.make_feeder", return_value=new_feeder) as mk:
            ok, msg = st.resync_av(auto=False)
        self.assertTrue(ok, msg)
        self.assertEqual(killed, [], "ffmpeg must NOT be killed during pipe resync (would break VRChat HLS player)")
        self.assertFalse(old_feeder.close_out)
        old_feeder.stop.assert_called_once()
        mk.assert_called_once_with(info, fake_ff.stdin.buffer, gate=st._audio_hidden)
        new_feeder.start.assert_called_once()
        self.assertIs(st._feeder, new_feeder)
        self.assertEqual(len(fake_wc._q), 0)
        self.assertEqual(st._av_resyncs, 1)

    def test_real_live_hls_resync_keeps_player_continuous_with_audio_and_video(self):
        """実 ffmpeg + 実 MediaMTX + 実 HlsProxy で配信中に resync_av を実行しても、
        HLS 視聴側で 404 やシーケンス巻き戻り(muxer 破棄)が 0 件で、映像・音声・A/V 同期が継続すること。"""
        import http.client
        import secrets
        import tempfile
        import threading
        from pathlib import Path
        from unittest import mock

        ff = str(ROOT / "bin" / "ffmpeg.exe")
        mtx_exe = str(ROOT / "bin" / "mediamtx.exe")
        if not Path(ff).is_file() or not Path(mtx_exe).is_file():
            self.skipTest("ffmpeg or mediamtx not bundled")
        encs = engine.usable_encoders(ff)
        if not encs:
            self.skipTest("no usable encoder")

        ports = engine.pick_ports(False, preferred=(19964, 19998, 19999))
        ports.rtmp = engine._free_port()
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            pw = secrets.token_urlsafe(12)
            s = engine.Settings.from_dict({"preset": "recommended", "low_latency": True, "segment": 1, "audio_device": "__mix__"}).effective()
            cfg = tdp / "mediamtx.yml"
            cfg.write_text(engine.mediamtx_config(False, 1.0, ports, pw), encoding="utf-8")
            mtx = subprocess.Popen([mtx_exe, str(cfg)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=engine.CREATE_NO_WINDOW)
            proxy = engine.HlsProxy("127.0.0.1", ports.hls, ports.internal)
            wc = engine.WindowCapture(ff, 0, 30, 360, canvas=(640, 360))
            wc.start()

            loop_info = {**engine.S32_INFO, "mix": True, "gains": {"test.exe": {"vol": 100, "mute": False}}}
            args = engine.build_ffmpeg_args(ff, s, encs[0], ports, loop_info=loop_info,
                                            capture={"port": wc.port, "w": wc.w, "h": wc.h}, publish_pass=pw)
            time.sleep(0.4)
            fp = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  creationflags=engine.CREATE_NO_WINDOW)

            tone_s16 = struct.pack("<1920h", *[int(12000 * math.sin(2 * math.pi * 440 * (i // 2) / 48000)) for i in range(1920)])
            stop = threading.Event()
            active_src_lock = threading.Lock()
            active_src: list[engine._MixSource] = []

            def make_live_feeder(info, out, gate=None):
                mf = engine.MixFeeder(info, out)
                mf.gate = gate
                src = engine._MixSource("test.exe")
                mf._src["test.exe"] = src
                with active_src_lock:
                    active_src.clear()
                    active_src.append(src)

                def _start():
                    t_mix = threading.Thread(target=mf._mix_loop, daemon=True)
                    t_run = threading.Thread(target=mf._run, daemon=True)
                    mf._threads.append(t_mix)
                    mf._thread = t_run
                    t_mix.start()
                    t_run.start()

                def _stop():
                    mf._stop.set()
                    for t in mf._threads:
                        t.join(2)
                    if mf._thread:
                        mf._thread.join(2)

                mf.start = _start
                mf.stop = _stop
                return mf

            st = engine.Streamer()
            st.phase = "live"
            st._gen = 1
            st.ports = ports
            st.settings = s
            st._wincap = wc
            st._proxy = proxy
            st._procs["ffmpeg"] = fp
            st._ffmpeg_ctx = (ff, s, encs[0], loop_info)
            mf0 = make_live_feeder(loop_info, fp.stdin)
            mf0.start()
            st._feeder = mf0

            # 動きのある映像(白/灰の交互フレーム)と 440Hz 音声を流し続ける
            frame_a = bytes([180]) * (640 * 360) + bytes([128]) * (640 * 360 // 2)
            frame_b = bytes([80]) * (640 * 360) + bytes([128]) * (640 * 360 // 2)

            def v_feed():
                nxt = time.monotonic()
                n = 0
                while not stop.is_set():
                    fr = frame_a if (n // 15) % 2 == 0 else frame_b
                    with wc._lock:
                        wc._latest = fr
                        wc._q.append(fr)
                    n += 1
                    nxt += 1.0 / 30.0
                    d = nxt - time.monotonic()
                    if d > 0:
                        time.sleep(d)

            def a_feed():
                nxt = time.monotonic()
                while not stop.is_set():
                    with active_src_lock:
                        cur = active_src[0] if active_src else None
                    if cur is not None:
                        with cur.lock:
                            cur.buf += tone_s16
                    nxt += 0.02
                    d = nxt - time.monotonic()
                    if d > 0:
                        time.sleep(d)

            threading.Thread(target=v_feed, daemon=True).start()
            threading.Thread(target=a_feed, daemon=True).start()

            try:
                # 視聴開始まで待つ
                c = http.client.HTTPConnection("127.0.0.1", ports.hls, timeout=5)
                child = ""
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and not child:
                    time.sleep(0.3)
                    c.request("GET", "/live/index.m3u8")
                    r = c.getresponse()
                    body = r.read().decode("utf-8", "replace")
                    if r.status == 200 and body.startswith("#EXTM3U"):
                        child = next((ln.strip() for ln in body.splitlines() if ln.strip() and not ln.startswith("#")), "")
                self.assertTrue(child, "HLS child playlist did not become ready")

                # プレイヤーが 250ms ごとに継続ポーリングする間に resync_av を 2 回実行
                http_errors: list[tuple[int, str]] = []
                media_seqs: list[int] = []
                post_resync_segs: list[bytes] = []
                resync_done = threading.Event()

                def poll_player():
                    pc = http.client.HTTPConnection("127.0.0.1", ports.hls, timeout=5)
                    seen: set[str] = set()
                    try:
                        while not stop.is_set():
                            pc.request("GET", f"/live/{child}")
                            pr = pc.getresponse()
                            txt = pr.read().decode("utf-8", "replace")
                            if pr.status != 200 or not txt.startswith("#EXTM3U"):
                                http_errors.append((pr.status, txt[:80]))
                            else:
                                m = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", txt)
                                if m:
                                    media_seqs.append(int(m.group(1)))
                                segs = [ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.startswith("#") and ln.strip().endswith(".ts")]
                                for sg in segs:
                                    if sg not in seen:
                                        seen.add(sg)
                                        pc.request("GET", f"/live/{sg}")
                                        sr = pc.getresponse()
                                        sdata = sr.read()
                                        if sr.status != 200 or not sdata:
                                            http_errors.append((sr.status, sg))
                                        elif resync_done.is_set():
                                            post_resync_segs.append(sdata)
                            time.sleep(0.25)
                    finally:
                        pc.close()

                pt = threading.Thread(target=poll_player, daemon=True)
                pt.start()
                time.sleep(1.2)
                with mock.patch("engine.make_feeder", side_effect=make_live_feeder):
                    ok1, msg1 = st.resync_av(auto=False)
                    self.assertTrue(ok1, msg1)
                    time.sleep(1.0)
                    ok2, msg2 = st.resync_av(auto=False)
                    self.assertTrue(ok2, msg2)
                resync_done.set()
                time.sleep(2.5)
                stop.set()
                pt.join(3)
                c.close()

                self.assertEqual(http_errors, [], f"HLS player saw errors during resync: {http_errors}")
                self.assertGreaterEqual(len(media_seqs), 4)
                # シーケンス番号が一度も巻き戻っていないこと(muxer が破棄されていない証拠)
                for prev, nxt_seq in zip(media_seqs, media_seqs[1:]):
                    self.assertGreaterEqual(nxt_seq, prev, f"HLS media sequence reset: {media_seqs}")
                self.assertIsNone(fp.poll(), "ffmpeg should still be alive after hot resync")
                self.assertGreaterEqual(len(post_resync_segs), 2, "expected new HLS segments after resync")

                # resync 後のセグメントの A/V PTS 差と音量を確認
                drift = engine._ts_av_drift_ms(post_resync_segs[-1])
                self.assertIsNotNone(drift)
                self.assertLess(abs(drift), 100.0, f"post-resync A/V PTS drift too large: {drift:+.1f}ms")
                post_ts = tdp / "post_resync.ts"
                post_ts.write_bytes(b"".join(post_resync_segs))
                vol = subprocess.run(
                    [ff, "-hide_banner", "-i", str(post_ts), "-af", "volumedetect", "-f", "null", "-"],
                    capture_output=True, text=True, creationflags=engine.CREATE_NO_WINDOW,
                ).stderr
                m_vol = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", vol)
                self.assertIsNotNone(m_vol, f"volumedetect missing: {vol}")
                self.assertGreater(float(m_vol.group(1)), -25.0, f"audio silent after resync: {vol}")
            finally:
                stop.set()
                if st._feeder:
                    st._feeder.stop()
                proxy.close()
                fp.kill()
                mtx.kill()
                wc.stop()
                fp.wait(2)
                mtx.wait(2)


if __name__ == "__main__":
    unittest.main()
