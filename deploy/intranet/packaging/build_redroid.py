"""Create the offline reader bundle for an existing, authorized QTrade/redroid installation."""
import argparse
import hashlib
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path

import build

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent
LABEL = "Huaxia-Qidian-Redroid-x86_64"
ARCHIVE = LABEL + "-offline-mtls.zip"


def sums(root):
    paths = sorted(p for p in root.rglob("*") if p.is_file())
    (root / "SHA256SUMS").write_text("".join(
        f"{build.sha(p)}  {p.relative_to(root).as_posix()}\n" for p in paths
    ), encoding="utf-8")


def build_bundle(prefix, destination):
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hx-redroid-package-") as name:
        base = Path(name)
        app = base / "app" / LABEL
        bundle = base / "bundle"
        bundle.mkdir()
        std = Path("lib/python3.12")
        build.copy(prefix / "bin/python3.12", app / "python/bin/python3.12")
        build.copy(build.find_libpython(prefix), app / "python/lib/libpython3.12.so.1.0")
        build.folder(prefix / std, app / "python" / std, build.SKIP)
        for src in ("source.py", "cli.py", "presence.py"):
            build.copy(SOURCE / "redroid_reader" / src, app / "redroid_reader" / src)
        build.copy(SOURCE / "reader_common.py", app / "reader_common.py")
        for src in ("redroid-collector", "redroid_entry.py", "envfile.py", "redroid.env.example"):
            build.copy(HERE / src, app / src)
        build.copy(HERE / "redroid-guide.md", app / "README.md")
        build.copy(HERE / "protocol.md", app / "protocol.md")
        sums(app)
        with tarfile.open(bundle / "huaxia-redroid-app.tar.gz", "w:gz", compresslevel=5) as tar:
            tar.add(app, arcname=LABEL)
        build.copy(HERE / "redroid.env.example", bundle / "redroid.env.example")
        build.copy(HERE / "redroid-guide.md", bundle / "README.md")
        build.copy(HERE / "redroid-wsl-launch.sh", bundle / "wsl-launch.sh")
        (bundle / "Launcher.cmd").write_bytes(
            (HERE / "redroid-Launcher.cmd").read_text(encoding="ascii").replace("\n", "\r\n").encode("ascii"))
        for action in ("Start", "Stop", "Status"):
            lines = ["@echo off", "setlocal", f'call "%~dp0Launcher.cmd" {action.lower()}', "set rc=%errorlevel%"]
            lines.append("pause" if action == "Status" else "if not %rc%==0 pause")
            lines.append("exit /b %rc%")
            (bundle / (action + ".cmd")).write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))
        sums(bundle)
        result = base / ARCHIVE
        with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(bundle.iterdir()):
                z.write(p, LABEL + "/" + p.name, compress_type=zipfile.ZIP_STORED if p.name.endswith(".gz")
                        else zipfile.ZIP_DEFLATED)
        final = destination / ARCHIVE
        with tempfile.NamedTemporaryFile(prefix=".redroid-build-", dir=destination, delete=False) as tmp:
            staging = Path(tmp.name)
        try:
            shutil.copyfile(result, staging)
            staging.replace(final)
        finally:
            staging.unlink(missing_ok=True)
        digest = hashlib.file_digest(final.open("rb"), "sha256").hexdigest()
        final.with_suffix(".zip.sha256").write_text(f"{digest}  {ARCHIVE}\n", encoding="ascii")
        print(digest, final.stat().st_size)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--python-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    build_bundle(args.python_root, args.output)
