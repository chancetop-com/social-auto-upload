import asyncio
import io
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import sau_cli
import sau_commands.xiaohongshu
from utils.base_social_media import get_supported_social_media
from utils.errors import UsageError


class UploadParserTests(unittest.TestCase):
    # Keep the supported command list independent of argparse's registrations.
    PLATFORMS = ("xiaohongshu", "rednote", "tiktok", "instagram", "facebook", "facebook-page", "youtube")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.video = Path(folder.name) / "demo.mp4"
        self.image = Path(folder.name) / "demo.png"
        self.video.touch()
        self.image.touch()

    def uploads(self, platforms):
        for platform in platforms:
            yield [platform, "upload-video", "--file", str(self.video), "--title", "标题"]
            if platform != "youtube":
                yield [platform, "upload-note", "--images", str(self.image), "--title", "标题"]

    def test_managed_uploads_accept_profile_and_earliest_publish_time_without_local_account(self):
        parser = sau_cli.build_parser()
        for argv in self.uploads(self.PLATFORMS):
            with self.subTest(command=argv[:2]):
                args = parser.parse_args([
                    *argv, "--folder-id", "f", "--profile-id", "p", "--not-before", "2026-12-01T00:30:00Z",
                ])
                self.assertIsNone(args.account)
                self.assertEqual((args.folder_id, args.profile_id), ("f", "p"))
                self.assertIsNone(args.headless)
                self.assertEqual(args.not_before, datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc))

    def test_dry_run_requires_an_explicit_flag(self):
        parser = sau_cli.build_parser()
        for argv in self.uploads(("tiktok", "instagram", "xiaohongshu", "rednote")):
            with self.subTest(command=argv[:2]):
                self.assertIs(parser.parse_args(argv).no_publish, False)
                self.assertIs(parser.parse_args([*argv, "--no-publish"]).no_publish, True)

    def test_retired_tags_fail_before_dispatch(self):
        for argv in self.uploads(self.PLATFORMS):
            with self.subTest(command=argv[:2]), patch.object(sau_cli, "dispatch") as dispatch:
                with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
                    sau_cli.main([*argv, "--tags", "a,b"])
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("--tags", err.getvalue())
                dispatch.assert_not_called()


class BrowserCliParserTests(unittest.TestCase):
    def test_debug_is_opt_in(self):
        parser = sau_cli.build_parser()
        argv = ["xiaohongshu", "check", "--account", "creator"]
        self.assertIs(parser.parse_args(argv).debug, False)
        self.assertIs(parser.parse_args([*argv, "--debug"]).debug, True)

    def test_check_distinguishes_default_headed_and_headless(self):
        parser = sau_cli.build_parser()
        for platform in get_supported_social_media():
            for switches, expected in (([], None), (["--headed"], False), (["--headless"], True)):
                with self.subTest(platform=platform, switches=switches):
                    args = parser.parse_args([platform, "check", "--folder-id", "f", "--profile-id", "p", *switches])
                    self.assertIsNone(args.account)
                    self.assertEqual((args.folder_id, args.profile_id), ("f", "p"))
                    self.assertIs(args.headless, expected)

    def test_reset_requires_local_account(self):
        parser = sau_cli.build_parser()
        for platform in get_supported_social_media():
            with self.subTest(platform=platform), redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exc:
                    parser.parse_args([platform, "reset-profile", "--browser-kind", "chrome"])
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("--account", error.getvalue())

    def test_local_commands_reject_managed_browser_flags(self):
        parser = sau_cli.build_parser()
        commands = [
            ["article", "themes"], ["article", "setup"],
            ["article", "render", "--content-file", __file__, "--output", "out.html"],
            ["media", "cleanup"], ["media", "delete", "--task-id", "demo"],
            ["media", "predownload", "--task-id", "demo", "--urls", "https://media.example/v.mp4"],
        ]
        for platform in get_supported_social_media():
            commands.append([platform, "login"])
            commands.append([platform, "reset-profile", "--account", "creator", "--browser-kind", "chrome"])
        for platform, flags in (
            ("facebook", ["--post-url", "u", "--owner-id", "1"]),
            ("facebook-page", ["--page-id", "1", "--page", "Page", "--content-id", "c"]),
            ("instagram", ["--post-url", "u"]),
        ):
            for action in ("verify", "delete"):
                commands.append([platform, action, *flags, "--expected-text", "t"])
        for argv in commands:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                parser.parse_args(argv)
                for flag in ("--profile-id", "--folder-id"):
                    with self.subTest(flag=flag), self.assertRaises(SystemExit) as exc:
                        parser.parse_args([*argv, flag, "fixture"])
                    self.assertEqual(exc.exception.code, 2)

    def test_xiaohongshu_upload_video_parses_declaration_flags(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            video_path = Path(tmp_dir) / "demo.mp4"
            video_path.write_bytes(b"video")
            parser = sau_cli.build_parser()
            args = parser.parse_args(
                [
                    "xiaohongshu",
                    "upload-video",
                    "--account",
                    "creator",
                    "--file",
                    str(video_path),
                    "--title",
                    "标题",
                    "--original",
                    "--content-type",
                    "marketing",
                ]
            )
        self.assertTrue(args.original)
        self.assertEqual(args.content_type, "marketing")
        self.assertIsNone(args.repost_source)

    def test_xiaohongshu_declarations_reject_original_and_repost(self):
        args = Namespace(
            original=True,
            content_type="repost",
            repost_source="某媒体",
        )
        with self.assertRaises(UsageError):
            sau_commands.xiaohongshu._validate_declarations(args)

    def test_xiaohongshu_repost_requires_media_name(self):
        args = Namespace(original=None, content_type="repost", repost_source=" ")
        with self.assertRaises(UsageError):
            sau_commands.xiaohongshu._validate_declarations(args)

    def test_xiaohongshu_self_shot_requires_location_and_date(self):
        args = Namespace(
            original=None,
            content_type="self-shot",
            repost_source=None,
            shoot_location="北京",
            shoot_date=None,
        )
        with self.assertRaises(UsageError):
            sau_commands.xiaohongshu._validate_declarations(args)

    def test_xiaohongshu_self_shot_rejects_bad_date(self):
        args = Namespace(
            original=None,
            content_type="self-shot",
            repost_source=None,
            shoot_location="北京",
            shoot_date="2026/11/09",
        )
        with self.assertRaises(UsageError):
            sau_commands.xiaohongshu._validate_declarations(args)

    def test_xiaohongshu_shoot_fields_only_for_self_shot(self):
        args = Namespace(
            original=None,
            content_type="ai",
            repost_source=None,
            shoot_location="北京",
            shoot_date="2026-11-09",
        )
        with self.assertRaises(UsageError):
            sau_commands.xiaohongshu._validate_declarations(args)


class ContentTypeParserTests(unittest.TestCase):
    """Repeated --content-type values must not silently overwrite each other."""

    def _argv(self, platform, action, content_types):
        flag, name = ("--file", "video.mp4") if action == "upload-video" else ("--images", "image.png")
        media = self.tmp / name
        media.write_bytes(b"media")
        argv = [platform, action, "--account", "creator", "--title", "标题", flag, str(media)]
        for value in content_types:
            argv.extend(["--content-type", value])
        return argv

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _parse(self, platform, action, content_types):
        parser = sau_cli.build_parser()
        return parser.parse_args(self._argv(platform, action, content_types))

    def test_one_content_type_is_kept(self):
        for platform in ("xiaohongshu", "rednote"):
            for action in ("upload-video", "upload-note"):
                with self.subTest(platform=platform, action=action):
                    args = self._parse(platform, action, ["ai"])
                    self.assertEqual(args.content_type, "ai")

    def test_the_same_content_type_repeated_is_accepted(self):
        for platform in ("xiaohongshu", "rednote"):
            with self.subTest(platform=platform):
                args = self._parse(platform, "upload-video", ["ai", "ai"])
                self.assertEqual(args.content_type, "ai")

    def test_conflicting_content_types_exit_2_before_dispatch(self):
        for platform in ("xiaohongshu", "rednote"):
            for action in ("upload-video", "upload-note"):
                with self.subTest(platform=platform, action=action):
                    stderr = io.StringIO()
                    with (
                        patch("sau_cli.dispatch") as dispatch,
                        redirect_stderr(stderr),
                        self.assertRaises(SystemExit) as ctx,
                    ):
                        sau_cli.main(
                            self._argv(platform, action, ["ai", "marketing"])
                        )
                    dispatch.assert_not_called()
                    self.assertEqual(ctx.exception.code, 2)
                    message = stderr.getvalue()
                    self.assertIn("--content-type", message)
                    self.assertIn("ai", message)
                    self.assertIn("marketing", message)


class BrowserCliDispatchTests(unittest.TestCase):

    def test_dispatch_xiaohongshu_upload_video_uses_headed_request(self):
        args = Namespace(
            platform="xiaohongshu",
            action="upload-video",
            account="creator",
            file=Path("demo.mp4"),
            title="视频标题",
            desc="视频简介 #测试 #视频",
            schedule=0,
            thumbnail=None,
            debug=False,
            headless=False,
        )
        with patch("sau_commands.xiaohongshu.upload_xiaohongshu_video", new=AsyncMock()) as mock_upload:
            asyncio.run(sau_cli.dispatch(args))

        request = mock_upload.await_args.args[0]
        self.assertEqual(request.title, "视频标题")
        self.assertEqual(request.description, "视频简介 #测试 #视频")
        self.assertEqual(request.tags, [])
        self.assertFalse(request.headless)

    def test_dispatch_xiaohongshu_upload_note_uses_headless_request(self):
        args = Namespace(
            platform="xiaohongshu",
            action="upload-note",
            account="creator",
            images=[Path("1.png"), Path("2.png")],
            title="图文标题",
            note="图文正文 #测试 #图文",
            schedule=0,
            debug=False,
            headless=True,
        )
        with patch("sau_commands.xiaohongshu.upload_xiaohongshu_note", new=AsyncMock()) as mock_upload:
            asyncio.run(sau_cli.dispatch(args))

        request = mock_upload.await_args.args[0]
        self.assertEqual(request.title, "图文标题")
        self.assertEqual(request.note, "图文正文 #测试 #图文")
        self.assertEqual(request.tags, [])
        self.assertTrue(request.headless)
        self.assertEqual(len(request.image_files), 2)

    def test_dispatch_xiaohongshu_forwards_declaration_fields(self):
        args = Namespace(
            platform="xiaohongshu",
            action="upload-note",
            account="creator",
            images=[Path("1.png")],
            title="图文标题",
            note="图文正文",
            schedule=0,
            debug=False,
            headless=True,
            original=None,
            content_type="repost",
            repost_source="某媒体",
        )
        with patch(
            "sau_commands.xiaohongshu.upload_xiaohongshu_note", new=AsyncMock()
        ) as mock_upload:
            asyncio.run(sau_cli.dispatch(args))

        request = mock_upload.await_args.args[0]
        self.assertIsNone(request.original_declaration)
        self.assertEqual(request.content_type, "repost")
        self.assertEqual(request.repost_source, "某媒体")


if __name__ == "__main__":
    unittest.main()
