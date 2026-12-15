"""実機の試験用の、動く(色が、少しずつ変わる)ウィンドウ。止まった画面では、画面の取り込みが、フレームを出さないため。
  python tests/_tkanim.py <タイトル> <色(RRGGBB)> <幅> <高さ>"""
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
root.geometry(f"{w}x{h}+160+160")
r, g, b = int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)
frame = tk.Frame(root, bg="#" + color)
frame.pack(fill="both", expand=True)
state = {"n": 0}


def tick():
    state["n"] += 1
    d = 6 if state["n"] % 2 else 0                    # 毎回、ほんの少し、色を変える(見た目には、ほぼ同じ)
    frame.configure(bg="#%02x%02x%02x" % (min(255, r + d) if r > 128 else r, min(255, g + d) if g > 128 else g, min(255, b + d) if b > 128 else b))
    root.after(100, tick)


tick()
root.mainloop()
