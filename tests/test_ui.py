"""画面(ui/)の、静的な整合性の検査。ブラウザなしで、壊れやすい約束(ID・アイコン・ページの対応・CSP・色の定義)を守っているか見る。"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
HTML = (UI / "index.html").read_text(encoding="utf-8")
JS = (UI / "app.js").read_text(encoding="utf-8")
CSS = (UI / "app.css").read_text(encoding="utf-8")
sys.path.insert(0, str(ROOT))


class UiIntegrityTests(unittest.TestCase):
    def html_ids(self):
        return re.findall(r'\bid="([^"]+)"', HTML)

    def test_ids_are_unique(self):
        ids = self.html_ids()
        dup = sorted({i for i in ids if ids.count(i) > 1})
        self.assertEqual(dup, [])

    def test_every_id_the_script_uses_exists_in_the_page(self):
        used = set()
        for m in re.finditer(r"\$\$?\(\s*[`'\"]([^`'\"]+)[`'\"]", JS):
            sel = m.group(1)
            if "${" in sel:
                continue
            used.update(re.findall(r"#([A-Za-z][\w-]*)", sel))
        ids = set(self.html_ids())
        # スクリプトが、あとから作る要素(ミキサーの行など)は、含まれない(id を使わないため)
        self.assertEqual(sorted(used - ids), [])

    def test_icons_used_are_defined(self):
        defined = set(re.findall(r'<symbol id="(i-[\w-]+)"', HTML))
        used = set(re.findall(r'href="#(i-[\w-]+)"', HTML)) | set(re.findall(r"'#(i-[\w-]+)'", JS))
        self.assertEqual(sorted(used - defined), [])
        self.assertTrue(defined)

    def test_every_route_link_points_to_a_page(self):
        pages = set(re.findall(r'<section id="page-([\w-]+)"', HTML))
        targets = set()
        for h in re.findall(r'href="#/([^"]*)"', HTML):
            parts = [p for p in h.split("/") if p]
            targets.add("home" if not parts else (parts[1] if parts[0] == "settings" and len(parts) > 1 else parts[0]))
        self.assertEqual(sorted(targets - pages), [])
        # スクリプトのページ一覧と、HTML のページが、一致している
        js_pages = set(re.findall(r"'([a-z]+)'", re.search(r"const PAGES = \[(.*?)\];", JS, re.S).group(1)))
        self.assertEqual(js_pages, pages)

    def test_sidebar_and_settings_list_cover_the_same_pages(self):
        side = set(re.findall(r'class="side-item" href="#/settings/(\w+)"', HTML))
        listed = set(re.findall(r'<a class="cell nav" href="#/settings/(\w+)"', re.search(r'<section id="page-settings".*?</section>', HTML, re.S).group(0)))
        self.assertEqual(side, listed)

    def test_page_complies_with_the_content_security_policy(self):
        # CSP: style-src 'self' / script-src 'self'。インラインの style・script・イベント属性・外部の読み込みは、使えない
        self.assertNotRegex(HTML, r"\sstyle\s*=")
        self.assertNotIn("<style", HTML)
        self.assertNotRegex(HTML, r"\son[a-z]+\s*=")
        self.assertEqual(re.findall(r"<script[^>]*>", HTML), ['<script src="/app.js">'])
        for text in (HTML, CSS):
            self.assertNotRegex(text, r"https?://(?!www\.w3\.org)")
        self.assertNotIn("innerHTML = `", JS)

    def test_every_css_variable_used_is_defined(self):
        defined = set(re.findall(r"(--[\w-]+)\s*:", CSS))
        used = set(re.findall(r"var\((--[\w-]+)", CSS))
        self.assertEqual(sorted(used - defined), [])

    def test_accessibility_basics(self):
        self.assertIn('lang="ja"', HTML)
        self.assertIn('name="viewport"', HTML)
        for m in re.finditer(r'<button[^>]*class="nav-btn[^"]*"[^>]*>', HTML):
            self.assertIn("aria-label", m.group(0))          # アイコンだけのボタンには、名前がある
        self.assertIn("prefers-reduced-motion", CSS)
        self.assertIn("prefers-color-scheme: dark", CSS)
        self.assertIn("prefers-contrast", CSS)
        self.assertIn("forced-colors", CSS)
        self.assertIn(":focus-visible", CSS)
        # 切り替え(スイッチ)は、すべて role="switch"
        for m in re.finditer(r'<input[^>]*type="checkbox"[^>]*>', HTML):
            self.assertIn('role="switch"', m.group(0))

    def test_touch_targets_are_at_least_44px_equivalent(self):
        # 基準の文字サイズは 13〜22px。min-height が 2.7rem 以上(13px で約 35px、14.5px で約 39px)ではなく、主要な行は 3.2857rem(14px で 46px)
        self.assertIn("min-height: 3.2857rem", CSS)


if __name__ == "__main__":
    unittest.main()
