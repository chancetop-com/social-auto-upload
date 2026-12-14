# -*- coding: utf-8 -*-
"""CLI activation, flags, usage errors and exit-code mapping (ticket 16)."""

from __future__ import annotations

import asyncio
import io
import os
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import AsyncMock, patch

import sau_cli
from sau_commands import browser as browser_command
from sau_commands import youtube as youtube_command
from sau_commands import multilogin
from utils.base_social_media import get_supported_social_media
from tests.fakes import FakeMultiloginClient
from utils.errors import LoginRequiredError, RateLimitedError, UsageError
from utils.multilogin import MultiloginTarget

SENTINEL_TOKEN = "SENTINEL-MLX-TOKEN-7f34d0"


class _FakePlaywrightContext:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, exc_type, exc, tb):
        return False


class ActivationTests(unittest.TestCase):
    def test_only_a_nonblank_token_enables_multilogin(self):
        for token, enabled in ((None, False), ("", False), ("  \t\n", False), (SENTINEL_TOKEN, True)):
            env = {} if token is None else {"MLX_API_TOKEN": token}
            with self.subTest(token=token), patch.dict(os.environ, env, clear=True):
                self.assertIs(multilogin.multilogin_enabled(), enabled)
                self.assertEqual(browser_command.active_mode(), "multilogin" if enabled else None)


class HelperTests(unittest.TestCase):
    def test_local_mode_ignores_multilogin_flags(self):
        args = Namespace(folder_id="folder", profile_id="profile", account="creator")
        with patch.dict(os.environ, {"MLX_API_TOKEN": ""}):
            self.assertIsNone(multilogin.resolve_multilogin_target(args))
            self.assertEqual(multilogin.resolve_account_label(args), "creator")
            multilogin.require_local_account(args)
            multilogin.reject_multilogin_login("youtube", args)

    def test_mlx_missing_folder_or_profile_is_usage_error(self):
        with patch.dict(os.environ, {"MLX_API_TOKEN": SENTINEL_TOKEN}):
            for args in (
                Namespace(folder_id=None, profile_id="p", account=None),
                Namespace(folder_id="f", profile_id=None, account=None),
                Namespace(folder_id=" ", profile_id="p", account=None),
                Namespace(account=None),
            ):
                with self.subTest(args=args):
                    with self.assertRaises(UsageError):
                        multilogin.resolve_multilogin_target(args)

    def test_mlx_target_and_label(self):
        with patch.dict(os.environ, {"MLX_API_TOKEN": SENTINEL_TOKEN}):
            target = multilogin.resolve_multilogin_target(
                Namespace(folder_id="folder", profile_id="profile")
            )
            self.assertEqual(target, MultiloginTarget("folder", "profile"))
            self.assertEqual(
                multilogin.resolve_account_label(
                    Namespace(account=None, profile_id="profile")
                ),
                "profile",
            )
            self.assertEqual(
                multilogin.resolve_account_label(
                    Namespace(account="creator", profile_id="profile")
                ),
                "profile",
            )

    def test_local_missing_account_is_usage_error(self):
        with patch.dict(os.environ, {"MLX_API_TOKEN": ""}):
            with self.assertRaises(UsageError):
                multilogin.require_local_account(Namespace(account=None))
            with self.assertRaises(UsageError):
                multilogin.require_local_account(Namespace(account="  "))

    def test_mlx_missing_account_is_not_a_usage_error(self):
        with patch.dict(os.environ, {"MLX_API_TOKEN": SENTINEL_TOKEN}):
            multilogin.require_local_account(Namespace(account=None))

    def test_require_account_is_strict_even_in_mlx_mode(self):
        with patch.dict(os.environ, {"MLX_API_TOKEN": SENTINEL_TOKEN}):
            multilogin.require_account(Namespace(account="creator"))
            for account in (None, "", "   "):
                with self.subTest(account=account):
                    with self.assertRaises(UsageError):
                        multilogin.require_account(Namespace(account=account))

    def test_login_required_error_message(self):
        error = multilogin.login_required_error("YouTube", "profile-1")
        self.assertIsInstance(error, LoginRequiredError)
        self.assertIn("YouTube登录态无效：profile_id=profile-1", str(error))
        self.assertIn("Multilogin", str(error))

    def test_login_rejection_message_and_placeholder(self):
        with patch.dict(os.environ, {"MLX_API_TOKEN": SENTINEL_TOKEN}):
            with self.assertRaises(RuntimeError) as with_id:
                multilogin.reject_multilogin_login(
                    "youtube", Namespace(profile_id="profile-1")
                )
            self.assertIn("profile-1", str(with_id.exception))
            self.assertIn("Multilogin 模式不支持 CLI 登录", str(with_id.exception))

            with self.assertRaises(RuntimeError) as without_id:
                multilogin.reject_multilogin_login("youtube", Namespace())
            self.assertIn("指定 Profile", str(without_id.exception))

class UsageAndExitCodeTests(unittest.TestCase):
    def _run(self, argv, token=""):
        with patch.dict(os.environ, {"MLX_API_TOKEN": token}):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                code = sau_cli.main(argv)
        return code, err.getvalue()

    def test_local_missing_account_exits_2_for_every_login_and_check(self):
        for platform in get_supported_social_media():
            for action in ("check", "login"):
                with self.subTest(platform=platform, action=action):
                    code, err = self._run([platform, action])
                    self.assertEqual(code, 2)
                    self.assertIn("--account", err)

    def test_mlx_missing_folder_or_profile_exits_2(self):
        code, _ = self._run(["youtube", "check", "--account", "creator"], SENTINEL_TOKEN)
        self.assertEqual(code, 2)

    def test_mlx_missing_profile_exits_2(self):
        code, _ = self._run(
            ["youtube", "check", "--folder-id", "folder"], SENTINEL_TOKEN
        )
        self.assertEqual(code, 2)

    def test_mlx_probe_429_exits_11_without_start_or_stop(self):
        fake = FakeMultiloginClient(probe_error=RateLimitedError("probe 429"))
        with (
            patch.dict(os.environ, {"MLX_API_TOKEN": SENTINEL_TOKEN}),
            patch.object(
                youtube_command,
                "async_playwright",
                lambda: _FakePlaywrightContext(),
            ),
            patch.object(
                browser_command,
                "MultiloginClient",
                return_value=fake,
            ),
        ):
            with redirect_stdout(io.StringIO()), redirect_stderr(
                io.StringIO()
            ) as err:
                code = sau_cli.main(
                    [
                        "youtube",
                        "check",
                        "--folder-id",
                        "folder",
                        "--profile-id",
                        "profile",
                    ]
                )
        self.assertEqual(code, 11)
        self.assertIn("429", err.getvalue())
        self.assertEqual(fake.start_calls, [])
        self.assertEqual(fake.stop_calls, [])

    def test_unknown_subcommand_exits_2_via_argparse(self):
        with patch.dict(os.environ, {"MLX_API_TOKEN": ""}):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    sau_cli.main(["not-a-platform"])
        self.assertEqual(ctx.exception.code, 2)

    def test_mlx_login_rejected_exits_1(self):
        for platform in get_supported_social_media():
            with self.subTest(platform=platform):
                code, err = self._run([platform, "login"], SENTINEL_TOKEN)
                self.assertEqual(code, 1)
                self.assertIn("Multilogin 模式不支持 CLI 登录", err)

    def test_local_only_actions_still_require_account_in_mlx_mode(self):
        platforms = {
            "facebook": ["--post-url", "u", "--owner-id", "1", "--expected-text", "t"],
            "facebook-page": ["--page-id", "1", "--page", "Page", "--content-id", "c", "--expected-text", "t"],
            "instagram": ["--post-url", "u", "--expected-text", "t"],
        }
        for platform, arguments in platforms.items():
            for action in ("verify", "delete"):
                with self.subTest(platform=platform, action=action):
                    code, err = self._run([platform, action, *arguments], SENTINEL_TOKEN)
                    self.assertEqual(code, 2)
                    self.assertIn("--account", err)

    def test_dispatch_normalizes_missing_multilogin_attributes(self):
        args = Namespace(platform="xiaohongshu", action="check", account="creator")
        with patch.dict(os.environ, {"MLX_API_TOKEN": ""}), patch(
            "sau_commands.xiaohongshu.check_xiaohongshu_account",
            new=AsyncMock(return_value=True),
        ):
            with redirect_stdout(io.StringIO()):
                code = asyncio.run(sau_cli.dispatch(args))
        self.assertEqual(code, 0)
        self.assertIsNone(args.folder_id)
        self.assertIsNone(args.profile_id)

    def test_token_never_appears_in_errors(self):
        scenarios = []

        with patch.dict(os.environ, {"MLX_API_TOKEN": SENTINEL_TOKEN}):
            # Usage error: missing ids.
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                code = sau_cli.main(["youtube", "check"])
            scenarios.append((code, err.getvalue()))

            # Login rejection.
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                code = sau_cli.main(["youtube", "login"])
            scenarios.append((code, err.getvalue()))

            # Runtime failure from the session layer.
            with patch.object(
                youtube_command,
                "async_playwright",
                side_effect=RuntimeError("boom"),
            ):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                    code = sau_cli.main(
                        [
                            "youtube",
                            "check",
                            "--folder-id",
                            "folder",
                            "--profile-id",
                            "profile",
                        ]
                    )
            scenarios.append((code, err.getvalue()))

        for code, output in scenarios:
            self.assertNotIn(SENTINEL_TOKEN, output)
            self.assertNotEqual(code, 0)
        self.assertNotIn(SENTINEL_TOKEN, repr(MultiloginTarget("folder", "profile")))


if __name__ == "__main__":
    unittest.main()
