#!/usr/bin/env python3
"""Central delta backfill («مركز دلتا الفرق») for the mirror repo.

After mirror sync, for the latest stable release of every catalog app
in manifest.json, generate `update-from-<version>.delta` assets from
the last DELTA_COUNT (default 10) previous versions already present in
this mirror, uploading the missing ones (idempotent). An existing
delta whose blocks are not gzip (raw bzip2 `BZh`, which Android
cannot apply) or whose patch hash fails is REPAIRED: a corrected
delta is generated and verified first, then the broken asset is
deleted and the corrected one uploaded under the same name. The
builder still generates the newest 3 at publish time; this center
completes to 10 afterwards without lengthening builds or blocking
a release.

Rules (gathered 2026-12-25, Ali delegated the choice: center in the
mirror, builder stays at 3):
- No delta across a signing-key/package rotation: manifest
  `deltaFloor` is the lowest from-version allowed (cloner 1.2.10,
  vibe 2.10.57, phone-agent 1.4.39). Latest == floor => no deltas.
- A delta larger than 80% of the full APK is not uploaded.
- One version/app failing is logged honestly and never stops the rest.
- Time budget DELTA_TIME_BUDGET_MIN (default 55): past it, remaining
  work is deferred to the next run (idempotent), never half-uploaded.
- Zero D1, no new periodic path in the platform: this runs inside the
  existing mirror workflow after sync, plus manual dispatch.

Tokens: GITHUB_TOKEN (this repo, contents: write) for list/download/
upload. Values are never printed.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
COUNT = int(os.environ.get("DELTA_COUNT", "10"))
MAX_RATIO = float(os.environ.get("DELTA_MAX_RATIO", "0.8"))
BUDGET_MIN = float(os.environ.get("DELTA_TIME_BUDGET_MIN", "55"))
DRY_RUN = os.environ.get("DELTA_DRY_RUN") == "1"
ONLY_APP = os.environ.get("DELTA_ONLY_APP", "")
USER_AGENT = "abu-muadh-releases-delta-center"
START = time.monotonic()


def parse_version(text):
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def apk_asset(release):
    apks = [a for a in release.get("assets", [])
            if a["name"].lower().endswith(".apk")]
    if not apks:
        return None
    if len(apks) > 1:
        print(f"  note: {release['tag_name']} has {len(apks)} APKs; "
              "using the largest")
    return max(apks, key=lambda a: a["size"])


def select_targets(releases, app, count=COUNT):
    """(latest_release, [(from_version, from_release, existing), ...]).

    Latest = highest stable version of this app in the mirror with an
    APK. Targets = up to `count` previous versions at/above deltaFloor,
    newest first. `existing` is the delta asset already on the latest
    release for that from-version, or None when missing. Existing
    deltas are inspected, not blindly skipped: a broken-format one
    (raw bzip2 blocks) is replaced, a sound one is left alone."""
    prefix = app["id"] + "-v"
    floor = parse_version(app.get("deltaFloor") or "")
    usable = []
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = rel.get("tag_name") or ""
        if not tag.startswith(prefix):
            continue
        version = parse_version(tag[len(prefix):])
        if version and apk_asset(rel):
            usable.append((version, rel))
    if not usable:
        return None, []
    usable.sort(key=lambda x: x[0])
    latest_version, latest = usable[-1]
    existing = {a["name"]: a for a in latest.get("assets", [])}
    targets = []
    window = 0
    for version, rel in reversed(usable[:-1]):
        if window >= count:
            break
        if floor and version < floor:
            continue
        # Existing (builder) deltas occupy window slots too: the center
        # completes the same last-`count` window, never count more
        # beyond it.
        window += 1
        name = f"update-from-{version[0]}.{version[1]}.{version[2]}.delta"
        targets.append((f"{version[0]}.{version[1]}.{version[2]}", rel,
                        existing.get(name)))
    return latest, targets


def _offset(buf, pos):
    value = int.from_bytes(buf[pos:pos + 8], "little") & ((1 << 63) - 1)
    return -value if buf[pos + 7] & 0x80 else value


def delta_needs_repair(data):
    """True when an existing delta cannot be applied on Android:
    unparseable header/patch, patchSha256 mismatch, or any of the
    three BSDIFF40 blocks not gzip (raw bzip2 `BZh` included).
    A sound gzip delta returns False and is never touched."""
    try:
        nl = data.find(b"\n")
        if nl < 0 or not data.startswith(b"ABMDELTA1 "):
            return True
        header = json.loads(data[10:nl])
        patch = data[nl + 1:]
        if patch[:8] != b"BSDIFF40":
            return True
        if hashlib.sha256(patch).hexdigest() != header.get("patchSha256"):
            return True
        ctrl_len = _offset(patch, 8)
        diff_len = _offset(patch, 16)
        if ctrl_len < 0 or diff_len < 0:
            return True
        if 32 + ctrl_len + diff_len > len(patch):
            return True
        blocks = [patch[32:32 + ctrl_len],
                  patch[32 + ctrl_len:32 + ctrl_len + diff_len],
                  patch[32 + ctrl_len + diff_len:]]
        return not all(b[:2] == b"\x1f\x8b" for b in blocks)
    except Exception:
        return True


def should_upload(delta_size, full_size, max_ratio=MAX_RATIO):
    return 0 < delta_size <= full_size * max_ratio


def request(method, url, data=None, raw=False):
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": USER_AGENT}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    body = None
    if data is not None:
        body = data if raw else json.dumps(data).encode()
        headers["Content-Type"] = ("application/octet-stream" if raw
                                   else "application/json")
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method=method)
    with urllib.request.urlopen(req, timeout=300) as resp:
        payload = resp.read()
        return resp.status, (json.loads(payload) if payload else {})


def list_releases(owner, repo):
    out, page = [], 1
    while True:
        _, batch = request(
            "GET", f"{API}/repos/{owner}/{repo}/releases"
                   f"?per_page=100&page={page}")
        out.extend(batch)
        if len(batch) < 100:
            return out
        page += 1


class StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).hostname != \
                urllib.parse.urlparse(req.full_url).hostname:
            new.remove_header("Authorization")
        return new


def download_asset(asset, dest_path):
    req = urllib.request.Request(asset["url"], headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/octet-stream",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT})
    opener = urllib.request.build_opener(StripAuthRedirectHandler())
    size = 0
    with opener.open(req, timeout=600) as resp, open(dest_path, "wb") as f:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            size += len(chunk)
    if size != asset["size"]:
        raise RuntimeError(f"{asset['name']}: size {size} != {asset['size']}")
    return size


def over_budget():
    return (time.monotonic() - START) / 60.0 > BUDGET_MIN


def backfill_app(owner, repo, app, releases, tmpdir):
    """Returns (uploaded, skipped, failures) counts for one app."""
    latest, targets = select_targets(releases, app)
    if latest is None:
        print(f"[{app['id']}] no stable mirror release; skipped")
        return 0, 0, []
    latest_version = latest["tag_name"][len(app["id"]) + 2:]
    print(f"[{app['id']}] latest {latest_version}, "
          f"{len(targets)} delta(s) in last-{COUNT} window "
          f"({sum(1 for t in targets if t[2] is None)} missing, "
          f"{sum(1 for t in targets if t[2] is not None)} to inspect)")
    if not targets:
        return 0, 0, []
    if not app.get("package"):
        return 0, 0, [f"{app['id']}: manifest has no package"]
    new_apk = apk_asset(latest)
    new_path = os.path.join(tmpdir, f"{app['id']}-new.apk")
    try:
        download_asset(new_apk, new_path)
    except Exception as e:
        return 0, 0, [f"{app['id']} latest APK download: {e}"]
    uploaded = skipped = 0
    failures = []
    make_delta = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "make-delta.py")
    verify_delta = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "verify-delta.py")
    # Missing deltas first: a just-published release is completed
    # before re-inspecting existing deltas of the same app.
    targets = sorted(targets, key=lambda t: t[2] is not None)
    for from_version, from_rel, existing in targets:
        name = f"update-from-{from_version}.delta"
        if over_budget():
            print(f"  DEFER {name}: time budget {BUDGET_MIN}min reached; "
                  "next run continues")
            skipped += 1
            continue
        try:
            if existing is not None:
                # Inspect, never blindly skip: a raw-bzip2 delta can
                # never be applied on Android and must be replaced.
                probe_path = os.path.join(tmpdir, f"{app['id']}-probe.delta")
                download_asset(existing, probe_path)
                with open(probe_path, "rb") as f:
                    probe = f.read()
                if not delta_needs_repair(probe):
                    print(f"  OK {name}: existing delta is sound gzip, "
                          "left alone")
                    skipped += 1
                    continue
                print(f"  REPAIR {name}: existing delta is broken-format "
                      "(not gzip); generating corrected replacement")
            old_path = os.path.join(tmpdir, f"{app['id']}-old.apk")
            download_asset(apk_asset(from_rel), old_path)
            out_path = os.path.join(tmpdir, name)
            proc = subprocess.run(
                [sys.executable, make_delta,
                 "--package", app["package"],
                 "--from-version", from_version,
                 "--to-version", latest_version,
                 "--old", old_path, "--new", new_path,
                 "--out", out_path],
                capture_output=True, text=True, timeout=900)
            if proc.returncode != 0:
                raise RuntimeError(
                    "make-delta failed: " + (proc.stderr or proc.stdout)[-300:])
            # Pre-publish gate: gzip block magic + rebuild from the
            # real old APK to the new hash. A delta that fails is
            # never uploaded (and never replaces an existing asset).
            gate = subprocess.run(
                [sys.executable, verify_delta,
                 "--delta", out_path, "--old", old_path],
                capture_output=True, text=True, timeout=900)
            if gate.returncode != 0:
                raise RuntimeError(
                    "verify-delta gate rejected generated delta: "
                    + (gate.stdout or gate.stderr)[-300:])
            delta_size = os.path.getsize(out_path)
            if not should_upload(delta_size, new_apk["size"]):
                print(f"  SKIP {name}: {delta_size} bytes exceeds "
                      f"{int(MAX_RATIO * 100)}% of full {new_apk['size']}")
                skipped += 1
                continue
            if DRY_RUN:
                action = "replace broken" if existing else "upload"
                print(f"  DRY-RUN would {action} {name} ({delta_size} bytes)")
                uploaded += 1
                continue
            if existing is not None:
                # Corrected replacement is generated and verified;
                # only now delete the broken asset (same-name upload
                # would otherwise conflict). If the upload then
                # fails, the next run regenerates the missing delta.
                request("DELETE",
                        f"{API}/repos/{owner}/{repo}/releases/assets/"
                        f"{existing['id']}")
                print(f"  deleted broken {name} asset {existing['id']}")
            with open(out_path, "rb") as f:
                data = f.read()
            _, asset = request(
                "POST",
                f"{UPLOADS}/repos/{owner}/{repo}/releases/{latest['id']}"
                f"/assets?name={urllib.parse.quote(name)}",
                data=data, raw=True)
            if asset.get("size") != delta_size:
                raise RuntimeError(
                    f"uploaded size {asset.get('size')} != {delta_size}")
            print(f"  OK {name}: {delta_size} bytes "
                  f"({delta_size / new_apk['size'] * 100:.1f}% of full)")
            uploaded += 1
        except Exception as e:  # one version never stops the rest
            failures.append(f"{app['id']} {name}: {e}")
            print(f"  FAIL {name}: {e}", file=sys.stderr)
    return uploaded, skipped, failures


def app_order(apps, releases):
    """Apps with missing deltas first, newest latest-release first
    among them, so a fresh publish never waits behind re-inspection
    of complete apps earlier in the manifest."""
    def key(app):
        latest, targets = select_targets(releases, app)
        missing = sum(1 for t in targets if t[2] is None)
        published = (latest or {}).get("published_at") or ""
        return (missing == 0, _ReverseStr(published))
    return sorted(apps, key=key)


class _ReverseStr(str):
    def __lt__(self, other):
        return str(self) > str(other)


def main():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    owner = manifest["owner"]
    repo = os.environ.get(
        "GITHUB_REPOSITORY", f"{owner}/abu-muadh-releases").split("/")[-1]
    if not TOKEN and not DRY_RUN:
        print("GITHUB_TOKEN missing", file=sys.stderr)
        return 1
    releases = list_releases(owner, repo)
    print(f"Mirror releases listed: {len(releases)}")
    total_up = total_skip = 0
    failures = []
    with tempfile.TemporaryDirectory(prefix="delta-center-") as tmpdir:
        for app in app_order(manifest["apps"], releases):
            if ONLY_APP and app["id"] != ONLY_APP:
                continue
            try:
                up, skip, fails = backfill_app(owner, repo, app,
                                               releases, tmpdir)
            except Exception as e:  # one app never stops the others
                up, skip, fails = 0, 0, [f"{app['id']}: {e}"]
                print(f"[{app['id']}] FAIL: {e}", file=sys.stderr)
            total_up += up
            total_skip += skip
            failures.extend(fails)
    print(f"Delta center done: uploaded={total_up} skipped/deferred="
          f"{total_skip} failures={len(failures)} "
          f"elapsed={(time.monotonic() - START) / 60.0:.1f}min")
    if failures:
        print("FAILURES:\n" + "\n".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
