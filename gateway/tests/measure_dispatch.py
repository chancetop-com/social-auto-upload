"""Run one repeatable dispatch measurement in an isolated Python interpreter."""
import argparse
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import zipfile

from psycopg.conninfo import conninfo_to_dict
import pytest

parser = argparse.ArgumentParser()
parser.add_argument('mode', choices=['original', 'broadcast', 'guarded', 'targeted'])
parser.add_argument('nodes', type=int, choices=[10, 100, 300, 1000])
parser.add_argument('scenario', choices=['polling', 'events', 'history', 'replacement', 'urgent'])
parser.add_argument('--targets-last', action='store_true')
parser.add_argument('--cycles', type=int, default=6)
parser.add_argument('--idle', type=int, default=65)
parser.add_argument('--outage', type=int, default=180)
args = parser.parse_args()

local = {"127.0.0.1", "localhost", "::1"}
pg = conninfo_to_dict(os.environ["GATEWAY_TEST_DATABASE_URL"])
cache = urlsplit(os.environ["GATEWAY_TEST_REDIS_URL"])
if (pg.get("host") not in local or pg.get("hostaddr", "127.0.0.1") not in local
        or cache.hostname not in local):
    parser.error("Use disposable loopback test databases only")
os.environ.update(DISPATCH_SIZE=str(args.nodes), DISPATCH_MODE=args.mode,
                  DISPATCH_LAST=str(int(args.targets_last)), DISPATCH_CYCLES=str(args.cycles),
                  DISPATCH_IDLE=str(args.idle), DISPATCH_OUTAGE=str(args.outage))

with tempfile.TemporaryDirectory() as scratch:
    root = Path.cwd()
    version = "HEAD"
    if args.mode == 'original':
        version = '9b2a23e3620986ff9a0777ca594bfb919eea0a19'
        root = Path(scratch)
        data = subprocess.check_output(["git", "archive", "--format=zip", version,
                                       "gateway/sau_gateway", "cli-service/sau_worker"])
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(root)
    sys.path[:0] = [str(root / "gateway"), str(root / "cli-service")]
    import sau_gateway
    import sau_worker
    for module in (sau_gateway, sau_worker):
        assert Path(module.__file__).is_relative_to(root)
    print("RUN", subprocess.check_output(["git", "rev-parse", version], text=True).strip(),
          args, flush=True)
    # Avoid pytest retaining each access log record during the longer soak.
    plugins = ["-p", "no:logging"] if args.cycles > 6 else []
    raise SystemExit(pytest.main([*plugins, "-p", "no:cacheprovider", "--tb=short", "-s", "-q",
                                  "-o", "asyncio_default_fixture_loop_scope=function",
                                  "gateway/tests/dispatch_scale.py::test_" + args.scenario]))
