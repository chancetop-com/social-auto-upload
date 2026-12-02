"""Instagram 替代文字（alt text）的 A/B 层回归：CLI 静态校验与 fake 控制件。

A 层零浏览器：``--alt-text`` 只在 ``upload-note`` 注册、可重复、条数与长度校验
全部在启动浏览器前以退出码 2 失败（spec §3.1、§3.3）。
B 层通过注入 fake 控制件驱动 ``_apply_options``，验证顺序、回读比较与失败分类。
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import sau_cli
from tests.fakes_clock import FakeClock
from uploader import publish_timeout
from uploader.meta_uploader.insgraph_uploader.controls import alt_text
from uploader.meta_uploader.insgraph_uploader.controls.alt_text import AltTextControl
from uploader.meta_uploader.insgraph_uploader.main import InstagramUploader
from uploader.meta_uploader.insgraph_uploader.options import (
    ENTRY_MISSING,
    MISMATCH,
    PRESENT,
    SET,
    UNSUPPORTED,
    InstagramPublishOptions,
    OptionMismatchError,
)


class InstagramAltTextParserTests(unittest.TestCase):
    """A 层：flag 注册范围、可重复性、未传为 None、条数与长度静态校验。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.images = []
        for index in range(2):
            image = self.folder / f'{index}.png'
            image.touch()
            self.images.append(image)
        self.video = self.folder / 'video.mp4'
        self.video.touch()

    def _parse(self, *argv):
        return sau_cli.build_parser().parse_args(['instagram', *argv])

    def _note_args(self, *images, alt_texts=(), title='caption'):
        argv = ['upload-note', '--account', 'creator', '--title', title,
                '--images', *[str(image) for image in images]]
        for text in alt_texts:
            argv.extend(['--alt-text', text])
        return argv

    def test_alt_text_is_repeatable_on_upload_note(self):
        args = self._parse(
            *self._note_args(*self.images, alt_texts=('第一张图的描述', '第二张图的描述'))
        )
        self.assertEqual(args.alt_text, ['第一张图的描述', '第二张图的描述'])

    def test_upload_video_does_not_expose_alt_text(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            self._parse(
                'upload-video', '--account', 'creator', '--file', str(self.video),
                '--title', 'caption', '--alt-text', '不该出现',
            )
        self.assertEqual(ctx.exception.code, 2)
        # 视频命令即使不传该参数也能正常解析，证明只是未注册而非全局禁用。
        args = self._parse(
            'upload-video', '--account', 'creator', '--file', str(self.video),
            '--title', 'caption',
        )
        self.assertIsNone(getattr(args, 'alt_text', None))

    def test_valid_counts_pass_validation_through_cli(self):
        from unittest.mock import AsyncMock, patch

        cases = (
            (self.images[:1], ('单图描述',)),
            (self.images[:2], ('第一张图的描述', '第二张图的描述')),
        )
        for images, alt_texts in cases:
            with self.subTest(alt_texts=alt_texts):
                upload = AsyncMock(return_value={'status': 'published'})
                with patch.object(InstagramUploader, 'upload', upload), \
                        contextlib.redirect_stdout(io.StringIO()):
                    code = sau_cli.main(
                        ['instagram', *self._note_args(*images, alt_texts=alt_texts)]
                    )
                # 条数合法时必须进入发布流程，而不是被静态校验挡住。
                self.assertEqual(code, 0)
                upload.assert_awaited_once()

    def test_invalid_counts_fail_with_exit_2_before_browser(self):
        cases = (
            ('数量不符', self.images, ('只有一条',)),
            ('空串', self.images[:1], ('',)),
            ('纯空白', self.images[:1], ('   ',)),
            ('混合列表含纯空白', self.images[:2], ('ok', '  ')),
            ('超长', self.images[:1], ('x' * 1001,)),
        )
        for label, images, alt_texts in cases:
            with self.subTest(label=label):
                from unittest.mock import AsyncMock, patch

                upload = AsyncMock(return_value={'status': 'published'})
                with patch.object(InstagramUploader, 'upload', upload), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    code = sau_cli.main(
                        ['instagram', *self._note_args(*images, alt_texts=alt_texts)]
                    )
                self.assertEqual(code, 2)
                upload.assert_not_awaited()


class _FakeAltTextControl:
    """最小替代文字控制件：按预置序列返回回读值，并记录 set 的请求顺序。"""

    def __init__(self, reads=(), *, presence='present'):
        self._reads = list(reads)
        self.presence = presence
        self.calls = []
        self.sets = []

    async def resolve(self):
        self.calls.append('resolve')
        return self.presence

    async def read(self):
        self.calls.append('read')
        if not self._reads:
            return None
        return self._reads.pop(0) if len(self._reads) > 1 else self._reads[0]

    async def set(self, requested):
        self.calls.append('set')
        self.sets.append(list(requested))



class InstagramAltTextPipelineTests(unittest.TestCase):
    """B 层：fake 控制件经 ``_apply_options`` 覆盖 spec §7.2 B9。"""

    def _app(self, options, *, folder, image_count=1):
        images = [str(Path(folder) / f'{index}.png') for index in range(image_count)]
        return InstagramUploader(
            'unused.json', title='caption', image_files=images, options=options,
            result_file=Path(folder) / 'result.json',
        )

    def _apply(self, app, controls):
        return asyncio.run(
            app._apply_options(
                page=None, budget=app.start_publish_budget(), controls=controls
            )
        )

    def test_single_image_one_alt_text_is_set(self):
        with tempfile.TemporaryDirectory() as folder:
            app = self._app(InstagramPublishOptions(alt_texts=('单图描述',)), folder=folder)
            control = _FakeAltTextControl([[], ['单图描述']])
            self._apply(app, {'alt_text': control})
            self.assertEqual(control.sets, [['单图描述']])
            self.assertEqual(
                app.result['options']['alt_text'],
                {'requested': ['单图描述'], 'applied': ['单图描述'], 'status': SET},
            )

    def test_carousel_keeps_images_order(self):
        with tempfile.TemporaryDirectory() as folder:
            requested = ('第一张图的描述', '第二张图的描述')
            app = self._app(
                InstagramPublishOptions(alt_texts=requested), folder=folder, image_count=2
            )
            control = _FakeAltTextControl([[], list(requested)])
            self._apply(app, {'alt_text': control})
            # 传给 set 的顺序必须与 --images 顺序一致，不能重排或串行化。
            self.assertEqual(control.sets, [list(requested)])
            self.assertEqual(app.result['options']['alt_text']['applied'], list(requested))
            self.assertEqual(app.result['options']['alt_text']['status'], SET)

    def test_reordered_readback_is_mismatch(self):
        with tempfile.TemporaryDirectory() as folder:
            requested = ('第一张图的描述', '第二张图的描述')
            app = self._app(
                InstagramPublishOptions(alt_texts=requested), folder=folder, image_count=2
            )
            control = _FakeAltTextControl([[], list(reversed(requested))])
            with self.assertRaisesRegex(RuntimeError, 'alt_text=mismatch'):
                self._apply(app, {'alt_text': control})
            self.assertEqual(
                app.result['options']['alt_text'],
                {
                    'requested': list(requested),
                    'applied': list(reversed(requested)),
                    'status': MISMATCH,
                },
            )

    def test_value_lost_on_collapse_fails_the_carousel_readback(self):
        requested = ('第一张图', '第二张图')
        fields = [_FakeInput(), _FakeInput()]

        class _DropsSecondValue(_StubAltTextControl):
            async def _collapse(self):
                await super()._collapse()
                fields[1].value = ''

        with tempfile.TemporaryDirectory() as folder:
            app = self._app(
                InstagramPublishOptions(alt_texts=requested), folder=folder, image_count=2
            )
            control = _DropsSecondValue(fields, image_count=2)
            with self.assertRaisesRegex(RuntimeError, 'alt_text=mismatch'):
                self._apply(app, {'alt_text': control})
            self.assertEqual(app.result['options']['alt_text']['applied'], ['第一张图', ''])
            self.assertEqual((control.opens, control.closes), (2, 2))

    def test_partial_input_count_records_observed_values(self):
        class _PartialControl(_FakeAltTextControl):
            async def set(self, requested):
                raise OptionMismatchError(
                    'Instagram Alt text 输入框 1 个，图片 2 张', applied=['第一张图的描述']
                )

        with tempfile.TemporaryDirectory() as folder:
            requested = ('第一张图的描述', '第二张图的描述')
            app = self._app(
                InstagramPublishOptions(alt_texts=requested), folder=folder, image_count=2
            )
            with self.assertRaises(RuntimeError) as ctx:
                self._apply(app, {'alt_text': _PartialControl([['第一张图的描述']])})
            self.assertIn('输入框 1 个', str(ctx.exception))
            self.assertEqual(
                app.result['options']['alt_text'],
                {
                    'requested': list(requested),
                    'applied': ['第一张图的描述'],
                    'status': MISMATCH,
                },
            )

    def test_zero_inputs_is_unsupported_entry_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            app = self._app(
                InstagramPublishOptions(alt_texts=('单图描述',)), folder=folder
            )
            # 0 个输入框在真实控件里由 resolve() 归为 missing（spec §5.2）。
            control = _FakeAltTextControl([], presence='missing')
            with self.assertRaisesRegex(
                RuntimeError, r'alt_text=unsupported\(entry_missing\)'
            ):
                self._apply(app, {'alt_text': control})
            self.assertEqual(control.calls, ['resolve'])
            self.assertEqual(
                app.result['options']['alt_text'],
                {'requested': ['单图描述'], 'applied': None, 'status': UNSUPPORTED,
                 'reason': ENTRY_MISSING},
            )


class _FakeInput:
    """``Locator.nth(...)`` 的最小替身：只关心值、聚焦、清空键与失焦次数。"""

    def __init__(self, value=''):
        self.value = value
        self.fills = []
        self.blurs = 0
        self.humanizer = None

    async def count(self):
        return 1

    async def focus(self):
        self.humanizer.target = self

    async def select_text(self, *, timeout=None):
        self.humanizer.target = self
        self.humanizer.select_all = True

    async def input_value(self):
        return self.value

    async def evaluate(self, script):
        self.blurs += 1


class _FakeHumanizer:
    """替代 Humanizer 的最小替身：把按键与逐字输入写进当前焦点字段。"""

    enabled = True

    def __init__(self):
        self.target = None
        self.select_all = False
        self.actions = []

    async def press(self, key):
        self.actions.append(('press', key))
        if key in ('ControlOrMeta+A', 'Control+A', 'Meta+A'):
            self.select_all = True
        elif key in ('Delete', 'Backspace'):
            if self.select_all:
                self.target.value = ''
                self.select_all = False
            elif self.target.value:
                self.target.value = self.target.value[:-1]

    async def type_text(self, text):
        self.actions.append(('type_text', text))
        self.target.value += text

    async def click(self, locator):
        self.actions.append(('click', locator))
        await locator.click()


class _FakeInputs:
    def __init__(self, inputs):
        self.inputs = inputs

    async def count(self):
        return len(self.inputs)

    async def evaluate_all(self, script):
        return [field.value for field in self.inputs]

    def nth(self, index):
        return self.inputs[index]


class _StubAltTextControl(AltTextControl):
    """把折叠区交互替换成内存替身，直接验证真实控件的数量与顺序决策。"""

    def __init__(self, inputs, *, image_count):
        self.humanizer = _FakeHumanizer()
        for item in inputs:
            item.humanizer = self.humanizer
        super().__init__(page=None, image_count=image_count, humanizer=self.humanizer)
        self.inputs = _FakeInputs(inputs)
        self.opens = 0
        self.closes = 0

    async def _entry(self):
        return object()

    async def _ensure_open(self, entry=None, *, require_activation=False):
        self.opens += 1
        return True, True

    async def _inputs(self):
        return self.inputs

    async def _collapse(self):
        self.closes += 1


class AltTextControlUnitTests(unittest.TestCase):
    """真实控件的分支：0 个、1..N-1 个、N 个与失焦写入。"""

    def setUp(self):
        self.clock = FakeClock()
        clock_patch = self.clock.patch(alt_text, publish_timeout)
        clock_patch.__enter__()
        self.addCleanup(clock_patch.__exit__, None, None, None)

    def test_fills_every_input_in_order_without_truncation(self):
        inputs = [_FakeInput(), _FakeInput()]
        control = _StubAltTextControl(inputs, image_count=2)
        long_text = '长' * 1000
        asyncio.run(control.set(['第一张图的描述', long_text]))
        self.assertEqual([item.value for item in inputs], ['第一张图的描述', long_text])
        # 每张填写后必须失焦，否则折叠后值会丢。
        self.assertEqual([item.blurs for item in inputs], [1, 1])
        self.assertEqual(control.closes, 1)

    def test_no_inputs_declares_zero_count_mismatch(self):
        control = _StubAltTextControl([], image_count=2)
        with self.assertRaises(OptionMismatchError) as ctx:
            asyncio.run(control.set(['第一张图的描述', '第二张图的描述']))
        self.assertEqual(ctx.exception.applied, [])
        self.assertIn('0', str(ctx.exception))
        # 已展开过折叠区，失败后尽力收起，避免遮挡后续选项。
        self.assertEqual(control.closes, 1)

    def test_partial_inputs_do_not_fill_and_report_existing_values(self):
        inputs = [_FakeInput('旧的第一张')]
        control = _StubAltTextControl(inputs, image_count=2)
        with self.assertRaises(OptionMismatchError) as ctx:
            asyncio.run(control.set(['第一张图的描述', '第二张图的描述']))
        self.assertEqual(ctx.exception.applied, ['旧的第一张'])
        self.assertIn('1', str(ctx.exception))
        self.assertIn('2', str(ctx.exception))
        # 数量不符时绝不填写，避免张冠李戴。
        self.assertEqual(inputs[0].fills, [])

    def test_cleanup_failure_preserves_partial_values(self):
        class _DetachedRow(_StubAltTextControl):
            async def _collapse(self):
                raise TimeoutError('row detached')

        control = _DetachedRow([_FakeInput('第一张')], image_count=2)
        with self.assertRaises(OptionMismatchError) as ctx:
            asyncio.run(control.set(['一', '二']))
        self.assertEqual(ctx.exception.applied, ['第一张'])

    def test_late_input_wait_respects_publish_deadline(self):
        control = _StubAltTextControl([_FakeInput()], image_count=2)
        control.budget = publish_timeout.PublishTimeoutBudget(
            'Instagram', timeout_seconds=0.125, pre_click_message='发布预算耗尽'
        )
        with self.assertRaisesRegex(RuntimeError, '发布预算耗尽'):
            asyncio.run(control.apply(['一', '二']))
        self.assertAlmostEqual(self.clock.now, 0.125)
        self.assertEqual(control.closes, 1)

    def test_collapsed_section_reports_zero_without_toggling_again(self):
        class _Closed(_StubAltTextControl):
            async def _ensure_open(self):
                self.opens += 1
                return False, False

        control = _Closed([], image_count=2)
        with self.assertRaises(OptionMismatchError) as ctx:
            asyncio.run(control.set(['第一张图的描述', '第二张图的描述']))
        self.assertEqual(ctx.exception.applied, [])
        # 没能展开就不该再触发一次折叠点击。
        self.assertEqual(control.closes, 0)

    def test_read_always_reopens_and_closes(self):
        inputs = [_FakeInput('一'), _FakeInput('二')]
        control = _StubAltTextControl(inputs, image_count=2)
        self.assertEqual(asyncio.run(control.read()), ['一', '二'])
        self.assertEqual((control.opens, control.closes), (1, 1))

    def test_read_collapses_even_when_section_was_already_open(self):
        """§4.3.2：进入时已展开也必须收起，下一次 read() 才是关闭 → 重开。"""
        class _AlreadyOpen(_StubAltTextControl):
            async def _ensure_open(self):
                self.opens += 1
                return True, False

        control = _AlreadyOpen([_FakeInput('一')], image_count=1)
        self.assertEqual(asyncio.run(control.read()), ['一'])
        self.assertEqual(control.closes, 1)

    def test_set_collapses_even_when_section_was_already_open(self):
        """set() 结束时一律收起，避免管线随后的 read() 变成同一会话就地读取。"""
        class _AlreadyOpen(_StubAltTextControl):
            async def _ensure_open(self):
                self.opens += 1
                return True, False

        inputs = [_FakeInput()]
        control = _AlreadyOpen(inputs, image_count=1)
        asyncio.run(control.set(['单图描述']))
        self.assertEqual(inputs[0].value, '单图描述')
        self.assertEqual(control.closes, 1)

    def test_section_that_will_not_collapse_is_mismatch(self):
        """收不起来就无法确认回读：set()/read() 都必须以 mismatch 退出 1。"""
        class _Stuck(_StubAltTextControl):
            async def _collapse(self):
                raise OptionMismatchError('Instagram 无障碍折叠区未能收起', applied=None)

        for name, operation in (
            ('set', lambda control: control.set(['单图描述'])),
            ('read', lambda control: control.read()),
        ):
            with self.subTest(name=name):
                control = _Stuck([_FakeInput('旧值')], image_count=1)
                with self.assertRaisesRegex(OptionMismatchError, '未能收起'):
                    asyncio.run(operation(control))

    def test_resolve_tolerates_a_section_that_will_not_collapse(self):
        """resolve() 只是探针：收起失败不能把入口判成不可用。"""
        class _Stuck(_StubAltTextControl):
            async def _collapse(self):
                raise OptionMismatchError('Instagram 无障碍折叠区未能收起', applied=None)

        control = _Stuck([_FakeInput()], image_count=1)
        self.assertEqual(asyncio.run(control.resolve()), PRESENT)


if __name__ == '__main__':
    unittest.main()
