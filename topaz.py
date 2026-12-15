"""TopazChat(VRChat 向けの低遅延の配信サービス。運営は個人の「よしたか」さん)にも、同じ配信を送る。

TopazChat は、RTMP で配信を受け取り、RTSP で見せる。VRChat のワールドにある「TopazChat プレイヤー」(または、ふつうのビデオプレイヤー)で、約 1 秒の遅れで見られる。
  配信: rtmp://topaz.chat/live/<配信キー>     視聴: rtspt://topaz.chat/live/<配信キー>
配信キーは、ワールドのプレイヤーに表示されている、任意の英数字。アカウントも、パスワードもない(キーを知っている人は、誰でも配信・視聴できる)。

制約(公式の BOOTH ページに書かれている範囲):
  - 映像のビットレートは、2 Mbps まで(試験運用)。音声は 320 kbps まで。このアプリでは、映像を **720p まで**(2000 kbps 以下)に、して送る。
  - 映像の配信は、予告なく止まったり、不安定になったりすることがある。個人の利用は無償で、運営は個人が費用を負担している。
  - x264 の zerolatency や、NVENC の低遅延(ll)チューンは、VRChat で映像が描画されないことがあるため、使わない。

このアプリの配信(ローカルの MediaMTX)を、別の ffmpeg で読み、720p に縮めて、送る。映像だけを作り直し、音声は、そのまま(コピー)送る。
本体の配信(1080p など)には、影響しない。
"""
from __future__ import annotations

import re

HOST = "topaz.chat"
MAX_HEIGHT = 720                 # 映像の高さの上限(これより大きい画面は、縮める)
VIDEO_KBPS = 1800                # 目標のビットレート
MAX_KBPS = 2000                  # 上限(公式: 映像 2 Mbps 以下)
KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)


def clean_key(v) -> str:
    """配信キーを、安全な形にそろえる。使える文字(英数字・_・-)と長さ(64 文字まで)を、守らないものは、空にする。
    URL の一部になるので、/ ? # @ : 空白・制御文字などは、通さない(別の宛先や、パスに変えられないように)。"""
    if not isinstance(v, str):
        return ""
    v = v.strip()
    return v if KEY_RE.fullmatch(v) else ""


def rtmp_url(key: str) -> str:
    return f"rtmp://{HOST}/live/{key}"


def rtsp_url(key: str) -> str:
    return f"rtspt://{HOST}/live/{key}"


def video_args(encoder: str) -> list[str]:
    """TopazChat 向けの映像のエンコード。公式の推奨(NVENC・High・B フレームなし・先読みなし・AQ なし)に合わせ、低遅延(ll)チューンは使わない。"""
    common = ["-b:v", f"{VIDEO_KBPS}k", "-maxrate", f"{MAX_KBPS}k", "-bufsize", f"{MAX_KBPS}k", "-profile:v", "high"]
    if encoder == "h264_nvenc":
        return ["-c:v", encoder, "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-bf", "0", "-forced_idr", "1",
                "-rc-lookahead", "0", "-spatial-aq", "0", "-temporal-aq", "0", *common]
    if encoder == "h264_amf":
        return ["-c:v", encoder, "-usage", "transcoding", "-quality", "balanced", "-rc", "cbr", "-bf", "0", "-forced_idr", "1", *common]
    if encoder == "h264_qsv":
        return ["-c:v", encoder, "-preset", "veryfast", "-look_ahead", "0", "-bf", "0", "-forced_idr", "1", *common]
    if encoder == "h264_mf":
        return ["-c:v", encoder, "-rate_control", "cbr", "-scenario", "live_streaming", "-b:v", f"{VIDEO_KBPS}k"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-bf", "0", *common]


def build_args(ffmpeg: str, encoder: str, local_rtsp_port: int, key: str, stream_path: str = "live") -> list[str]:
    """ローカルの配信を読んで、720p 以下・2 Mbps 以下にして、TopazChat へ送る ffmpeg のコマンド。"""
    key = clean_key(key)
    if not key:
        raise ValueError("TopazChat の配信キーが、不正です")
    return [
        ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats",
        "-fflags", "nobuffer", "-flags", "low_delay",
        "-rtsp_transport", "tcp", "-i", f"rtsp://127.0.0.1:{local_rtsp_port}/{stream_path}",
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"scale=w=-2:h='trunc(min({MAX_HEIGHT},ih)/2)*2':flags=bicubic,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv",
        *video_args(encoder),
        "-pix_fmt", "yuv420p", "-force_key_frames", "expr:gte(t,n_forced*0.5)",
        "-c:a", "copy",
        "-f", "flv", "-flvflags", "no_duration_filesize", rtmp_url(key),
    ]
