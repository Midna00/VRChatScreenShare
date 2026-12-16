"""画面の使いやすさの直し(2026-12)が、戻らないことを確かめる。"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "ui" / "app.css").read_text(encoding="utf-8")


class UiuxLayoutTests(unittest.TestCase):
    def test_eq_sliders_paint_their_fill(self):
        # イコライザーのつまみの左側の塗りが、値に合わせて動く(前は 66% のままだった)
        render_eq = JS[JS.index("function renderEq()"):JS.index("$('#set-eq-preset').addEventListener")]
        self.assertIn("fillTrack(sl)", render_eq)
        self.assertIn("fillTrack(e.target)", JS[JS.index("$(`#eq-${i}`).addEventListener('input'"):])

    def test_long_selects_move_to_their_own_line(self):
        # 説明も値も長い選択は、値を次の行に出す(説明が 5 行に折れないように)
        for label in ("PC のスピーカー", "音を移す先", "曲の取得元", "画面のデザイン"):
            self.assertRegex(HTML, r'<label class="cell stack"><span class="cell-text"><span class="cell-label">' + re.escape(label))
        self.assertIn(".cell.stack > select { flex: 1 1 100%;", CSS)
        self.assertIn("flex: 0 1 auto; max-width: 62%;", CSS)        # 値の側は、中身の幅まで(名前を押しつぶさない)

    def test_link_steps_are_one_per_line(self):
        self.assertIn("#link-note { white-space: pre-line; }", CSS)
        self.assertIn("URL 欄を開く\\n② リンクを貼る(Ctrl+V)\\n③ 再生する(Enter)\\n", JS)

    def test_no_full_width_parentheses_in_ui(self):
        self.assertNotIn("（", HTML + JS)
        self.assertNotIn("）", HTML + JS)

    def test_record_and_youtube_have_different_icons(self):
        self.assertIn('href="#/settings/record"><span class="cell-icon"><svg class="ico"><use href="#i-rec"/>', HTML)
        self.assertIn('href="#/settings/youtube"><span class="cell-icon"><svg class="ico"><use href="#i-film"/>', HTML)


if __name__ == "__main__":
    unittest.main()
