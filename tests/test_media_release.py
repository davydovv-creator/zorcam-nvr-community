"""[SPEC-005 AC-3] The installer must authenticate the exact media binary before executing it."""
import hashlib
import os
from pathlib import Path
import re
import subprocess

from conftest import REPO

APP = Path(REPO) / "app"
LEASE = APP / "go2rtc" / "lease"


def test_media_release_inputs():
    for name in ("ci.sh", "build.py", "zorcam.go", "viewer_snapshot.go", "zorcam_test.go", "README.md"):
        assert (LEASE / name).is_file()
    names = []
    for line in (LEASE / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        assert re.fullmatch(r"[a-f0-9]{64}", digest)
        names.append(name)
    assert sorted(names) == ["go2rtc-licenses.txt", "go2rtc_linux_amd64", "go2rtc_linux_arm",
                             "go2rtc_linux_arm64", "go2rtc_linux_armv6"]
    assert '"/api/zorcam/whep"' in (APP / "go2rtc/go2rtc.yaml").read_text()


def test_go2rtc_installer_rejects_bad_input_without_execution(tmp_path):
    source = (APP / "install.sh").read_text()
    block = source.split("# ---------------------------------------------------------------- go2rtc\n", 1)[1]
    block = block.split("# ---------------------------------------------------------------- frpc", 1)[0]
    asset = "go2rtc_linux_arm64"
    for folder in ("gallery", "go2rtc/lease"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "gallery/app.py").write_text('VERSION = "0.6.0"\n')
    managed = b"#!/bin/sh\necho invoked >> ran\n"
    expected = hashlib.sha256(managed).hexdigest()
    manifest = tmp_path / "go2rtc/lease/SHA256SUMS"
    manifest.write_text(f"{expected}  {asset}\n")
    installed = tmp_path / "installed"
    bad = b"#!/bin/sh\necho bad >> ran\n"
    installed.write_bytes(bad)
    installed.chmod(0o755)
    local = tmp_path / asset
    local.write_bytes(bad)
    helpers = """
set -eu
GO2RTC_BIN="$PWD/installed"
GO2RTC_VERSION=1.9.14
SRC="$PWD"
ZORCAM_GO2RTC_DIR="$PWD"
ZORCAM_ALLOW_UNVERIFIED=1
step() { :; }
ok() { :; }
die() { echo "$*"; exit 1; }
uname() { echo aarch64; }
sudo() { if [ "$1" = mv ]; then mv -f "$3" "$4"; else "$@"; fi; }
sha256sum() { shasum -a 256 "$1"; }
"""

    def run():
        return subprocess.run(["bash", "-c", helpers + block], text=True, capture_output=True, cwd=tmp_path,
                              env={"PATH": os.environ["PATH"]})

    error = run()
    assert error.returncode and "checksum mismatch" in error.stdout
    assert not (tmp_path / "ran").exists() and installed.read_bytes() == bad
    local.write_bytes(managed)
    check = run()
    assert check.returncode == 0, check.stderr
    assert installed.read_bytes() == managed and (tmp_path / "ran").read_text() == "invoked\n"
    local.unlink()
    assert run().returncode == 0
    assert (tmp_path / "ran").read_text() == "invoked\n"
    manifest.write_text(manifest.read_text() * 2)
    assert run().returncode != 0
