#!/usr/bin/env python3
"""Mirror the latest + previous release of each catalog app into this repo.

Releases-only mirror: copies *.apk and *.delta assets, same file names,
under a unique tag per app+version (e.g. sadiq-v1.6.3). Idempotent:
existing assets with matching size and SHA-256 digest are skipped.
Never deletes a release. Extra .apk/.delta assets no longer in the
source release (and orphan .mirror-tmp temps) are pruned, but only
after every wanted asset is installed and verified.

Tokens (values are never printed or stored):
- GITHUB_TOKEN: this repo's workflow token (contents: write here only).
  Used for every write to the mirror repo.
- MIRROR_SOURCE_TOKEN: optional read-only PAT (Contents: read) covering
  the private source repos, supplied as an Actions secret. Used only to
  read source releases and download their assets through the GitHub API
  (browser_download_url needs a browser session for private repos).
  Without it, public sources mirror as before and private ones fail with
  a clear per-app error; a token that does not cover a public source
  (404) or has expired/been revoked (401/403) falls back to a public
  read so public apps keep mirroring; private sources then fail with a
  clear error naming the token problem.

Publish safety: a new mirror release is created as a DRAFT, every asset
is downloaded, size+SHA-256 verified, uploaded and verified, and only
then is the draft published — a failed download/upload leaves an
unpublished draft, never a public empty/partial release. Replacing an
asset in a published release uploads the verified replacement under a
temporary name first and deletes the old asset only once the replacement
is in place, so a failure never loses a good asset.
"""
import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
SOURCE_TOKEN = os.environ.get("MIRROR_SOURCE_TOKEN", "")
DRY_RUN = os.environ.get("MIRROR_DRY_RUN") == "1"
TMP_SUFFIX = ".mirror-tmp"
USER_AGENT = "abu-muadh-releases-mirror"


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


def request(method, url, data=None, raw=False, content_type="application/json",
            token=None):
    """GitHub API call. token=None means the mirror write token; pass an
    explicit token (or "" for none) for source reads."""
    if token is None:
        token = TOKEN
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        body = data if raw else json.dumps(data).encode()
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=300) as resp:
        payload = resp.read()
        return resp.status, (json.loads(payload) if payload else {})


def _list_releases(owner, repo, token):
    out, page = [], 1
    while True:
        _, batch = request(
            "GET", f"{API}/repos/{owner}/{repo}/releases?per_page=100&page={page}",
            token=token)
        out.extend(batch)
        if len(batch) < 100:
            return out
        page += 1


def _is_rate_limited(error):
    """GitHub primary/secondary rate limit (Konan 2026-12-20): 429, or
    403 with X-RateLimit-Remaining: 0 / Retry-After. Not a dead PAT."""
    if error.code == 429:
        return True
    if error.code != 403:
        return False
    headers = error.headers or error.hdrs
    if headers is None:
        return False
    remaining = headers.get("X-RateLimit-Remaining")
    return (remaining is not None and str(remaining).strip() == "0") or \
        headers.get("Retry-After") is not None


def list_releases(owner, repo, source=False):
    """List releases. For a source repo, read with MIRROR_SOURCE_TOKEN when
    set (private sources); if that token cannot see the repo, retry as a
    public read so a PAT scoped to the private repos never breaks the
    public ones. A source that stays unreadable fails with a clear error
    naming the missing secret, without affecting other apps."""
    if not source:
        return _list_releases(owner, repo, TOKEN)
    auth_error = None
    rate_limited = False
    if SOURCE_TOKEN:
        try:
            return _list_releases(owner, repo, SOURCE_TOKEN)
        except urllib.error.HTTPError as e:
            # 404: PAT does not cover this repo. 401/403: PAT expired or
            # revoked. Either way fall back to a public read so public
            # sources keep mirroring; a private source then fails below
            # with a clear error naming the token problem.
            if _is_rate_limited(e):
                # Rate limit on the source token: try the public read
                # with the workflow token; never blame the PAT.
                rate_limited = True
            elif e.code not in (401, 403, 404):
                raise
            else:
                auth_error = e.code
    try:
        return _list_releases(owner, repo, TOKEN)
    except urllib.error.HTTPError as e:
        if rate_limited or _is_rate_limited(e):
            raise RuntimeError(
                f"source repo {owner}/{repo} not readable: GitHub API "
                "rate limit hit — retry after the limit resets; this "
                "is not a MIRROR_SOURCE_TOKEN problem") from e
        if e.code not in (401, 403, 404):
            raise
        if auth_error in (401, 403):
            raise RuntimeError(
                f"source repo {owner}/{repo} not readable: "
                f"MIRROR_SOURCE_TOKEN was rejected (HTTP {auth_error} — "
                "expired or revoked) and the repo is not publicly "
                "readable; renew the PAT (Contents: read) and update the "
                "MIRROR_SOURCE_TOKEN Actions secret") from e
        if SOURCE_TOKEN:
            raise RuntimeError(
                f"source repo {owner}/{repo} not readable (HTTP {e.code}): "
                "MIRROR_SOURCE_TOKEN is set but cannot read it — check the "
                "PAT covers this repo with Contents: read") from e
        raise RuntimeError(
            f"source repo {owner}/{repo} not readable (HTTP {e.code}): "
            "private source repos need the MIRROR_SOURCE_TOKEN Actions "
            "secret (read-only PAT, Contents: read); public repos mirror "
            "without it") from e


class StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Asset downloads redirect from api.github.com to a signed storage URL;
    forwarding Authorization there makes the storage host reject the
    request, so drop it when the host changes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).hostname != \
                urllib.parse.urlparse(req.full_url).hostname:
            new.remove_header("Authorization")
        return new


def download_request(asset):
    """Private-repo assets download through the API asset URL with the
    source token; without a source token, the public browser URL."""
    if SOURCE_TOKEN and asset.get("url"):
        return urllib.request.Request(asset["url"], headers={
            "Authorization": f"Bearer {SOURCE_TOKEN}",
            "Accept": "application/octet-stream",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT})
    return urllib.request.Request(asset["browser_download_url"],
                                  headers={"User-Agent": USER_AGENT})


def _download_once(req, dest_path):
    opener = urllib.request.build_opener(StripAuthRedirectHandler())
    hasher, size = hashlib.sha256(), 0
    with opener.open(req, timeout=600) as resp, open(dest_path, "wb") as f:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            hasher.update(chunk)
            size += len(chunk)
    return size, "sha256:" + hasher.hexdigest()


def download_asset(asset, dest_path):
    """Download one source asset to dest_path; return (size, sha256 digest).
    If the source token cannot read this asset (e.g. a public repo outside
    the PAT's selection), fall back to the public browser URL."""
    try:
        return _download_once(download_request(asset), dest_path)
    except urllib.error.HTTPError as e:
        if not (SOURCE_TOKEN and asset.get("url")
                and asset.get("browser_download_url")):
            raise
        print(f"  API download of {asset['name']} failed (HTTP {e.code}); "
              "retrying public URL")
        return _download_once(
            urllib.request.Request(asset["browser_download_url"],
                                   headers={"User-Agent": USER_AGENT}),
            dest_path)


def asset_matches(existing, source_asset):
    return bool(existing) and existing["size"] == source_asset["size"] and \
        (not source_asset.get("digest")
         or existing.get("digest") == source_asset["digest"])


CENTRAL_DELTA = re.compile(r"^update-from-\d+\.\d+\.\d+\.delta$",
                           re.IGNORECASE)


def extra_assets(mirror_assets, wanted):
    """Mirror assets to prune: .apk/.delta no longer in the source list,
    plus orphan .mirror-tmp temps. Wanted names and other extensions
    are never pruned. Central deltas (update-from-<version>.delta,
    generated by scripts/delta_backfill.py after sync) are never
    pruned either: the source release does not know them, and pruning
    them would erase the delta center's work on the next mirror run."""
    wanted_names = {a["name"] for a in wanted}
    return [a for a in mirror_assets
            if a["name"] not in wanted_names
            and not CENTRAL_DELTA.match(a["name"])
            and a["name"].lower().endswith((".apk", ".delta", TMP_SUFFIX))]


def find_release(owner, repo, tag):
    """Existing mirror release for tag, published preferred over draft.
    Listed rather than fetched by tag: a draft's tag does not exist as a
    git ref until publication, so get-by-tag cannot resume a draft."""
    matches = [r for r in list_releases(owner, repo) if r["tag_name"] == tag]
    if not matches:
        return None
    published = [r for r in matches if not r.get("draft")]
    if published:
        if len(matches) > len(published):
            print(f"  note: {len(matches) - len(published)} stray draft(s) "
                  f"for {tag} ignored")
        return published[0]
    if len(matches) > 1:
        print(f"  note: {len(matches)} drafts for {tag}; resuming the first")
    return matches[0]


def sync_release(owner, mirror_repo, app, source):
    tag = mirror_tag(app["id"], source["tag_name"])
    assets = wanted_assets(source)
    print(f"[{app['id']}] {app['sourceRepo']} {source['tag_name']} -> {tag} "
          f"assets={[a['name'] for a in assets]}")
    if DRY_RUN:
        return tag, "dry-run"
    name = f"{app['id']} {source['tag_name']}"
    body = (f"مرآة إصدار من المستودع المصدر: {source['html_url']}\n\n"
            + (source.get("body") or ""))
    existing = find_release(owner, mirror_repo, tag)
    existing_assets = {a["name"]: a for a in existing.get("assets", [])} \
        if existing else {}

    # Plan per asset: skip (already mirrored), staged (verified temp from
    # an interrupted run), or download. Downloads happen before ANY
    # mutation, so a download/verify failure changes nothing.
    staged, to_download = {}, []
    for asset in assets:
        if asset_matches(existing_assets.get(asset["name"]), asset):
            print(f"  skip {asset['name']} (already mirrored, size+digest match)")
        elif asset_matches(existing_assets.get(asset["name"] + TMP_SUFFIX), asset):
            staged[asset["name"]] = existing_assets[asset["name"] + TMP_SUFFIX]
            print(f"  staged {asset['name']} (temp asset from interrupted run)")
        else:
            to_download.append(asset)
    name_body_stale = bool(existing) and (
        existing.get("name") != name or (existing.get("body") or "") != body)
    if existing and not existing.get("draft") and not staged and not to_download \
            and not extra_assets(existing_assets.values(), assets) \
            and not name_body_stale:
        return tag, "ok"

    downloaded = {}
    try:
        for asset in to_download:
            fd, path = tempfile.mkstemp(prefix="mirror-asset-")
            os.close(fd)
            downloaded[asset["name"]] = path
            size, digest = download_asset(asset, path)
            if size != asset["size"]:
                raise RuntimeError(
                    f"{asset['name']}: size {size} != source {asset['size']}")
            if asset.get("digest") and digest != asset["digest"]:
                raise RuntimeError(f"{asset['name']}: sha256 mismatch vs source digest")
            print(f"  downloaded {asset['name']} size={size} {digest}")

        rel = existing
        if rel is None:
            _, rel = request("POST", f"{API}/repos/{owner}/{mirror_repo}/releases",
                             {"tag_name": tag, "name": name, "body": body,
                              "draft": True, "prerelease": False})
            print(f"  created draft release {tag}")

        # Upload every replacement under a temp name and verify it before
        # touching any existing asset.
        for asset in to_download:
            tmp_name = asset["name"] + TMP_SUFFIX
            stale_tmp = existing_assets.get(tmp_name)
            if stale_tmp:  # temp only; never a good published asset
                request("DELETE",
                        f"{API}/repos/{owner}/{mirror_repo}/releases/assets/{stale_tmp['id']}")
            with open(downloaded[asset["name"]], "rb") as f:
                data = f.read()
            _, uploaded = request(
                "POST",
                f"{UPLOADS}/repos/{owner}/{mirror_repo}/releases/{rel['id']}"
                f"/assets?name={urllib.parse.quote(tmp_name)}",
                data=data, raw=True, content_type="application/octet-stream")
            if not asset_matches(uploaded, asset):
                raise RuntimeError(
                    f"{asset['name']}: uploaded temp asset failed verification "
                    f"(size {uploaded.get('size')} vs {asset['size']})")
            staged[asset["name"]] = uploaded
            print(f"  uploaded {tmp_name} (verified)")

        # Swap: only now may an old asset be deleted, with its verified
        # replacement already in the release under the temp name.
        for asset in assets:
            tmp = staged.get(asset["name"])
            if not tmp:
                continue
            cur = existing_assets.get(asset["name"])
            if cur:
                request("DELETE",
                        f"{API}/repos/{owner}/{mirror_repo}/releases/assets/{cur['id']}")
            request("PATCH",
                    f"{API}/repos/{owner}/{mirror_repo}/releases/assets/{tmp['id']}",
                    {"name": asset["name"]})
            print(f"  installed {asset['name']}")

        # Final completeness check before anything becomes public.
        _, final_assets = request(
            "GET", f"{API}/repos/{owner}/{mirror_repo}/releases/{rel['id']}"
                   "/assets?per_page=100")
        final = {a["name"]: a for a in final_assets}
        incomplete = [a["name"] for a in assets
                      if not asset_matches(final.get(a["name"]), a)]
        if incomplete:
            raise RuntimeError(
                f"{tag} incomplete {incomplete}; left unpublished for retry")

        # Prune extras only now: every wanted asset is installed and
        # verified, so a failure above deleted nothing extra, and a
        # draft still goes public only after the prune.
        for extra in extra_assets(final_assets, assets):
            request("DELETE",
                    f"{API}/repos/{owner}/{mirror_repo}/releases/assets/{extra['id']}")
            print(f"  pruned extra {extra['name']}")

        if rel.get("draft"):
            request("PATCH", f"{API}/repos/{owner}/{mirror_repo}/releases/{rel['id']}",
                    {"draft": False, "name": name, "body": body})
            print(f"  published {tag}")
        elif name_body_stale:
            # Source name/notes edited after first publish: converge the
            # mirror's name/body too, even when assets already match.
            request("PATCH", f"{API}/repos/{owner}/{mirror_repo}/releases/{rel['id']}",
                    {"name": name, "body": body})
            print(f"  updated name/body of {tag}")
    finally:
        for path in downloaded.values():
            try:
                os.unlink(path)
            except OSError:
                pass
    return tag, "ok"


def sync_app(owner, mirror_repo, app):
    """Sync one app's previous + current releases. Each release gets its
    own try: a failing previous must never block the current (the one
    users download), and failures are collected, not raised."""
    try:
        releases = list_releases(owner, app["sourceRepo"], source=True)
        current, previous = select_current_previous(releases)
        if not current:
            raise RuntimeError("no usable release found")
    except Exception as e:  # keep going: one app must not block the others
        print(f"[{app['id']}] FAILED: {e}", file=sys.stderr)
        return [f"{app['id']}: {e}"]
    failures = []
    for source in [x for x in (previous, current) if x]:
        try:
            sync_release(owner, mirror_repo, app, source)
        except Exception as e:
            failures.append(f"{app['id']} {source['tag_name']}: {e}")
            print(f"[{app['id']}] FAILED {source['tag_name']}: {e}",
                  file=sys.stderr)
    return failures


def main():
    with open(os.path.join(os.path.dirname(__file__), "..", "manifest.json"),
              encoding="utf-8") as f:
        manifest = json.load(f)
    owner = manifest["owner"]
    mirror_repo = os.environ.get("GITHUB_REPOSITORY", f"{owner}/abu-muadh-releases").split("/")[-1]
    print("Source token (MIRROR_SOURCE_TOKEN): "
          + ("present" if SOURCE_TOKEN else "absent — public sources only"))
    failures = []
    for app in manifest["apps"]:
        if app.get("mirror") is False:
            # Delta-center-only entry (builder apps: showcase, vibe,
            # cloner, phone-agent, ai-control): they publish straight
            # into this repo, so syncing their private sources here is
            # redundant and only fails the run when MIRROR_SOURCE_TOKEN
            # cannot read one (phone-agent, Mirror #51). Present in the
            # manifest for package and delta floor only.
            print(f"[{app['id']}] mirror=false; delta-center only, skipped")
            continue
        failures.extend(sync_app(owner, mirror_repo, app))
    if failures:
        print("FAILURES:\n" + "\n".join(failures), file=sys.stderr)
        return 1
    print("Mirror sync complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
