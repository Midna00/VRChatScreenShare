"""Cloudflare 経路での 1080p 60fps 配信向け HLS 設定の契約テスト。"""
import re
import subprocess
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import engine


class Cloudflare1080p60Tests(unittest.TestCase):
    def test_quality_preset_is_1080p_60fps_with_stable_hls_segment(self):
        s = engine.Settings.from_dict({"preset": "quality"}).effective()
        self.assertEqual(s.height, 1080)
        self.assertEqual(s.fps, 60)
        self.assertEqual(s.bitrate_kbps, 16000)
        self.assertGreaterEqual(s.segment, 1.0)
        self.assertEqual(s.profile, "high")

    def test_mediamtx_segment_count_retains_at_least_8_seconds(self):
        for seg in (0.5, 1.0, 2.0):
            cfg = engine.mediamtx_config(False, seg, engine.Ports())
            m = re.search(r"hlsSegmentCount:\s*(\d+)", cfg)
            self.assertIsNotNone(m, f"hlsSegmentCount missing for seg={seg}")
            cnt = int(m.group(1))
            self.assertGreaterEqual(cnt, 6, f"seg={seg}")
            self.assertGreaterEqual(cnt * seg, 8.0, f"seg={seg} count={cnt}")

    def test_quality_ffmpeg_args_match_60fps_and_segment_gop(self):
        s = engine.Settings.from_dict({"source": "test", "preset": "quality", "audio_device": ""}).effective()
        args = engine.build_ffmpeg_args("ffmpeg", s, "h264_nvenc", engine.Ports())
        self.assertEqual(args[args.index("-r") + 1], "60")
        self.assertEqual(args[args.index("-g") + 1], str(round(60 * s.segment)))
        self.assertEqual(args[args.index("-b:v") + 1], "16000k")

    def test_tcp_capture_omits_wallclock_timestamps(self):
        """TCP rawvideo 入力に -use_wallclock_as_timestamps 1 を付けると 60fps で欠け/重複ペアが量産される再発防止。"""
        for src in ("monitor", "window"):
            s = engine.Settings.from_dict({"source": src, "preset": "quality", "audio_device": ""}).effective()
            args = engine.build_ffmpeg_args("ffmpeg", s, "h264_nvenc", engine.Ports(),
                                            capture={"port": 5555, "w": 1920, "h": 1080})
            self.assertNotIn("-use_wallclock_as_timestamps", args, f"source={src}")

    def test_window_capture_1080p60_zero_drops_and_dups(self):
        """実 ffmpeg + WindowCapture で 1080p 60fps 送出時に欠け(drop)・重複(dup)が 0 件であること。"""
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        if not Path(ff).is_file():
            self.skipTest("bundled ffmpeg.exe not found")
        wc = engine.WindowCapture(ff, 0, 60, 1080, canvas=(1920, 1080))
        wc.start()
        try:
            s = engine.Settings.from_dict({"preset": "quality", "source": "monitor", "audio_device": ""}).effective()
            encs = engine.usable_encoders(ff)
            if not encs:
                self.skipTest("no usable h264 encoder found")
            args = engine.build_ffmpeg_args(ff, s, encs[0], engine.Ports(),
                                            capture={"port": wc.port, "w": wc.w, "h": wc.h})
            out_idx = args.index("-flush_packets")
            args = args[:out_idx] + ["-t", "3", "-f", "null", "-"]
            p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                 creationflags=engine.CREATE_NO_WINDOW)
            stats = {}
            def rd():
                for line in p.stdout:
                    if "=" in line:
                        k, v = line.strip().split("=", 1)
                        stats[k] = v
            t = threading.Thread(target=rd, daemon=True)
            t.start()
            p.wait(timeout=20)
            t.join(2)
            self.assertEqual(p.returncode, 0)
            self.assertEqual(int(stats.get("drop_frames", "99")), 0, f"stats={stats}")
            self.assertEqual(int(stats.get("dup_frames", "99")), 0, f"stats={stats}")
        finally:
            wc.stop()

    def test_stale_start_thread_cannot_race_or_leak_mediamtx(self):
        """開始→キャンセル→即再開始の競合で、古い開始スレッドが新世代の配信や mediamtx を壊さないこと。"""
        st = engine.Streamer()
        entered = threading.Event()
        release = threading.Event()
        gen2_started = threading.Event()
        calls = []

        def fake_start(req):
            cur_gen = st._gen
            calls.append(cur_gen)
            if len(calls) == 1:
                entered.set()
                release.wait(5)
                # 古い世代のスレッドがキャンセル解除後(新世代開始後)に復帰しても _check_cancel で即座に中断すること
                st._check_cancel()
                raise AssertionError("stale thread should have raised Cancelled")
            gen2_started.set()

        st._start = fake_start
        t1 = threading.Thread(target=st.start, args=(engine.Settings(),), daemon=True)
        t1.start()
        self.assertTrue(entered.wait(3))
        st.stop()
        # キャンセル直後に新しい start() が走る
        t2 = threading.Thread(target=st.start, args=(engine.Settings(),), daemon=True)
        t2.start()
        self.assertTrue(gen2_started.wait(3))
        t2.join(3)
        self.assertEqual(st.phase, "live")
        # ここで古いスレッド1を解放しても、live 状態が壊されないこと
        release.set()
        t1.join(3)
        self.assertEqual(st.phase, "live")
        st.stop()

    def test_blit_yuv420p_and_60fps_fifo_preserve_unique_frames(self):
        """独立 PiP の YUV420p 合成が正しく高速に動き、60fps リレーが位相ずれでコマ落ちしないこと。"""
        import socket, time
        dst = bytearray(engine.black_frame(1920, 1080))
        pip = bytes([210]) * (480 * 270) + bytes([90]) * (240 * 135) + bytes([180]) * (240 * 135)
        engine._blit_yuv420p(dst, 1920, 1080, pip, 480, 270, 1400, 780)
        self.assertEqual(dst[0], 16)                          # 外側は元の黒のまま
        self.assertEqual(dst[780 * 1920 + 1400], 210)         # Y 平面の PiP 領域
        y_end = 1920 * 1080
        u_end = y_end + 960 * 540
        self.assertEqual(dst[y_end + 390 * 960 + 700], 90)    # U 平面
        self.assertEqual(dst[u_end + 390 * 960 + 700], 180)   # V 平面

        # 60fps FIFO リレーでユニークフレームが 55fps 以上通ること(修正前は ~48fps)
        wc = engine.WindowCapture("ffmpeg", 0, 60, 1080, canvas=(320, 180))
        wc.start()
        stop = threading.Event()
        def producer():
            buf = bytearray(wc.frame_bytes)
            t0 = time.monotonic()
            n = 0
            while not stop.is_set():
                buf[0] = n % 256
                buf[1] = (n // 256) % 256
                f = bytes(buf)
                with wc._lock:
                    wc._latest = f
                    wc._q.append(f)
                    wc.frames += 1
                n += 1
                w = t0 + n / 60.0 - time.monotonic()
                if w > 0:
                    time.sleep(w)
        tp = threading.Thread(target=producer, daemon=True)
        tp.start()
        time.sleep(0.05)
        c = socket.create_connection(("127.0.0.1", wc.port), timeout=3)
        seen = []
        rb = bytearray(wc.frame_bytes)
        mv = memoryview(rb)
        t0 = time.monotonic()
        try:
            for _ in range(120):
                got = 0
                while got < wc.frame_bytes:
                    r = c.recv_into(mv[got:])
                    if not r:
                        break
                    got += r
                seen.append((rb[1] << 8) | rb[0])
        finally:
            dt = time.monotonic() - t0
            stop.set()
            c.close()
            tp.join(1)
            wc.stop()
        self.assertGreaterEqual(len(set(seen)) / max(0.1, dt), 54.0, f"unique={len(set(seen))} in {dt:.2f}s")


if __name__ == "__main__":
    unittest.main()
