"""実機の試験用の、色だけのウィンドウ(別のプロセスで開く。プロセスを終わらせれば、ウィンドウが閉じる)。
  python tests/_tkwin.py <タイトル> <色(RRGGBB)> <幅> <高さ> [<秒> <新しい幅> <新しい高さ>]   最後の 3 つは、その秒数のあとで、大きさを変える
  環境変数 TKWIN_RETITLE="秒|新しいタイトル;..." で、タイトルも、変えられる"""
import ctypes
import sys
import tkinter as tk

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # noqa: BLE001
    pass

title, color, w, h = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
root = tk.Tk()
root.title(title)
root.geometry(f"{w}x{h}+120+120")
root.configure(bg="#" + color)
frame = tk.Frame(root, bg="#" + color)
frame.pack(fill="both", expand=True)
if len(sys.argv) >= 8:
    secs, nw, nh = float(sys.argv[5]), int(sys.argv[6]), int(sys.argv[7])
    root.after(int(secs * 1000), lambda: root.geometry(f"{nw}x{nh}"))
import os
# 環境変数 TKWIN_RETITLE="秒|新しいタイトル;秒|新しいタイトル": その秒数のあとで、タイトルを変える(ブラウザのタブが、切り替わる場面を、まねる)
for item in filter(None, os.environ.get("TKWIN_RETITLE", "").split(";")):
    s, _, newtitle = item.partition("|")
    root.after(int(float(s) * 1000), lambda nt=newtitle: root.title(nt))
root.mainloop()
