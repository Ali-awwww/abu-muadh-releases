#!/usr/bin/env python3
"""Pre-publish gate for ABMDELTA1 deltas.

A delta may be published only if ALL of these hold:
- header parses and patchSha256 matches the patch bytes;
- the three BSDIFF40 blocks (ctrl/diff/extra) are gzip
  (magic 1f 8b) -- Android has no bzip2 in its standard
  library, so a raw bzip2 block (BZh) can never be applied
  on the phone and must never be published;
- applying the patch to the real old APK reconstructs bytes
  whose SHA-256 equals the header newSha256 (and, when given,
  the expected new APK hash).

Usage:
  python3 scripts/verify-delta.py --delta update-from-1.2.4.delta \
      --old app-v1.2.4.apk [--expect-new-sha256 <hex>]

Exit 0 = publishable. Exit 1 = do not publish this delta
(full APK only); the reason is printed on one line.
"""
import argparse
import gzip
import hashlib
import json
import sys


def _offset(buf, pos):
    value = int.from_bytes(buf[pos:pos + 8], "little") & ((1 << 63) - 1)
    return -value if buf[pos + 7] & 0x80 else value


def parse_delta(data):
    """Return (header, patch, [ctrl, diff, extra] block bytes)."""
    nl = data.find(b"\n")
    if nl < 0 or not data.startswith(b"ABMDELTA1 "):
        raise ValueError("bad ABMDELTA1 header line")
    header = json.loads(data[10:nl])
    patch = data[nl + 1:]
    if patch[:8] != b"BSDIFF40":
        raise ValueError("patch is not BSDIFF40")
    if hashlib.sha256(patch).hexdigest() != header.get("patchSha256"):
        raise ValueError("patchSha256 mismatch")
    ctrl_len = _offset(patch, 8)
    diff_len = _offset(patch, 16)
    new_size = _offset(patch, 24)
    if ctrl_len < 0 or diff_len < 0 or new_size < 0:
        raise ValueError("negative block length")
    if 32 + ctrl_len + diff_len > len(patch):
        raise ValueError("block lengths exceed patch size")
    blocks = [patch[32:32 + ctrl_len],
              patch[32 + ctrl_len:32 + ctrl_len + diff_len],
              patch[32 + ctrl_len + diff_len:]]
    return header, patch, blocks, new_size


def block_magics(data):
    """First 4 bytes of each block, e.g. [b'BZh9', ...] or gzip."""
    _, _, blocks, _ = parse_delta(data)
    return [b[:4] for b in blocks]


def is_publishable_format(data):
    """Format-only check (no old APK needed): header, patch hash,
    and gzip magic on all three blocks."""
    try:
        _, _, blocks, _ = parse_delta(data)
    except Exception:
        return False
    return all(b[:2] == b"\x1f\x8b" for b in blocks)


def reconstruct(old, blocks, new_size):
    ctrl = gzip.decompress(blocks[0])
    diff = gzip.decompress(blocks[1])
    extra = gzip.decompress(blocks[2])
    out = bytearray()
    old_pos = ctrl_pos = diff_pos = extra_pos = 0
    while len(out) < new_size:
        if ctrl_pos + 24 > len(ctrl):
            raise ValueError("ctrl block exhausted")
        x = _offset(ctrl, ctrl_pos)
        y = _offset(ctrl, ctrl_pos + 8)
        z = _offset(ctrl, ctrl_pos + 16)
        ctrl_pos += 24
        if x < 0 or y < 0 or (x + y == 0 and z == 0):
            raise ValueError("zero-progress triplet")
        if diff_pos + x > len(diff) or extra_pos + y > len(extra):
            raise ValueError("diff/extra block exhausted")
        for i in range(x):
            old_byte = old[old_pos + i] if 0 <= old_pos + i < len(old) else 0
            out.append((old_byte + diff[diff_pos + i]) & 0xFF)
        old_pos += x
        diff_pos += x
        out += extra[extra_pos:extra_pos + y]
        extra_pos += y
        old_pos += z
    if len(out) != new_size:
        raise ValueError("reconstructed size mismatch")
    if diff_pos != len(diff) or extra_pos != len(extra):
        raise ValueError("blocks not fully consumed")
    if ctrl_pos != len(ctrl):
        raise ValueError("ctrl block not fully consumed")
    return bytes(out)


def verify(delta_path, old_path, expect_new_sha256=""):
    data = open(delta_path, "rb").read()
    header, _, blocks, new_size = parse_delta(data)
    magics = [b[:4] for b in blocks]
    if not all(b[:2] == b"\x1f\x8b" for b in blocks):
        raise ValueError(f"block magic not gzip: {magics}")
    old = open(old_path, "rb").read()
    if hashlib.sha256(old).hexdigest() != header.get("oldSha256"):
        raise ValueError("oldSha256 does not match old APK")
    rebuilt = reconstruct(old, blocks, new_size)
    rebuilt_sha = hashlib.sha256(rebuilt).hexdigest()
    if rebuilt_sha != header.get("newSha256"):
        raise ValueError("rebuilt SHA-256 != header newSha256")
    if expect_new_sha256 and rebuilt_sha != expect_new_sha256:
        raise ValueError("rebuilt SHA-256 != expected new APK SHA-256")
    return header


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--delta", required=True)
    ap.add_argument("--old", required=True)
    ap.add_argument("--expect-new-sha256", default="")
    args = ap.parse_args()
    try:
        header = verify(args.delta, args.old, args.expect_new_sha256)
    except Exception as e:
        print(f"REJECT delta: {e}")
        return 1
    print(f"OK delta {header.get('fromVersion')}->{header.get('toVersion')} "
          "gzip blocks, rebuild verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
