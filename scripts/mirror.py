#!/usr/bin/env python3
"""Mirror the latest + previous release of each catalog app into this repo.

Releases-only mirror: copies *.apk and *.delta assets, same file names,
under a unique tag per app+version (e.g. sadiq-v1.6.3). Idempotent:
existing assets with matching size and SHA-256 digest are skipped.
Never deletes a release. Uses only this repo's workflow token
(contents: write on this repository); source repos are read as public.
"""
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
DRY_RUN = os.environ.get("MIRROR_DRY_RUN") == "1"


def parse_version(tag):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", tag or "")
    return tuple(int(x) for x in m.groups()) if m else None


def wanted_assets(release):
    return [a for a in release.get("assets", [])
            if a["name"].lower().endswith((".apk", ".delta"))]


def has_apk(release):
    return any(a["name"].lower().endswith(".apk") for a in release.get("assets", []))


def select_current_previous(releases):
    """Current = most recently published release with an APK (matches the
    showcase catalog). Previous = highest semver strictly below current."""
    usable = [r for r in releases
              if not r.get("draft") and not r.get("prerelease")
              and parse_version(r["tag_name"]) and has_apk(r)]
    if not usable:
        return None, None
    current = max(usable, key=lambda r: r.get("published_at") or "")
    cv = parse_version(current["tag_name"])
    below = [r for r in usable if parse_version(r["tag_name"]) < cv]
    previous = max(below, key=lambda r: parse_version(r["tag_name"])) if below else None
    return current, previous


def mirror_tag(app_id, source_tag):
    v = parse_version(source_tag)
    return f"{app_id}-v{v[0]}.{v[1]}.{v[2]}"


def request(method, url, data=None, raw=False, content_type="application/json"):
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "abu-muadh-releases-mirror"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    body = None
    if data is not None:
        body = data if raw else json.dumps(data).encode()
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=300) as resp:
        payload = resp.read()
        return resp.status, (json.loads(payload) if payload else {})


def list_releases(owner, repo):
    out, page = [], 1
    while True:
        _, batch = request("GET", f"{API}/repos/{owner}/{repo}/releases?per_page=100&page={page}")
        out.extend(batch)
        if len(batch) < 100:
            return out
        page += 1


def download(url):
    req = urllib.request.Request(url, headers={"User-Agent": "abu-muadh-releases-mirror"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return resp.read()


def ensure_release(owner, repo, tag, name, body):
    try:
        _, rel = request("GET", f"{API}/repos/{owner}/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}")
        return rel
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    _, rel = request("POST", f"{API}/repos/{owner}/{repo}/releases",
                     {"tag_name": tag, "name": name, "body": body,
                      "draft": False, "prerelease": False})
    return rel


def sync_release(owner, mirror_repo, app, source):
    tag = mirror_tag(app["id"], source["tag_name"])
    assets = wanted_assets(source)
    print(f"[{app['id']}] {app['sourceRepo']} {source['tag_name']} -> {tag} "
          f"assets={[a['name'] for a in assets]}")
    if DRY_RUN:
        return tag, "dry-run"
    body = (f"مرآة إصدار من المستودع المصدر: {source['html_url']}\n\n"
            + (source.get("body") or ""))
    rel = ensure_release(owner, mirror_repo, tag,
                         f"{app['id']} {source['tag_name']}", body)
    existing = {a["name"]: a for a in rel.get("assets", [])}
    for asset in assets:
        cur = existing.get(asset["name"])
        if cur and cur["size"] == asset["size"] and \
                (not asset.get("digest") or cur.get("digest") == asset["digest"]):
            print(f"  skip {asset['name']} (already mirrored, size+digest match)")
            continue
        data = download(asset["browser_download_url"])
        if len(data) != asset["size"]:
            raise RuntimeError(f"{asset['name']}: size {len(data)} != source {asset['size']}")
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        if asset.get("digest") and digest != asset["digest"]:
            raise RuntimeError(f"{asset['name']}: sha256 mismatch vs source digest")
        if cur:
            request("DELETE", f"{API}/repos/{owner}/{mirror_repo}/releases/assets/{cur['id']}")
        name_q = urllib.parse.quote(asset["name"])
        request("POST",
                f"{UPLOADS}/repos/{owner}/{mirror_repo}/releases/{rel['id']}/assets?name={name_q}",
                data=data, raw=True, content_type="application/octet-stream")
        print(f"  uploaded {asset['name']} size={len(data)} {digest}")
    return tag, "ok"


def main():
    with open(os.path.join(os.path.dirname(__file__), "..", "manifest.json"),
              encoding="utf-8") as f:
        manifest = json.load(f)
    owner = manifest["owner"]
    mirror_repo = os.environ.get("GITHUB_REPOSITORY", f"{owner}/abu-muadh-releases").split("/")[-1]
    failures = []
    for app in manifest["apps"]:
        try:
            releases = list_releases(owner, app["sourceRepo"])
            current, previous = select_current_previous(releases)
            if not current:
                raise RuntimeError("no usable release found")
            for source in [x for x in (previous, current) if x]:
                sync_release(owner, mirror_repo, app, source)
        except Exception as e:  # keep going: partial failure must not block others
            failures.append(f"{app['id']}: {e}")
            print(f"[{app['id']}] FAILED: {e}", file=sys.stderr)
    if failures:
        print("FAILURES:\n" + "\n".join(failures), file=sys.stderr)
        return 1
    print("Mirror sync complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
