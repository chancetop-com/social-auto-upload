# -*- coding: utf-8 -*-
"""CLI 默认关闭 debug，并在执行时解析未显式提供的 headless 配置。"""

from __future__ import annotations

import unittest

import sau_cli


class CliRuntimeDefaultsTests(unittest.TestCase):
    def test_debug_defaults_off_and_flag_turns_it_on(self):
        parser = sau_cli.build_parser()
        default_args = parser.parse_args(["xiaohongshu", "check", "--account", "creator"])
        debug_args = parser.parse_args(
            ["xiaohongshu", "check", "--account", "creator", "--debug"]
        )
        self.assertFalse(default_args.debug)
        self.assertTrue(debug_args.debug)


if __name__ == "__main__":
    unittest.main()
