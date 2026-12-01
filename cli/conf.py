"""Compatibility import for callers of the former CLI configuration module."""
import sys

import sau_config

sys.modules[__name__] = sau_config
