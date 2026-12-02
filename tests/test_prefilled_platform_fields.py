"""Existing form values must be replaced even if the browser ignores select-all shortcuts."""
import os
import time
import unittest
from unittest.mock import patch

from patchright.async_api import async_playwright

from uploader.meta_uploader.insgraph_uploader.main import INSTAGRAM_CAPTION_EDITOR, _read_back_caption, _type_caption
from uploader.publish_timeout import PublishTimeoutBudget
from uploader.rednote_uploader.main import RednoteVideo
from uploader.tk_uploader.main_chrome import TiktokNote
from uploader.xiaohongshu_uploader.main import XiaoHongShuVideo
from uploader.youtube_uploader.main import YouTubeVideo, _fill_editable, _verify_editable
from utils.errors import PreSubmitTimeout
from utils.humanize import Humanizer


class PrefilledPlatformFieldTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        environment = patch.dict(os.environ, {"HUMANIZE": "0"})
        environment.start()
        self.addCleanup(environment.stop)
        pw = await async_playwright().start()
        self.addAsyncCleanup(pw.stop)
        browser = await pw.chromium.launch(headless=True)
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page()
        await self.page.set_content("""
            <script>
              document.addEventListener("keydown", e => {
                if ((e.ctrlKey || e.metaKey) && e.code === "KeyA") e.preventDefault();
              });
            </script>
            <div class="d-input"><input placeholder="Add a catchy title" value="draft"></div>
            <div id="editor" contenteditable="true">draft</div>
        """)

    async def test_titles_replace_an_existing_draft(self):
        title = self.page.locator("input")
        note = TiktokNote([], None, [], 0, None, title="NEW", no_publish=True)
        note.locator_base = self.page
        for app in (
            note,
            RednoteVideo("NEW", "demo.mp4", [], 0, None),
            XiaoHongShuVideo("NEW", "demo.mp4", [], 0, None),
        ):
            with self.subTest(platform=type(app).__name__):
                await title.fill("draft")
                if app is note:
                    await note.fill_metadata(self.page)
                else:
                    await app.fill_title(self.page)
                self.assertEqual(await title.input_value(), "NEW")

    async def test_truncated_title_stops_the_upload(self):
        await self.page.locator("input").evaluate("el => el.maxLength = 2")
        note = TiktokNote([], None, [], 0, None, title="NEW", no_publish=True)
        note.locator_base = self.page
        for app in (
            note,
            RednoteVideo("NEW", "demo.mp4", [], 0, None),
            XiaoHongShuVideo("NEW", "demo.mp4", [], 0, None),
        ):
            with self.subTest(platform=type(app).__name__):
                with self.assertRaisesRegex(RuntimeError, "标题回读不符"):
                    if app is note:
                        await note.fill_metadata(self.page)
                    else:
                        await app.fill_title(self.page)

    async def test_repost_source_replaces_a_prefilled_declaration(self):
        for cls in (RednoteVideo, XiaoHongShuVideo):
            with self.subTest(platform=cls.__name__):
                await self.page.set_content("""
                    <div class="d-modal self-shooting-contain">
                      <input placeholder="请输入媒体名称" value="old source">
                      <div class="dialog-footer"><button class="bg-red"
                        onclick="this.closest('.d-modal').hidden = true">确认</button></div>
                    </div>
                """)
                app = cls("Title", "demo.mp4", [], 0, None, repost_source="New source")
                await app._fill_repost_source(self.page, humanizer=Humanizer(self.page))
                self.assertEqual(await self.page.locator("input").input_value(), "New source")

    async def test_playlist_and_tags_replace_only_their_own_drafts(self):
        await self.page.locator("body").evaluate("""body => body.insertAdjacentHTML("beforeend",
            '<div id="create-playlist-form"><div id="textbox" contenteditable>old list</div></div>' +
            '<div id="tags-container"><input id="text-input" value="old tags"></div>')""")
        humanizer = Humanizer(self.page)
        app = YouTubeVideo("Title", "demo.mp4", ["one", "two"], None, playlist="New list")
        await app._fill_playlist_name(self.page, humanizer)
        await app._fill_tags(self.page, humanizer)
        self.assertEqual(await self.page.locator("#textbox").inner_text(), "New list")
        self.assertEqual(await self.page.locator("#text-input").input_value(), "one,two,")
        self.assertEqual(await self.page.locator("#editor").inner_text(), "draft")

    async def test_youtube_plain_description_does_not_inherit_draft_formatting(self):
        editor = self.page.locator("#editor")
        await self.page.add_style_tag(content=".bold { font-weight: bold; }")
        await self.page.evaluate("() => { document.execCommand = () => { throw new Error('unavailable'); }; }")
        for markup in ("<p><strong>draft</strong></p>", "<ul><li>draft</li></ul>",
                       '<span class="bold">draft</span>', '<strong style="display:contents">draft</strong>',
                       "<ol><li><em>draft</em></li></ol>"):
            with self.subTest(draft=markup):
                await editor.evaluate("(el, html) => el.innerHTML = html", markup)
                await _fill_editable(self.page, "#editor", "NEW", Humanizer(self.page), multiline=True)
                await _verify_editable(self.page, "#editor", "NEW", label="简介", multiline=True)
                self.assertEqual(await editor.locator("b, strong, i, em, li, .bold").count(), 0)

    async def test_youtube_clears_rich_draft_with_a_retained_hidden_hint(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("""el => {
            el.innerHTML = '<strong>draft</strong>';
            el.addEventListener('input', () => {
                if (!el.innerText.trim()) el.innerHTML = '<div><br></div><span hidden><b style="display:contents">hint</b></span>';
            });
        }""")
        await _fill_editable(self.page, "#editor", "NEW", Humanizer(self.page), multiline=True,
                             budget=PublishTimeoutBudget("YouTube", timeout_seconds=2))
        await _verify_editable(self.page, "#editor", "NEW", label="简介", multiline=True)

    async def test_youtube_waits_for_editor_to_exit_an_empty_list(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("""el => {
            el.innerHTML = '<ul><li>draft</li></ul>';
            el.addEventListener('keydown', event => {
                if (event.key !== 'Backspace' || el.textContent || !el.querySelector('li')) return;
                event.preventDefault();
                el.dataset.outdents = Number(el.dataset.outdents || 0) + 1;
                setTimeout(() => el.innerHTML = '<div><br></div>', 90);
            });
        }""")
        await _fill_editable(self.page, "#editor", "NEW", Humanizer(self.page), multiline=True)
        await _verify_editable(self.page, "#editor", "NEW", label="简介", multiline=True)
        self.assertEqual(await editor.get_attribute("data-outdents"), "1")
        self.assertEqual(await editor.locator("li").count(), 0)

    async def test_youtube_replaces_draft_when_editor_keeps_empty_paragraph(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("""el => {
            el.innerHTML = '<p>draft</p>';
            el.addEventListener('input', () => {
                if (!el.textContent) el.innerHTML = '<p><br></p>';
            });
        }""")
        await _fill_editable(self.page, "#editor", "NEW", Humanizer(self.page), multiline=True)
        await _verify_editable(self.page, "#editor", "NEW", label="简介", multiline=True)

    async def test_youtube_editor_round_trips_authored_lines(self):
        editor = self.page.locator("#editor")
        for mode in ("0", "1"):
            with patch.dict(os.environ, {"HUMANIZE": mode}):
                humanizer = Humanizer(self.page)
                for draft, value in (
                    ("draft", "a\n"),
                    ("<p>draft</p>", "\n"),
                    ("draft", "\nfirst\n\nlast\n\n"),
                ):
                    with self.subTest(mode=mode, draft=draft, value=value):
                        await editor.evaluate("(el, html) => el.innerHTML = html", draft)
                        await _fill_editable(self.page, "#editor", value, humanizer, multiline=True)
                        await _verify_editable(self.page, "#editor", value, label="简介", multiline=True)

    async def test_youtube_reads_visible_hashtag_and_trailing_paragraph(self):
        await self.page.locator("#editor").evaluate("""editor => {
            editor.innerHTML = '<p>text<a>#topic</a><span style="visibility:hidden">hint</span></p><p><br></p>';
        }""")
        await _verify_editable(self.page, "#editor", "text#topic\n", label="简介", multiline=True)

    async def test_youtube_reads_rendered_lines_in_an_existing_draft(self):
        for markup, expected in (
            ('<div style="text-transform:uppercase">#topic</div>\n<div>last</div>', "#TOPIC\nlast"),
            ('<div>first\nline</div><div><br></div>', "first line\n"),
            ('<div>first</div><div></div><div>last</div>', "first\nlast"),
            ('<div>first</div><div><span hidden>hint</span></div><div>last</div>', "first\nlast"),
        ):
            with self.subTest(markup=markup):
                await self.page.locator("#editor").evaluate("(el, html) => el.innerHTML = html", markup)
                await _verify_editable(self.page, "#editor", expected, label="简介", multiline=True)

    async def test_youtube_rejects_read_that_finishes_after_publish_budget(self):
        delayed = "el => new Promise(resolve => setTimeout(() => resolve(el.innerText), 400))"
        with patch("uploader.youtube_uploader.main._STUDIO_EDITOR_TEXT", delayed):
            with self.assertRaises(PreSubmitTimeout):
                await _verify_editable(
                    self.page, "#editor", "draft", label="简介", multiline=True,
                    budget=PublishTimeoutBudget("YouTube", timeout_seconds=0.15),
                )

    async def test_instagram_accepts_caption_updated_inside_last_poll_interval(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("el => setTimeout(() => el.replaceWith(el.cloneNode(true)), 25)")
        await self.page.evaluate("setTimeout(() => document.querySelector('#editor').textContent = 'ready', 80)")
        with patch("uploader.meta_uploader.insgraph_uploader.main.CAPTION_READBACK_TIMEOUT_MS", 160):
            result = await _read_back_caption(
                editor, "ready", budget=PublishTimeoutBudget("Instagram")
            )
        self.assertEqual(result, "ready")

    async def test_instagram_uses_fallback_when_lexical_marker_disappears(self):
        await self.page.set_content("""
            <div role="dialog"><div contenteditable="true" role="textbox">other</div>
            <div contenteditable="true" role="textbox" data-lexical-editor="true">draft</div></div>
        """)
        editor = self.page.get_by_role("dialog").locator(INSTAGRAM_CAPTION_EDITOR)
        self.assertEqual(await editor.inner_text(), "draft")
        await editor.evaluate("""el => setTimeout(() => {
            const next = el.cloneNode();
            next.removeAttribute('data-lexical-editor');
            next.textContent = 'ready';
            el.parentElement.replaceChildren(next);
        }, 60)""")
        self.assertEqual(await _read_back_caption(editor, "ready", budget=PublishTimeoutBudget("IG", timeout_seconds=0.5)),
                         "ready")

    async def test_instagram_accepts_caption_revealed_by_the_editor(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("""el => {
            el.innerHTML = 'caption<span hidden> ready</span>';
            setTimeout(() => el.firstElementChild.hidden = false, 80);
        }""")
        with patch("uploader.meta_uploader.insgraph_uploader.main.CAPTION_READBACK_TIMEOUT_MS", 160):
            result = await _read_back_caption(editor, "caption ready", budget=PublishTimeoutBudget("Instagram"))
        self.assertEqual(result, "caption ready")

    async def test_instagram_notices_rendered_changes_without_editor_mutation(self):
        await self.page.add_style_tag(content=".pending { visibility: hidden; }")
        editor = self.page.locator("#editor")
        await editor.evaluate("""el => {
            // Background tabs can suspend rendering callbacks.
            window.requestAnimationFrame = () => 0;
            el.innerHTML = 'caption<span class="pending"> ready</span>';
            setTimeout(() => document.styleSheets[0].deleteRule(0), 80);
        }""")
        result = await _read_back_caption(editor, "caption ready", budget=PublishTimeoutBudget("IG", timeout_seconds=0.18))
        self.assertEqual(result, "caption ready")

    async def test_instagram_shared_timeout_after_reading_a_stale_caption(self):
        with self.assertRaises(PreSubmitTimeout):
            await _read_back_caption(
                self.page.locator("#editor"), "new", budget=PublishTimeoutBudget("IG", timeout_seconds=0.15)
            )

    async def test_missing_editor_read_stops_within_publish_budget(self):
        self.page.set_default_timeout(2500)
        for platform in ("instagram", "youtube"):
            with self.subTest(platform=platform):
                budget = PublishTimeoutBudget(platform, timeout_seconds=0.12)
                started = time.monotonic()
                with self.assertRaises(PreSubmitTimeout):
                    if platform == "instagram":
                        await _read_back_caption(
                            self.page.locator("#missing"), "new", budget=budget
                        )
                    else:
                        await _verify_editable(
                            self.page, "#missing", "new", label="简介", multiline=True, budget=budget
                        )
                self.assertLess(time.monotonic() - started, 1)

    async def test_blank_readback_rejects_author_whitespace(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("el => { el.style.whiteSpace = 'pre-wrap'; el.textContent = String.fromCharCode(10); }")
        self.assertEqual(await editor.inner_text(), "\n")
        with self.assertRaisesRegex(RuntimeError, "读回不一致"):
            await _verify_editable(self.page, "#editor", "", label="简介", multiline=True)
        with (
            patch("uploader.meta_uploader.insgraph_uploader.main.CAPTION_READBACK_TIMEOUT_MS", 120),
            self.assertRaisesRegex(AssertionError, "回读不一致"),
        ):
            await _read_back_caption(
                editor, "", budget=PublishTimeoutBudget("Instagram", timeout_seconds=1)
            )

    async def test_single_newline_requires_authored_content(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("el => el.innerHTML = '<p><br></p>'")
        with self.assertRaisesRegex(RuntimeError, "读回不一致"):
            await _verify_editable(self.page, "#editor", "\n", label="简介", multiline=True)
        with (
            patch("uploader.meta_uploader.insgraph_uploader.main.CAPTION_READBACK_TIMEOUT_MS", 120),
            self.assertRaisesRegex(AssertionError, "回读不一致"),
        ):
            await _read_back_caption(
                editor, "\n", budget=PublishTimeoutBudget("Instagram", timeout_seconds=1)
            )
        await editor.evaluate("el => { el.style.whiteSpace = 'pre-wrap'; el.textContent = String.fromCharCode(10); }")
        await _verify_editable(self.page, "#editor", "\n", label="简介", multiline=True)
        self.assertEqual(await _read_back_caption(
            editor, "\n", budget=PublishTimeoutBudget("Instagram")
        ), "\n")

    async def test_public_editors_replace_or_remove_existing_text(self):
        editor = self.page.locator("#editor")
        humanizer = Humanizer(self.page)
        for platform in ("instagram", "youtube"):
            for value in ("new caption", ""):
                with self.subTest(platform=platform, value=value):
                    await editor.fill("draft")
                    if platform == "instagram":
                        await _type_caption(editor, value, humanizer)
                        budget = PublishTimeoutBudget("Instagram", timeout_seconds=1)
                        result = await _read_back_caption(editor, value, budget=budget)
                        self.assertEqual(result, value)
                    else:
                        await _fill_editable(self.page, "#editor", value, humanizer, multiline=True)
                        await _verify_editable(self.page, "#editor", value, label="简介", multiline=True)
