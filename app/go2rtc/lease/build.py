"""Reproduce the four Zorcam Linux binaries using the Go module mirror and checksum database."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
VERSION = "go1.27.5"
MODULE = "github.com/AlexxIT/go2rtc"
TAG = "v1.9.14"
SUM = "h1:HjaZ2pR64nTkoTZcKM8Zjybg7swyCZbA8Biru1mbqcY="
MOD_SUM = "h1:fcN11KXBbIcExYRqMVDlW7amLZ4/z+hpr5+318fBA9U="
TARGETS = {"arm64": "arm64", "arm": "arm", "armv6": "arm", "amd64": "amd64"}


def go(work, env, *args):
    return subprocess.run(["go", *args], cwd=work, env=env, check=True, stdout=subprocess.PIPE, text=True).stdout


def source_tree(work, env):
    if go(work, env, "env", "GOVERSION").strip() != VERSION:
        raise SystemExit(f"Go version mismatch, need {VERSION}")
    data = json.loads(go(work, env, "mod", "download", "-json", f"{MODULE}@{TAG}"))
    if (data["Path"], data["Version"], data["Sum"], data["GoModSum"]) != (MODULE, TAG, SUM, MOD_SUM):
        raise SystemExit("Unexpected upstream source or checksum")
    # Verify the unpacked module too, including a reused module cache in offline mode.
    (work / "go.mod").write_text(f"module local.build/verify\n\ngo 1.24.0\nrequire {MODULE} {TAG}\n")
    (work / "go.sum").write_text(f"{MODULE} {TAG} {SUM}\n{MODULE} {TAG}/go.mod {MOD_SUM}\n")
    go(work, env, "mod", "verify")
    tree = work / "src"
    shutil.copytree(data["Dir"], tree)
    for path in tree.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)
    tree.chmod(0o700)
    original = (tree / "go.sum").read_bytes()
    go(tree, env, "mod", "download")
    go(tree, env, "mod", "verify")
    if (tree / "go.sum").read_bytes() != original:
        raise SystemExit("The published dependency checksums changed")
    return tree


def apply_patch(tree):
    for name, old, new in [
        ("internal/webrtc/webrtc.go", 'api.HandleFunc("api/webrtc", syncHandler)',
         'api.HandleFunc("api/zorcam/whep", newLeaseBook().ServeHTTP)'),
        ("internal/app/app.go", 'Version += "+dev." + revision', 'Version += "-zorcam.1"'),
        # Race found while closing one of two active peers. Upstream mutates the child
        # slice in place while Receiver.Input is reading it. Keep per-frame work allocation-free.
        ("pkg/core/node.go", "append(n.childs, child)", "append(n.childs[:len(n.childs):len(n.childs)], child)"),
        ("pkg/core/node.go", "append(n.childs[:i], n.childs[i+1:]...)", "n.withoutViewer(i)"),
        ("pkg/core/node.go", "if len(parent.childs) == 0 {", "if parent.parent != nil && len(parent.viewerSnapshot()) == 0 {"),
        ("pkg/core/node.go", "for _, childs := range n.childs {", "for _, childs := range n.viewerSnapshot() {"),
        ("pkg/core/track.go", "len(r.childs)", "len(r.viewerSnapshot())"),
        ("pkg/core/track.go", "range r.childs {", "range r.viewerSnapshot() {"),
    ]:
        path = tree / name
        text = path.read_text()
        if text.count(old) != (2 if old == "range r.childs {" else 1):
            raise SystemExit(f"Unexpected upstream code in {name}")
        path.write_text(text.replace(old, new))
    shutil.copyfile(HERE / "viewer_snapshot.go", tree / "pkg/core/viewer_snapshot.go")
    for name in ("zorcam.go", "zorcam_test.go"):
        shutil.copyfile(HERE / name, tree / "internal/webrtc" / name)


def notices(modules, out):
    with out.open("wb") as file:
        file.write(b"Zorcam Live, based on go2rtc v1.9.14. Source changes: app/go2rtc/lease/.\n")
        for record in sorted(modules):
            if not record:
                continue
            name, version, path = record.split("|", 2)
            root = Path(path)
            matches = sorted(p for p in root.iterdir() if p.name.upper().startswith(("LICENSE", "NOTICE", "PATENTS")))
            if not any(p.name.upper().startswith("LICENSE") for p in matches):
                raise SystemExit(f"No license for {name}")
            for item in matches:
                for p in sorted(item.rglob("*")) if item.is_dir() else [item]:
                    if p.is_file():
                        file.write(f"\n--- {name} {version or TAG} / {p.relative_to(root)} ---\n".encode())
                        file.write(p.read_bytes())
        file.write(b"\n--- Go runtime ---\n")
        file.write((Path(shutil.which("go")).resolve().parents[1] / "LICENSE").read_bytes())


def build(work, out, offline, candidate):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GO", "CGO"))}
    env.update(GOENV="off", GOWORK="off", GOTOOLCHAIN="local", GOAUTH="off", GOPATH=str(work / "cache"),
               GOPROXY="https://proxy.golang.org", GOSUMDB="sum.golang.org", GOCACHE=str(work / "build-cache"))
    if offline:
        env.update(GOPROXY="off", GOMODCACHE=os.environ["GOMODCACHE"], GOCACHE=os.environ["GOCACHE"])
    tree = source_tree(work, env)
    env.update(GOPROXY="off", GOSUMDB="off")
    apply_patch(tree)
    tests = ["-mod=readonly", "-count=1", "-timeout=45s"]
    print(go(tree, env, "test", *tests, "./pkg/core").strip())
    print(go(tree, env, "test", "-race", *tests, "./internal/webrtc", "-run", "^TestZorcam").strip())
    modules = set()
    for target, arch in TARGETS.items():
        linux = dict(env, GOOS="linux", GOARCH=arch, CGO_ENABLED="0", GOARM="6" if target == "armv6" else "7")
        fmt = "{{with .Module}}{{.Path}}|{{.Version}}|{{.Dir}}{{end}}"
        modules.update(go(tree, linux, "list", "-mod=readonly", "-deps", "-f", fmt, ".").splitlines())
        go(tree, linux, "build", "-mod=readonly", "-trimpath", "-buildvcs=false", "-ldflags=-s -w -buildid=",
           "-o", str(out / f"go2rtc_linux_{target}"), ".")
    notices(modules, out / "go2rtc-licenses.txt")
    lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in sorted(out.iterdir())]
    manifest = "".join(lines).encode()
    if not candidate and manifest != (HERE / "SHA256SUMS").read_bytes():
        raise SystemExit("Release checksum mismatch")
    (out / "SHA256SUMS").write_bytes(manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--offline", action="store_true", help="use a previously populated and verified GOMODCACHE")
    parser.add_argument("--candidate", action="store_true", help="prepare new checksums for review, never used for release")
    args = parser.parse_args()
    output = args.output.absolute()
    if output.exists():
        raise SystemExit("Output must be a new directory")
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        out = work / "release"
        out.mkdir()
        build(work, out, args.offline, args.candidate)
        shutil.copytree(out, output)
    print("Candidate for review" if args.candidate else "Verified release files")


if __name__ == "__main__":
    main()
