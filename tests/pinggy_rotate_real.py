"""実機の確認(Pinggy の再接続)。60 分を待たず、期限を早めて、つなぎ直しとリンクの変更を確かめる。映すのは、テスト映像だけ。
  python tests/pinggy_rotate_real.py"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import engine  # noqa: E402


def wait(pred, sec):
    end = time.time() + sec
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.3)
    return False


def main() -> int:
    st = engine.Streamer()
    ok = True
    try:
        st.start(engine.Settings(source="test", tunnel=False, lan=False, audio_device="", rtsp_tunnel=True))
        if not wait(lambda: "public_rtsp" in st.urls, 60):
            print("最初のリンクが出ませんでした", st.warnings)
            return 1
        first = st.urls["public_rtsp"]
        print("1. 最初のリンク:", first, st.snapshot()["rtsp_tunnel"])
        st._rt_expires = time.time() + 2                      # 期限を、2 秒後にする
        gone = wait(lambda: "public_rtsp" not in st.urls, 15)
        print("2. 期限が来て、古いリンクを隠した:", "✓" if gone else "✗")
        new = wait(lambda: "public_rtsp" in st.urls, 60)
        second = st.urls.get("public_rtsp", "")
        print("3. つなぎ直して、新しいリンクが出た:", second or "(出ませんでした)")
        snap = st.snapshot()
        print("   ", snap["rtsp_tunnel"], "warnings:", snap["warnings"])
        ok = gone and new and second != first and snap["rtsp_tunnel"]["changes"] == 2 and "rtsp_url_changed" in snap["warnings"]
        ff = st.snapshot()["phase"]
        print("4. 配信は、止まらずに続いた:", "✓" if ff == "live" else "✗ " + ff)
        ok = ok and ff == "live"
    finally:
        st.stop()
    print("結果:", "合格" if ok else "不合格")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
