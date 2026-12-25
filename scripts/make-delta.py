#!/usr/bin/env python3
"""Generate a differential-update patch («تحديث الفرق») for one app.

Usage:
  pip install bsdiff4   # BSD-licensed
  python3 scripts/make-delta.py \
      --package com.abumuadh.cloner \
      --from-version 1.2.4 --to-version 1.2.5 \
      --old app-cloner-v1.2.4.apk --new app-cloner-v1.2.5.apk \
      --out update-from-1.2.4.delta

Upload the .delta beside the APK in the SAME GitHub Release. The
showcase app discovers `update-from-<version>.delta` assets through
/api/latest, downloads only the patch when the installed version
matches, applies it to the installed APK, and verifies the result
SHA-256 (header + server-computed apkSha256) and signing
certificate before installing; any failure falls back to the full
APK automatically.

Format: one header line `ABMDELTA1 {json}\n` (package, from/to
versions, SHA-256 of old APK, patch and new APK), then a bsdiff
patch. Generate one patch from the previous release at least; more
source versions are welcome when users lag behind.
"""
import argparse
import bz2
import gzip
import hashlib
import json
import sys

try:
    import bsdiff4
except ImportError:
    sys.exit("bsdiff4 missing: pip install bsdiff4")


def _offset(buf: bytes, pos: int) -> int:
    value = int.from_bytes(buf[pos:pos + 8], "little") & ((1 << 63) - 1)
    return -value if buf[pos + 7] & 0x80 else value


def _encode_offset(value: int) -> bytes:
    raw = bytearray(abs(value).to_bytes(8, "little"))
    if value < 0:
        raw[7] |= 0x80
    return bytes(raw)


def transcode_gzip(patch: bytes) -> bytes:
    """bsdiff4 emits bzip2 blocks; Android has no bzip2 in its
    standard library but does have gzip, so re-encode the three
    blocks as gzip (measured smaller on our APKs too)."""
    assert patch[:8] == b"BSDIFF40"
    ctrl_len, diff_len, new_size = (_offset(patch, i) for i in (8, 16, 24))
    blocks = [
        patch[32:32 + ctrl_len],
        patch[32 + ctrl_len:32 + ctrl_len + diff_len],
        patch[32 + ctrl_len + diff_len:],
    ]
    gz = [gzip.compress(bz2.decompress(b), 9, mtime=0) for b in blocks]
    return (
        b"BSDIFF40"
        + _encode_offset(len(gz[0]))
        + _encode_offset(len(gz[1]))
        + _encode_offset(new_size)
        + b"".join(gz)
    )


def reconstruct(old: bytes, patch: bytes) -> bytes:
    ctrl_len, diff_len, new_size = (_offset(patch, i) for i in (8, 16, 24))
    ctrl = gzip.decompress(patch[32:32 + ctrl_len])
    diff = gzip.decompress(patch[32 + ctrl_len:32 + ctrl_len + diff_len])
    extra = gzip.decompress(patch[32 + ctrl_len + diff_len:])
    out = bytearray()
    old_pos = ctrl_pos = diff_pos = extra_pos = 0
    while len(out) < new_size:
        x, y, z = (_offset(ctrl, ctrl_pos + i) for i in (0, 8, 16))
        ctrl_pos += 24
        for i in range(x):
            old_byte = old[old_pos + i] if 0 <= old_pos + i < len(old) else 0
            out.append((old_byte + diff[diff_pos + i]) & 0xFF)
        old_pos += x
        diff_pos += x
        out += extra[extra_pos:extra_pos + y]
        extra_pos += y
        old_pos += z
    return bytes(out)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True)
    ap.add_argument("--from-version", required=True)
    ap.add_argument("--to-version", required=True)
    ap.add_argument("--old", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    old = open(args.old, "rb").read()
    new = open(args.new, "rb").read()
    patch = transcode_gzip(bsdiff4.diff(old, new))
    assert reconstruct(old, patch) == new, "patch does not reconstruct"
    header = {
        "package": args.package,
        "fromVersion": args.from_version,
        "toVersion": args.to_version,
        "oldSha256": sha256(old),
        "patchSha256": sha256(patch),
        "newSha256": sha256(new),
    }
    with open(args.out, "wb") as f:
        f.write(b"ABMDELTA1 " + json.dumps(header).encode() + b"\n")
        f.write(patch)
    print(
        f"{args.out}: delta {len(patch)} bytes vs full {len(new)} "
        f"({len(patch) / len(new) * 100:.1f}%)"
    )
    print(f"oldSha256   {header['oldSha256']}")
    print(f"patchSha256 {header['patchSha256']}")
    print(f"newSha256   {header['newSha256']}")


if __name__ == "__main__":
    main()
