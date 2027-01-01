# Zorcam Live for go2rtc v1.9.14

The gallery controls a renewable 15-second lease for each WebRTC viewer. The
Zorcam variant replaces the stock HTTP signaling endpoint. Its local WHEP
handler accepts only viewers on existing streams. Expiration or revocation
closes one peer. Receivers use immutable viewer lists during RTP delivery to prevent
a disconnect from changing a list in use. The camera source and other viewers stay active.

The Community release includes the full changes in this directory, the four
Linux binaries, SHA256SUMS and go2rtc-licenses.txt with the upstream notices.
The upstream source is [go2rtc v1.9.14](https://github.com/AlexxIT/go2rtc/tree/v1.9.14).
The module checksum and the exact substitutions are in build.py.

## Rebuild on Linux amd64

From the repository root, choose a new output directory.

```sh
bash app/go2rtc/lease/ci.sh /tmp/zorcam-media
```

This checks the Go 1.27.5 archive before extraction. It needs Python 3.11+,
a C toolchain for the race detector, curl and network access to the official
Go distribution, proxy and checksum database. Go verifies the pinned module
and its dependencies before any tests or builds run. Tests use synthetic data
and loopback only. No compiler is needed on the device.

To use a separately verified SDK, run `python3 app/go2rtc/lease/build.py OUT`.
Use `--offline` with pre-populated GOMODCACHE and GOCACHE. When changing source,
`--candidate` writes proposed checksums for review. Review source, compare clean
independent builds and update SHA256SUMS before release. CI and the installer
always require the checksums in the reviewed source tree.

For an offline media install set `ZORCAM_GO2RTC_DIR` to an absolute directory
containing the matching Linux executable. Installation verifies its SHA-256
against the release snapshot before execution. For recovery only, a verified
stock binary can be selected with `ZORCAM_GO2RTC_MODE=stock`. The current
gallery then uses HLS. Replacing the binary restarts go2rtc, so allow a brief
recording interruption during maintenance.
