"""UI/UX 改修(ui/index.html, ui/app.js, ui/app.css)の仕様を静的に固定する契約テスト。

ブラウザや Node を使わず、Python 標準ライブラリだけで HTML・JS・CSS の構造と約束を検証する。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
HTML = (UI / "index.html").read_text(encoding="utf-8")
JS = (UI / "app.js").read_text(encoding="utf-8")
CSS = (UI / "app.css").read_text(encoding="utf-8")


def _extract_section(page_id: str) -> str:
    m = re.search(
        rf'<section\s+id="page-{re.escape(page_id)}"[^>]*>.*?</section>',
        HTML,
        re.S,
    )
    if not m:
        raise AssertionError(f"section #page-{page_id} not found")
    return m.group(0)


def _extract_js_block(start_pattern: str, end_pattern: str) -> str:
    m = re.search(start_pattern + r".*?" + end_pattern, JS, re.S)
    if not m:
        raise AssertionError(f"JS block not found: {start_pattern}")
    return m.group(0)


def _extract_css_rule(selector_pattern: str) -> str:
    m = re.search(selector_pattern + r"\s*\{([^}]*)\}", CSS, re.S)
    if not m:
        raise AssertionError(f"CSS rule not found: {selector_pattern}")
    return m.group(1)


class UxContractTests(unittest.TestCase):
    """UX 監査に基づく改修仕様 1〜13 の契約テスト。"""

    def test_01_quick_actions_structure_order_and_icons(self):
        """仕様1: 配信中の「すぐ使う操作」(#quick-actions)の配置・ボタン・アイコン・旧行削除を守る。"""
        live = re.search(r'<div id="view-live"[^>]*>.*?</section>', HTML, re.S).group(0)

        # 配置順序: 主リンクカード(.linkcard)の直後、低遅延カード(#rtsp-card)より前
        main_card = re.search(r'<div class="card linkcard">.*?</div>\s*\n', live, re.S)
        qa = re.search(r'<div[^>]*id="quick-actions"[^>]*>.*?</div>', live, re.S)
        rtsp = re.search(r'<div[^>]*id="rtsp-card"[^>]*>', live)
        self.assertIsNotNone(main_card)
        self.assertIsNotNone(qa)
        self.assertIsNotNone(rtsp)
        self.assertLess(main_card.end(), qa.start())
        self.assertLess(qa.end(), rtsp.start())

        qa_html = qa.group(0)
        mute_btn = re.search(r'<button[^>]*id="btn-mute"[^>]*>.*?</button>', qa_html, re.S)
        hide_btn = re.search(r'<button[^>]*id="btn-hide"[^>]*>.*?</button>', qa_html, re.S)
        self.assertIsNotNone(mute_btn)
        self.assertIsNotNone(hide_btn)

        # aria-pressed とアイコンを持ち、#btn-hide は初期 hidden
        for btn in (mute_btn.group(0), hide_btn.group(0)):
            self.assertIn("aria-pressed=", btn)
            self.assertIn("<svg", btn)
            self.assertIn("<use ", btn)
        self.assertRegex(hide_btn.group(0), r"<button[^>]*\bhidden\b")

        # 状態クラス・アイコン切替と <symbol> 定義
        defined_symbols = set(re.findall(r'<symbol\s+id="(i-[\w-]+)"', HTML))
        for sym in ("i-speaker", "i-speaker-off", "i-eye", "i-eye-off"):
            self.assertIn(sym, defined_symbols)

        ctrl = _extract_js_block(r"function renderLiveControls\(", r"\nasync function control\(")
        self.assertIn("is-muted", ctrl)
        self.assertIn("is-hidden", ctrl)
        self.assertIn("aria-pressed", ctrl)
        self.assertIn("#i-speaker-off", ctrl)
        self.assertIn("#i-speaker", ctrl)
        self.assertIn("#i-eye-off", ctrl)
        self.assertIn("#i-eye", ctrl)
        self.assertRegex(ctrl, r"hidden\s*=\s*!st\.can_hide")

        # 旧「緊急の操作」の行が HTML からなくなっている
        self.assertNotIn("緊急の操作", HTML)

    def test_02_stop_stream_two_step_arming(self):
        """仕様2: 配信停止(#btn-secondary)の 2 回押し(3.5 秒武装・文言・トースト・キャンセル即実行・解除)を守る。"""
        self.assertRegex(HTML, r'<button[^>]*id="btn-secondary"[^>]*>')

        action_bar = _extract_js_block(r"function renderActionBar\(", r"\nlet lastLogSig")
        self.assertRegex(action_bar, r"phase\s*!==\s*'live'[\s\S]*?stopArmedUntil\s*=\s*0")
        self.assertIn("本当に止める", action_bar)
        self.assertIn("armed", action_bar)
        self.assertIn("キャンセル", action_bar)

        stop_handler = _extract_js_block(
            r"\$\('#btn-secondary'\)\.addEventListener\('click'",
            r"\$\('#btn-selftest'\)",
        )
        self.assertIn("phase === 'live'", stop_handler)
        self.assertIn("3500", stop_handler)
        self.assertIn("toast(", stop_handler)
        self.assertIn("'/api/stop'", stop_handler)
        self.assertIn(".btn.secondary.armed", CSS)

    def test_03_lock_notes_on_locked_pages_and_audio_partial_lock(self):
        """仕様3: 配信中に変更不可の 9 ページに .lock-note(notice warn) があり、音声ページ全体はロックしないことを守る。"""
        expected_locked_pages = [
            "quality",
            "video",
            "window",
            "record",
            "hotkeys",
            "share",
            "music",
            "profiles",
            "audio",
        ]
        expected_unlocked_pages = ["home", "settings", "parts", "diag", "help", "links"]

        for pid in expected_locked_pages:
            sec = _extract_section(pid)
            notes = re.findall(r'<[^>]*class="[^"]*\block-note\b[^"]*"[^>]*>', sec)
            self.assertEqual(len(notes), 1, f"#page-{pid} に .lock-note が 1 件必要")
            self.assertIn("notice", notes[0])
            self.assertIn("warn", notes[0])
            self.assertRegex(notes[0], r"\bhidden\b")

        for pid in expected_unlocked_pages:
            sec = _extract_section(pid)
            self.assertNotIn("lock-note", sec, f"#page-{pid} には .lock-note を置かない")

        # 音声ページ全体はロックせず、#adv-audio のみをロックする
        audio_sec = _extract_section("audio")
        fs = re.search(r'<fieldset[^>]*id="adv-audio"[^>]*>.*?</fieldset>', audio_sec, re.S)
        self.assertIsNotNone(fs)
        before_fs = audio_sec[: fs.start()]
        self.assertIn('id="set-audio"', before_fs)
        self.assertIn('id="mixer"', before_fs)
        self.assertIn("lock-note", before_fs)
        self.assertNotIn('id="set-audio"', fs.group(0))
        self.assertNotIn('id="mixer"', fs.group(0))

        # renderAdvanced が .lock-note を配信中だけ表示する
        adv = _extract_js_block(r"function renderAdvanced\(", r"\nfunction renderAudioPage\(")
        self.assertRegex(adv, r"\$\$\('\.lock-note'\)\.forEach\([^)]*=>\s*\{[^}]*\.hidden\s*=\s*!locked")

    def test_04_settings_ia_groups_summaries_and_stack_icon(self):
        """仕様4: サイドバーと設定一覧の 4 グループ 12 ページ一致・現在値サマリー・設定セットの #i-stack アイコンを守る。"""
        sidebar = re.search(r'<nav id="sidebar".*?</nav>', HTML, re.S).group(0)
        settings_page = _extract_section("settings")

        side_heads = re.findall(r'<div class="side-head">([^<]+)</div>', sidebar)
        page_heads = re.findall(r'<h2 class="group-title[^"]*">([^<]+)</h2>', settings_page)
        expected_groups = ["基本", "映し方", "記録と操作", "サポート"]
        self.assertEqual(side_heads, expected_groups)
        self.assertEqual(page_heads, expected_groups)

        # 同じ 12 ページが同じ順序・同じグループ割当で並んでいること
        def parse_sidebar_groups():
            tokens = re.findall(
                r'<div class="side-head">([^<]+)</div>|href="#/settings/(\w+)"',
                sidebar,
            )
            groups, cur = [], None
            for head, page in tokens:
                if head:
                    cur = (head, [])
                    groups.append(cur)
                elif cur is not None:
                    cur[1].append(page)
            return groups

        def parse_settings_groups():
            tokens = re.findall(
                r'<h2 class="group-title[^"]*">([^<]+)</h2>|href="#/settings/(\w+)"',
                settings_page,
            )
            groups, cur = [], None
            for head, page in tokens:
                if head:
                    cur = (head, [])
                    groups.append(cur)
                elif cur is not None:
                    cur[1].append(page)
            return groups

        s_groups = parse_sidebar_groups()
        p_groups = parse_settings_groups()
        self.assertEqual(s_groups, p_groups)
        all_pages = [p for _, pages in s_groups for p in pages]
        self.assertEqual(len(all_pages), 13)                          # 12 ページ + プライバシー
        self.assertEqual(len(set(all_pages)), 13)
        self.assertIn("privacy", all_pages)

        # 設定一覧の現在値 ID と renderSummaries での更新
        summaries = _extract_js_block(r"function renderSummaries\(", r"\nlet stopArmedUntil")
        for vid in ("val-window", "val-record", "val-hotkeys", "val-profiles"):
            self.assertIn(f'id="{vid}"', settings_page)
            self.assertIn(f"#{vid}", summaries)

        # 設定セットは #i-stack、ナビバーの設定ボタンは #i-sliders で区別
        self.assertIn('<symbol id="i-stack"', HTML)
        self.assertRegex(sidebar, r'href="#/settings/profiles"[^>]*><svg[^>]*><use href="#i-stack"')
        self.assertRegex(settings_page, r'href="#/settings/profiles"[^>]*>.*?<use href="#i-stack"')
        self.assertRegex(
            HTML,
            re.compile(r'id="home-profile-row"[^>]*>.*?<use href="#i-stack"', re.S),
        )
        self.assertRegex(HTML, r'id="nav-settings"[^>]*><svg[^>]*><use href="#i-sliders"')

    def test_05_home_idle_elements_and_feature_chips(self):
        """仕様5: ホーム(待機)のリード文・ウィンドウ不可案内・一覧更新・機能チップ・設定セット行非表示・エラー案内を守る。"""
        idle_html = re.search(r'<div id="view-idle"[^>]*>.*?<!-- ② 配信中 -->', HTML, re.S).group(0)

        lead = re.search(r'<p class="lead">([^<]+)</p>', idle_html)
        self.assertIsNotNone(lead)
        self.assertIn("リンクが自動でコピーされます", lead.group(1))

        for el_id in (
            "window-blocked-note",
            "btn-refresh-windows",
            "feature-chips",
            "home-profile-row",
            "idle-error-actions",
        ):
            self.assertIn(f'id="{el_id}"', idle_html)

        render_idle = _extract_js_block(r"function renderIdle\(", r"\nfunction renderLive\(")
        self.assertIn("#idle-error-actions", render_idle)
        self.assertIn("#btn-refresh-windows", render_idle)
        self.assertIn("#window-blocked-note", render_idle)
        self.assertIn("canWaitForWindow()", render_idle)
        self.assertIn("renderFeatureChips()", render_idle)

        # 機能チップ: 録画オン・リプレイ・映像を補正中・ホットキーをリンクで出す
        chips_fn = _extract_js_block(r"function renderFeatureChips\(", r"\nfunction canWaitForWindow\(")
        for label in ("録画オン", "リプレイ", "映像を補正中", "ホットキー"):
            self.assertIn(label, chips_fn)
        self.assertIn("#/settings/", chips_fn)

        # 保存した設定セットがないときは #home-profile-row を隠す
        profiles_fn = _extract_js_block(r"function renderProfiles\(", r"\n/\* ---------------- ウィンドウ配信")
        self.assertRegex(profiles_fn, r"\$\('#home-profile-row'\)\.hidden\s*=\s*profileItems\.length\s*===\s*0")

    def test_06_test_video_mode_chip_and_exit_button(self):
        """仕様6: テスト映像モード(#test-chip)に案内と #btn-exit-test(押下で source='monitor')があることを守る。"""
        chip = re.search(r'<div id="test-chip"[^>]*>.*?</div>', HTML, re.S)
        self.assertIsNotNone(chip)
        self.assertIn("テスト映像", chip.group(0))
        self.assertIn('id="btn-exit-test"', chip.group(0))
        self.assertRegex(
            JS,
            r"\$\('#btn-exit-test'\)\.addEventListener\('click'[^;]*settings\.source\s*=\s*'monitor'",
        )

    def test_07_live_health_hk_warn_selftest_and_avpro_note(self):
        """仕様7: 配信中の映像状態(#live-health)・ホットキー警告・配信中接続テスト・AVPro 注記を守る。"""
        live_html = re.search(r'<div id="view-live"[^>]*>.*?</section>', HTML, re.S).group(0)
        for el_id in ("live-health", "live-stats", "live-stats-sub", "hk-warn", "btn-live-selftest"):
            self.assertIn(f'id="{el_id}"', live_html)
        self.assertRegex(live_html, r'id="live-health"[^>]*data-level="check"')

        ctrl = _extract_js_block(r"function renderLiveControls\(", r"\nasync function control\(")
        # 15 秒経過、速度 0.92 未満、直近 12 秒で欠け 30 以上
        self.assertRegex(ctrl, r"elapsed[^\n;]*>\s*15")
        self.assertIn("0.92", ctrl)
        self.assertIn("12000", ctrl)
        self.assertRegex(ctrl, r"recentDrop\s*>=\s*30")
        for lv in ("'check'", "'ok'", "'warn'"):
            self.assertIn(lv, ctrl)
        self.assertIn("$('#live-health').dataset.level", ctrl)
        self.assertIn("$('#live-stats').textContent", ctrl)
        self.assertIn("$('#live-stats-sub').textContent", ctrl)

        # ホットキー登録失敗の警告と接続テスト
        live_fn = _extract_js_block(r"function renderLive\(", r"\nlet lastRtspChanges")
        self.assertIn("$('#hk-warn').hidden", live_fn)
        self.assertIn("AVPro", live_fn)

        selftest_handler = _extract_js_block(
            r"\$\('#btn-live-selftest'\)\.addEventListener\('click'",
            r"\$\('#btn-retry-conn'\)",
        )
        self.assertIn("go('diag')", selftest_handler)
        self.assertIn("runDiagnosis", selftest_handler)                  # 配信中の診断(自動診断)を、始めて、診断のページへ

    def test_08_window_stream_page_follow_rules_details_and_danger(self):
        """仕様8: ウィンドウ配信ページの #follow-rules-wrap・details.rule-adv・削除 .danger・#btn-rule-sel 表示条件を守る。"""
        win_sec = _extract_section("window")
        self.assertIn('id="follow-rules-wrap"', win_sec)
        self.assertRegex(win_sec, r'<button[^>]*id="btn-rule-sel"[^>]*\bhidden\b')

        win_fn = _extract_js_block(r"function renderWindowPage\(", r"\nfunction renderFollowChip\(")
        self.assertRegex(win_fn, r"\$\('#follow-rules-wrap'\)\.hidden\s*=\s*settings\.window_follow\s*===\s*false")
        self.assertRegex(win_fn, r"\$\('#btn-rule-sel'\)\.hidden\s*=\s*!\([^)]*settings\.source\s*===\s*'window'")
        self.assertIn("createElement('details')", win_fn)
        self.assertIn("'rule-adv'", win_fn)
        self.assertIn("adv.open = !!r.title", win_fn)
        self.assertIn("'danger'", win_fn)

        danger_rule = _extract_css_rule(r"\.btn\.danger")
        self.assertIn("var(--red)", danger_rule)

    def test_09_profiles_delete_requires_two_clicks(self):
        """仕様9: 設定セットの削除が 2 回押し(3.5 秒で復帰)かつ .btn.danger であることを守る。"""
        profiles_fn = _extract_js_block(r"function renderProfiles\(", r"\n/\* ---------------- ウィンドウ配信")
        self.assertIn("btn small danger", profiles_fn)
        self.assertIn("もう一度押すと削除", profiles_fn)
        self.assertIn("3500", profiles_fn)
        self.assertIn("'/api/profiles/delete'", profiles_fn)

    def test_10_accessibility_radio_mixer_offline_touch_and_text3(self):
        """仕様10: ラジオの矢印移動/roving・ミキサー aria-label・オフライン inert/フォーカス・最小高さ・--text-3 排除を守る。"""
        # ラジオグループのキーボード移動と roving tabindex
        self.assertIn("function bindRadioGroup(", JS)
        self.assertIn("function syncRoving(", JS)
        self.assertIn("bindRadioGroup($('#seg-source'))", JS)
        self.assertIn("bindRadioGroup($('#seg-preset'))", JS)
        self.assertIn("syncRoving($('#seg-source'))", JS)
        self.assertIn("syncRoving($('#seg-preset'))", JS)

        radio_fn = _extract_js_block(r"function bindRadioGroup\(", r"\n/\*\* select")
        for key in ("ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"):
            self.assertIn(key, radio_fn)
        self.assertIn("tabIndex", radio_fn)

        # ミキサーの行はアプリ名つき aria-label
        mixer_fn = _extract_js_block(r"function renderMixer\(", r"\nlet mixTimers")
        self.assertRegex(mixer_fn, r"slider\.setAttribute\('aria-label',\s*`\$\{a\.name\}")
        self.assertRegex(mixer_fn, r"mute\.setAttribute\('aria-label',[^;]*\$\{a\.name\}")

        # #offline の inert とフォーカス移動
        self.assertIn('id="btn-retry-conn"', HTML)
        offline_fn = _extract_js_block(r"function setOffline\(", r"\nfunction fastPoll\(")
        self.assertIn("$('#stage').inert = on", offline_fn)
        self.assertIn("$('#sidebar').inert = on", offline_fn)
        self.assertIn("$('#btn-retry-conn').focus()", offline_fn)

        # .btn.small の min-height >= 2.8571rem
        small_rule = _extract_css_rule(r"\.btn\.small")
        m_mh = re.search(r"min-height:\s*([0-9.]+)rem", small_rule)
        self.assertIsNotNone(m_mh)
        self.assertGreaterEqual(float(m_mh.group(1)), 2.8571)

        # .footnote.about と .lyric-status は --text-3 を使わない
        self.assertNotIn("--text-3", _extract_css_rule(r"\.footnote\.about"))
        self.assertNotIn("--text-3", _extract_css_rule(r"\.lyric-status"))

    def test_11_hotkey_input_placeholders_and_toasts(self):
        """仕様11: ホットキー欄のフォーカス/ブラー時 placeholder・無効キー案内トースト・重複移動トーストを守る。"""
        hk_block = _extract_js_block(r"HK_NAMES\.forEach\(", r"\n\$\$\('\[data-clear\]'\)")
        self.assertRegex(hk_block, r"addEventListener\('focus'[^\n]*placeholder\s*=\s*'キーを押す…'")
        self.assertRegex(hk_block, r"addEventListener\('blur'[^\n]*placeholder\s*=\s*'なし'")
        # 修飾キーなしの無効キーで案内トースト
        self.assertRegex(hk_block, r"if\s*\(!combo\)[\s\S]*?toast\(")
        # 重複キーを別操作から外したらトースト
        self.assertRegex(hk_block, r"delete settings\.hotkeys\[o\][\s\S]*?toast\(")

    def test_12_failure_notifications_toast(self):
        """仕様12: scheduleSave(409 以外)・コピー系・サウンド設定・待機の画像を黒に戻すの失敗時 toast を守る。"""
        save_fn = _extract_js_block(r"function scheduleSave\(", r"\n/\* ---------------- ユーティリティ")
        self.assertIn("!== 409", save_fn)
        self.assertIn("toastErr(res.error)", save_fn)          # 失敗は、長く出す toastErr
        self.assertRegex(save_fn, r"catch[\s\S]*?toast(?:Err)?\(")

        for pattern in (
            r"const openSound\s*=[\s\S]*?if\s*\(!r\.ok\)\s*toast(?:Err)?\(",
            r"\$\('#btn-idle-clear'\)[\s\S]*?else\s+toast(?:Err)?\(",
            r"\$\('#btn-copy-topaz'\)[\s\S]*?コピーできませんでした",
            r"\$\('#btn-copy-rtsp'\)[\s\S]*?コピーできませんでした",
            r"async function copyMain\(\)[\s\S]*?else\s+toast(?:Err)?\(",
            r"b\.onclick\s*=\s*async[\s\S]*?else\s+toast(?:Err)?\(",
        ):
            self.assertRegex(JS, pattern)

    def test_13_copy_done_terminology_unified(self):
        """仕様13: コピー完了のボタン文言を「✓ コピー済み」に統一し、「コピーしました」を残さないことを守る。"""
        self.assertNotIn("コピーしました", HTML)
        self.assertGreaterEqual(JS.count("✓ コピー済み"), 4)

        # JS 内の「コピーしました」はコメントまたは toast(...) の引数のみ(ボタン文言として使わない)
        for i, line in enumerate(JS.splitlines(), 1):
            if "コピーしました" not in line:
                continue
            code_part = line.split("//", 1)[0]
            if "コピーしました" not in code_part:
                continue
            # toast(...) 呼び出しを除いた残りに「コピーしました」が残らないこと
            without_toast = re.sub(r"toast\([^)]*\)", "", code_part)
            self.assertNotIn(
                "コピーしました",
                without_toast,
                f"ui/app.js:{i} に toast 以外の「コピーしました」が残っている: {line.strip()}",
            )

    def test_14_csp_invariants_preserved(self):
        """制約: 改修後も CSP(インライン style 禁止・innerHTML テンプレート禁止・外部 URL 禁止)を守る。"""
        self.assertNotRegex(HTML, r"\sstyle\s*=")
        self.assertNotIn("innerHTML = `", JS)
        for text in (HTML, CSS):
            self.assertNotRegex(text, r"https?://(?!www\.w3\.org)")


if __name__ == "__main__":
    unittest.main()
