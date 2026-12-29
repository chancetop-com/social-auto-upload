"""Only the three offline package operations used by the two desktop installers."""
import os
from pathlib import Path
import shutil
import sys
import sysconfig
import time
import venv


args = sys.argv[1:]
if args[0] == "venv":
    runtime = Path(args[-1])
    if (Path.home() / "hold-staging").exists():
        (Path.home() / "blocked").write_text("staging")
        time.sleep(45)  # The test kills the host during this build.
        sys.exit(3)
    venv.EnvBuilder(symlinks=True).create(runtime)
    managed = Path(os.environ["UV_PYTHON_INSTALL_DIR"]) / "bin/python"
    if not managed.exists():
        managed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(sys.executable).resolve(), managed)
    link = runtime / "bin/python"
    link.unlink()
    link.symlink_to(managed)
elif args[:2] == ["pip", "install"]:
    runtime = Path(args[args.index("--python") + 1]).parents[1]
    site = next(runtime.glob("lib/python*/site-packages"))
    if "-r" in args:
        # Third-party packages come from the test interpreter. No network or cache.
        (site / "deps.pth").write_text(sysconfig.get_path("purelib") + "\n")
    elif "--no-deps" in args:
        source = Path(args[-2])
        shutil.copytree(source / "cli-service/sau_worker", site / "sau_worker")
        shutil.copy(source / "cli/sau_cli.py", site)
        if (source / "label").read_text() == "v1":
            # Interrupt only this synthetic Supervisor at filesystem boundaries.
            (site / "switch_fault.pth").write_text("import switch_fault\n")
            shutil.copy(source / "cli/switch_fault.py", site)
        version_file = source / "fixture-version"
        version = version_file.read_text() if version_file.exists() else "0.1.0"
        for name in ("social-auto-upload", "social-media-worker"):
            info = site / (name.replace("-", "_") + f"-{version}.dist-info")
            info.mkdir()
            (info / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
        with (Path.home() / "installs").open("a") as f:
            print((source / "label").read_text(), file=f)
    else:
        sys.exit(2)
else:
    sys.exit(2)
