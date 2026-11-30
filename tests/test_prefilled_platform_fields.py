"""Existing form values must be replaced even if the browser ignores select-all shortcuts."""
import os
import unittest
from unittest.mock import patch

from patchright.async_api import async_playwright

from uploader.meta_uploader.insgraph_uploader.main import _read_back_caption, _type_caption
from uploader.publish_timeout import PublishTimeoutBudget
from uploader.rednote_uploader.main import RednoteVideo
from uploader.tk_uploader.main_chrome import TiktokNote
from uploader.xiaohongshu_uploader.main import XiaoHongShuVideo
from uploader.youtube_uploader.main import YouTubeVideo, _fill_editable, _verify_editable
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

    async def test_blank_readback_rejects_author_whitespace(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("el => { el.style.whiteSpace = 'pre-wrap'; el.textContent = String.fromCharCode(10); }")
        self.assertEqual(await editor.inner_text(), "\n")
        with self.assertRaisesRegex(RuntimeError, "读回不一致"):
            await _verify_editable(self.page, "#editor", "", label="简介", multiline=True)
        with self.assertRaisesRegex(AssertionError, "回读不一致"):
            await _read_back_caption(
                editor, "", page=self.page, budget=PublishTimeoutBudget("Instagram", timeout_seconds=1)
            )

    async def test_single_newline_requires_authored_content(self):
        editor = self.page.locator("#editor")
        await editor.evaluate("el => el.innerHTML = '<p><br></p>'")
        with self.assertRaisesRegex(RuntimeError, "读回不一致"):
            await _verify_editable(self.page, "#editor", "\n", label="简介", multiline=True)
        with self.assertRaisesRegex(AssertionError, "回读不一致"):
            await _read_back_caption(
                editor, "\n", page=self.page, budget=PublishTimeoutBudget("Instagram", timeout_seconds=1)
            )
        await editor.evaluate("el => { el.style.whiteSpace = 'pre-wrap'; el.textContent = String.fromCharCode(10); }")
        await _verify_editable(self.page, "#editor", "\n", label="简介", multiline=True)
        self.assertEqual(await _read_back_caption(
            editor, "\n", page=self.page, budget=PublishTimeoutBudget("Instagram")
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
                        result = await _read_back_caption(editor, value, page=self.page, budget=budget)
                        self.assertEqual(result, value)
                    else:
                        await _fill_editable(self.page, "#editor", value, humanizer, multiline=True)
                        await _verify_editable(self.page, "#editor", value, label="简介", multiline=True)
