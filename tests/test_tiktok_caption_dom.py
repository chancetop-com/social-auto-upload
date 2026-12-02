"""TikTok caption readback and publish readiness on a local Chromium page."""

import os
import unittest
from html import escape
from unittest.mock import AsyncMock, patch

from patchright.async_api import async_playwright

from uploader.publish_timeout import PublishTimeoutBudget
from uploader.tk_uploader import main_chrome as tk_main
from uploader.tk_uploader.main_chrome import TiktokVideo


class TikTokCaptionDomTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        environment = patch.dict(os.environ, {"HUMANIZE": "0"})
        environment.start()
        self.addCleanup(environment.stop)
        playwright = await async_playwright().start()
        self.addAsyncCleanup(playwright.stop)
        browser = await playwright.chromium.launch(headless=True)
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page()
        self.page.set_default_timeout(2000)
        await self.page.set_content("""
            <div class="caption-textarea">
                <div class="public-DraftEditor-content" contenteditable="true"
                     style="white-space: pre-wrap"></div>
            </div>
            <button data-e2e="post_video_button" onclick="window.submitted = true">Post</button>
        """)
        self.editor = self.page.locator('[contenteditable]')
        self.video = TiktokVideo("", "demo.mp4", [], 0, None, no_publish=True)
        self.video.locator_base = self.page

    async def test_draft_blocks_preserve_blank_lines_spaces_and_mention_order(self):
        for caption in ("", "\n", "first\n", "\n\nfirst  ", "  first\n\nsecond\n"):
            with self.subTest(caption=caption):
                blocks = []
                for line in caption.split("\n"):
                    leaf = f'<span data-text="true">{escape(line)}</span>' if line else '<br data-text="true">'
                    blocks.append(f'<div data-block="true"><div><span>{leaf}</span></div></div>')
                await self.editor.evaluate("(el, html) => el.innerHTML = html", "".join(blocks))
                self.assertEqual(await self.video._read_topic_state(self.editor), (caption, []))

        await self.editor.evaluate("""el => {
            el.innerHTML = '<div data-block="true"><span class="mention" data-testid="mentionText">#one</span></div>'
                + '<div data-block="true"><br data-text="true"></div>'
                + '<div data-block="true"><span class="mention" data-testid="mentionText">#two</span></div>';
        }""")
        self.assertEqual(await self.video._read_topic_state(self.editor), ("#one\n\n#two", ["#one", "#two"]))

    async def test_soft_break_at_end_of_draft_leaf_has_one_rendering_newline(self):
        await self.editor.evaluate("""el => {
            el.innerHTML = '<div data-block="true"><span data-text="true"></span></div>';
            el.querySelector('span').textContent = 'first\\n\\n';
        }""")
        self.assertEqual(await self.video._read_topic_state(self.editor), ("first\n", []))

    async def test_readback_keeps_visible_text_outside_a_draft_block(self):
        await self.editor.evaluate("""el => {
            el.innerHTML = 'demo<div data-block="true"><br data-text="true"></div>';
        }""")
        text, _ = await self.video._read_topic_state(self.editor)
        self.assertIn("demo", text)

    async def test_other_editors_do_not_receive_the_video_caption(self):
        await self.page.set_content("""
            <div class="public-DraftEditor-content" contenteditable="true">other</div>
            <div class="caption-textarea"><div class="public-DraftEditor-content" contenteditable="true">demo</div></div>
        """)
        await self.video.fill_caption(self.page, "caption")
        self.assertEqual(await self.page.locator('[contenteditable]').all_inner_texts(), ["other", "caption"])

    async def test_fill_caption_waits_for_scoped_caption_container_instead_of_writing_other_editor(self):
        await self.page.set_content("""
            <div class="public-DraftEditor-content" contenteditable="true">other</div>
            <script>
                setTimeout(() => {
                    const wrapper = document.createElement('div');
                    wrapper.className = 'caption-textarea';
                    wrapper.innerHTML = '<div class="public-DraftEditor-content" contenteditable="true">demo</div>';
                    document.body.append(wrapper);
                }, 200);
            </script>
        """)
        await self.video.fill_caption(self.page, "caption")
        self.assertEqual(await self.page.locator('[contenteditable]').all_inner_texts(), ["other", "caption"])

    async def test_fill_caption_aborts_when_scoped_caption_container_never_mounts(self):
        await self.page.set_content("""
            <div class="public-DraftEditor-content" contenteditable="true">other</div>
        """)
        with (
            patch.object(tk_main, "_CAPTION_MOUNT_TIMEOUT_SECONDS", 0.3),
            self.assertRaisesRegex(RuntimeError, "配文编辑器未挂载"),
        ):
            await self.video.fill_caption(self.page, "caption")
        self.assertEqual(await self.page.locator('[contenteditable]').all_inner_texts(), ["other"])

    async def test_new_editor_cannot_change_the_scope_of_a_verified_caption(self):
        await self.video.fill_caption(self.page, "requested")
        await self.page.evaluate("""() => document.body.insertAdjacentHTML('beforeend',
            '<div class="public-DraftEditor-content" contenteditable="true">unrelated</div>')""")
        await self.video.wait_publish_ready(self.page)

    async def test_fast_click_rechecks_after_button_becomes_enabled_again(self):
        await self.video.fill_metadata(self.page)
        await self.page.evaluate("""() => {
            const button = document.querySelector('button');
            button.addEventListener('mouseenter', () => {
                button.disabled = true;
                setTimeout(() => {
                    document.querySelector('[contenteditable]').textContent = 'demo';
                    button.disabled = false;
                }, 250);
            }, {once: true});
        }""")
        budget = PublishTimeoutBudget("TikTok", timeout_seconds=3)
        with self.assertRaisesRegex(RuntimeError, "空配文"):
            await self.video.click_publish(self.page, deadline=budget)
        self.assertFalse(await self.page.evaluate("Boolean(window.submitted)"))

    async def test_native_actionability_check_submits_only_once(self):
        await self.video.fill_caption(self.page, "requested")
        await self.page.evaluate("""() => {
            window.submissions = [];
            document.querySelector('button').onclick = () =>
                window.submissions.push(document.querySelector('[contenteditable]').innerText);
        }""")
        with patch.object(self.page, "wait_for_url", AsyncMock()):
            await self.video.click_publish(self.page)
        self.assertEqual(await self.page.evaluate("window.submissions"), ["requested"])

    async def test_delayed_deletion_finishes_before_the_new_caption_is_typed(self):
        await self.editor.evaluate("""el => {
            el.textContent = 'demo';
            window.deletes = 0;
            el.addEventListener('beforeinput', event => {
                if (event.inputType !== 'deleteContentBackward') return;
                event.preventDefault();
                window.deletes++;
                setTimeout(() => el.replaceChildren(), 250);
            });
        }""")
        await self.video.fill_caption(self.page, "BitBrowser验收")
        self.assertEqual(await self.editor.inner_text(), "BitBrowser验收")
        self.assertEqual(await self.page.evaluate("window.deletes"), 1)

    async def test_empty_caption_clears_filename_added_during_media_processing(self):
        async def finish_media(page, **kwargs):
            await self.editor.evaluate("el => el.textContent = 'demo'")

        for hook in ("open_upload_page", "attach_media", "apply_options", "apply_cover", "apply_schedule"):
            setattr(self.video, hook, AsyncMock())
        self.video.wait_media_ready = finish_media
        await self.video._upload_on_page(self.page, managed=False, budget=None)
        self.assertEqual(await self.editor.text_content(), "")
        self.assertFalse(await self.page.evaluate("Boolean(window.submitted)"))

    async def test_repeated_prefill_stops_before_the_publish_click(self):
        await self.video.fill_metadata(self.page)
        await self.editor.evaluate("el => el.textContent = 'demo'")
        original_ready = self.video._publish_button_ready
        checks = 0

        async def refill_on_second_button_check(page):
            nonlocal checks
            checks += 1
            if checks == 2:
                await self.editor.evaluate("el => el.textContent = 'demo'")
            return await original_ready(page)

        budget = PublishTimeoutBudget("TikTok", timeout_seconds=5)
        with patch.object(self.video, "_publish_button_ready", refill_on_second_button_check):
            with self.assertRaisesRegex(RuntimeError, "空配文再次出现内容"):
                await self.video.click_publish(self.page, deadline=budget)
        self.assertFalse(await self.page.evaluate("Boolean(window.submitted)"))

    async def test_submit_pause_cannot_hide_a_changed_caption(self):
        for caption in ("", "requested"):
            with self.subTest(caption=caption):
                await self.video.fill_caption(self.page, caption)
                async def refill():
                    await self.editor.evaluate("el => el.textContent = 'demo'")

                humanizer = self.video._humanizer(self.page)
                budget = PublishTimeoutBudget("TikTok", timeout_seconds=3)
                with patch.object(humanizer, "before_submit", refill):
                    with self.assertRaisesRegex(RuntimeError, "配文"):
                        await self.video.click_publish(self.page, deadline=budget)
                self.assertFalse(await self.page.evaluate("Boolean(window.submitted)"))

    async def test_refill_on_publish_hover_stops_before_mouse_down(self):
        for enabled in ("0", "1"):
            with self.subTest(humanize=enabled), patch.dict(os.environ, {"HUMANIZE": enabled}):
                app = TiktokVideo("", "demo.mp4", [], 0, None)
                app.locator_base = self.page
                await app.fill_metadata(self.page)
                await self.page.evaluate("""() => {
                    document.querySelector('button').addEventListener('mouseenter', () => {
                        document.querySelector('[contenteditable]').textContent = 'demo';
                    }, {once: true});
                }""")
                budget = PublishTimeoutBudget("TikTok", timeout_seconds=10)
                with self.assertRaisesRegex(RuntimeError, "空配文"):
                    await app.click_publish(self.page, deadline=budget)
                self.assertFalse(await self.page.evaluate("Boolean(window.submitted)"))
