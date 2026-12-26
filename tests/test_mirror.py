#!/usr/bin/env python3
"""Unit tests for scripts/mirror.py — no network, fake GitHub API.

Covers: private-source token reads, draft-safe publishing (a failed
upload never leaves a public empty/partial release), and replacement
that never deletes a good asset before its verified replacement exists.
"""
import copy
import hashlib
import importlib.util
import os
import sys
import unittest
import urllib.error
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
spec = importlib.util.spec_from_file_location(
    "mirror", os.path.join(os.path.dirname(__file__), "..", "scripts", "mirror.py"))
mirror = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mirror)


def digest_of(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def http_error(url, code, headers=None):
    hdrs = None
    if headers:
        import email.message
        hdrs = email.message.Message()
        for k, v in headers.items():
            hdrs[k] = v
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs=hdrs, fp=None)


class FakeGitHub:
    """In-memory stand-in for mirror.request + mirror.download_asset."""

    def __init__(self):
        self.releases = []          # mirror-repo releases
        self.calls = []             # (method, url, token)
        self.next_id = 1
        self.fail_upload_names = set()
        self.corrupt_upload_names = set()
        self.source_bytes = {}      # asset name -> bytes served on download
        self.download_calls = []
        self.source_list_status = {}  # token -> HTTP code for source listing
        self.source_list_headers = {}  # token -> response headers

    def _new_id(self):
        self.next_id += 1
        return self.next_id

    def add_release(self, tag, draft, assets, name=None, body=""):
        rel = {"id": self._new_id(), "tag_name": tag, "draft": draft,
               "name": name if name is not None else tag, "body": body,
               "assets": []}
        for name, data in assets.items():
            rel["assets"].append({"id": self._new_id(), "name": name,
                                   "size": len(data), "digest": digest_of(data)})
        self.releases.append(rel)
        return rel

    def release(self, tag):
        return next(r for r in self.releases if r["tag_name"] == tag)

    def request(self, method, url, data=None, raw=False,
                content_type="application/json", token=None):
        self.calls.append((method, url, token))
        path = urllib.parse.urlparse(url).path
        parts = [p for p in path.split("/") if p]
        # /repos/{owner}/{repo}/releases...
        if parts[-1] == "releases" and method == "GET":
            repo = parts[2]
            if repo != "abu-muadh-releases":  # source listing
                code = self.source_list_status.get(token, 200)
                if code != 200:
                    raise http_error(url, code,
                                     self.source_list_headers.get(token))
                return 200, []
            return 200, copy.deepcopy(self.releases)
        if parts[-1] == "releases" and method == "POST":
            rel = {"id": self._new_id(), "tag_name": data["tag_name"],
                   "draft": data.get("draft", False), "name": data.get("name", ""),
                   "body": data.get("body", ""), "assets": []}
            self.releases.append(rel)
            return 201, copy.deepcopy(rel)
        if len(parts) >= 2 and parts[-2] == "releases" and parts[-1] == "tags":
            raise http_error(url, 404)
        if "/releases/tags/" in path and method == "GET":
            tag = urllib.parse.unquote(path.rsplit("/", 1)[-1])
            for rel in self.releases:
                if rel["tag_name"] == tag and not rel["draft"]:
                    return 200, copy.deepcopy(rel)
            raise http_error(url, 404)
        if parts[-1] == "assets" and method == "POST":  # upload
            name = urllib.parse.parse_qs(
                urllib.parse.urlparse(url).query)["name"][0]
            if name in self.fail_upload_names:
                raise http_error(url, 500)
            rel_id = int(parts[-2])
            rel = next(r for r in self.releases if r["id"] == rel_id)
            size = len(data) + (1 if name in self.corrupt_upload_names else 0)
            asset = {"id": self._new_id(), "name": name, "size": size,
                     "digest": digest_of(data)}
            rel["assets"].append(asset)
            return 201, copy.deepcopy(asset)
        if parts[-1] == "assets" and method == "GET":
            rel_id = int(parts[-2])
            rel = next(r for r in self.releases if r["id"] == rel_id)
            return 200, copy.deepcopy(rel["assets"])
        if parts[-2] == "assets" and method == "DELETE":
            asset_id = int(parts[-1])
            for rel in self.releases:
                rel["assets"] = [a for a in rel["assets"] if a["id"] != asset_id]
            return 204, {}
        if parts[-2] == "assets" and method == "PATCH":
            asset_id = int(parts[-1])
            for rel in self.releases:
                for asset in rel["assets"]:
                    if asset["id"] == asset_id:
                        asset["name"] = data["name"]
                        return 200, copy.deepcopy(asset)
            raise http_error(url, 404)
        if parts[-2] == "releases" and method == "PATCH":
            rel_id = int(parts[-1])
            rel = next(r for r in self.releases if r["id"] == rel_id)
            rel.update({k: v for k, v in data.items() if k in ("draft", "name", "body")})
            return 200, copy.deepcopy(rel)
        raise AssertionError(f"unexpected request {method} {url}")

    def download_asset(self, asset, dest_path):
        self.download_calls.append(asset["name"])
        data = self.source_bytes[asset["name"]]
        with open(dest_path, "wb") as f:
            f.write(data)
        return len(data), digest_of(data)


def source_release(tag, files):
    return {"tag_name": tag, "html_url": f"https://example.test/{tag}",
            "body": "notes", "draft": False, "prerelease": False,
            "published_at": "2026-12-17T00:00:00Z",
            "assets": [{"name": name, "size": len(data), "digest": digest_of(data),
                        "url": f"https://api.github.com/repos/o/r/releases/assets/{i}",
                        "browser_download_url": f"https://example.test/dl/{name}"}
                       for i, (name, data) in enumerate(files.items())]}


APP = {"id": "showcase", "sourceRepo": "apps-showcase"}


def expected_name_body(tag, notes="notes"):
    return (f"showcase {tag}",
            f"مرآة إصدار من المستودع المصدر: https://example.test/{tag}\n\n{notes}")
APK = b"fake-apk-bytes-v2"
DELTA = b"fake-delta-bytes"


class MirrorTestCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeGitHub()
        self._saved = (mirror.request, mirror.download_asset,
                       mirror.TOKEN, mirror.SOURCE_TOKEN, mirror.DRY_RUN)
        mirror.request = self.fake.request
        mirror.download_asset = self.fake.download_asset
        mirror.TOKEN = "write-token"
        mirror.SOURCE_TOKEN = "source-token"
        mirror.DRY_RUN = False

    def tearDown(self):
        (mirror.request, mirror.download_asset,
         mirror.TOKEN, mirror.SOURCE_TOKEN, mirror.DRY_RUN) = self._saved

    def sync(self, files=None, tag="v1.0.25", body=None):
        files = files if files is not None else {"app.apk": APK, "app.delta": DELTA}
        self.fake.source_bytes.update(files)
        src = source_release(tag, files)
        if body is not None:
            src["body"] = body
        return mirror.sync_release("Ali-awwww", "abu-muadh-releases", APP, src)

    def mutations(self):
        return [(m, u) for m, u, _ in self.fake.calls if m != "GET"]


class TestDraftSafePublish(MirrorTestCase):
    def test_new_release_draft_then_published_after_all_assets(self):
        self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        self.assertFalse(rel["draft"])
        self.assertEqual({a["name"] for a in rel["assets"]},
                         {"app.apk", "app.delta"})
        creates = [c for c in self.fake.calls
                   if c[0] == "POST" and c[1].endswith("/releases")]
        self.assertEqual(len(creates), 1)
        # publish (PATCH draft) is the last mutation
        self.assertEqual(self.mutations()[-1][0], "PATCH")

    def test_create_is_draft_not_published(self):
        seen = {}
        orig = self.fake.request

        def spy(method, url, data=None, **kw):
            if method == "POST" and url.endswith("/releases"):
                seen["draft"] = data.get("draft")
            return orig(method, url, data=data, **kw)

        mirror.request = spy
        self.sync()
        self.assertIs(seen["draft"], True)

    def test_upload_failure_leaves_draft_unpublished(self):
        self.fake.fail_upload_names = {"app.delta.mirror-tmp", "app.delta"}
        with self.assertRaises(Exception):
            self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        self.assertTrue(rel["draft"], "failed upload must not publish")

    def test_corrupt_upload_not_published(self):
        self.fake.corrupt_upload_names = {"app.apk.mirror-tmp", "app.apk"}
        with self.assertRaises(Exception):
            self.sync()
        self.assertTrue(self.fake.release("showcase-v1.0.25")["draft"])

    def test_download_digest_mismatch_makes_no_mutation(self):
        self.fake.source_bytes = {"app.apk": b"tampered", "app.delta": DELTA}
        src = source_release("v1.0.25", {"app.apk": APK, "app.delta": DELTA})
        with self.assertRaises(Exception):
            mirror.sync_release("Ali-awwww", "abu-muadh-releases", APP, src)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.fake.releases, [])

    def test_resume_draft_skips_matching_asset_and_publishes(self):
        self.fake.add_release("showcase-v1.0.25", draft=True,
                              assets={"app.apk": APK})
        self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        self.assertFalse(rel["draft"])
        self.assertEqual({a["name"] for a in rel["assets"]},
                         {"app.apk", "app.delta"})
        self.assertNotIn("app.apk", self.fake.download_calls)

    def test_idempotent_published_no_mutations(self):
        name, body = expected_name_body("v1.0.25")
        self.fake.add_release("showcase-v1.0.25", draft=False, name=name,
                              body=body,
                              assets={"app.apk": APK, "app.delta": DELTA})
        self.sync()
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.fake.download_calls, [])


class TestReplacementSafety(MirrorTestCase):
    def test_old_deleted_only_after_temp_uploaded(self):
        old = b"old-apk-bytes"
        self.fake.add_release("showcase-v1.0.25", draft=False,
                              assets={"app.apk": old, "app.delta": DELTA})
        self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        names = {a["name"]: a for a in rel["assets"]}
        self.assertEqual(names["app.apk"]["digest"], digest_of(APK))
        self.assertNotIn("app.apk.mirror-tmp", names)
        seq = [(m, u) for m, u, _ in self.fake.calls]
        upload_i = next(i for i, (m, u) in enumerate(seq)
                        if m == "POST" and "mirror-tmp" in u)
        delete_i = next(i for i, (m, u) in enumerate(seq) if m == "DELETE")
        rename_i = next(i for i, (m, u) in enumerate(seq)
                        if m == "PATCH" and "/assets/" in u)
        self.assertLess(upload_i, delete_i)
        self.assertLess(delete_i, rename_i)

    def test_replacement_upload_failure_keeps_old_asset(self):
        old = b"old-apk-bytes"
        self.fake.add_release("showcase-v1.0.25", draft=False,
                              assets={"app.apk": old, "app.delta": DELTA})
        self.fake.fail_upload_names = {"app.apk.mirror-tmp"}
        with self.assertRaises(Exception):
            self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        self.assertFalse(rel["draft"])
        names = {a["name"]: a for a in rel["assets"]}
        self.assertEqual(names["app.apk"]["digest"], digest_of(old),
                         "good asset must survive a failed replacement")
        self.assertEqual([m for m, _ in self.mutations() if m == "DELETE"], [])

    def test_staged_temp_recovery_renames_without_download(self):
        # crash after old deleted, before rename: temp staged, final missing
        self.fake.add_release("showcase-v1.0.25", draft=False,
                              assets={"app.apk.mirror-tmp": APK, "app.delta": DELTA})
        self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        self.assertEqual({a["name"] for a in rel["assets"]},
                         {"app.apk", "app.delta"})
        self.assertEqual(self.fake.download_calls, [])


class TestExtraAssetPruning(MirrorTestCase):
    def test_extra_assets_in_published_release_deleted(self):
        # Wanted assets already match (early-ok candidate) but the mirror
        # also holds a withdrawn APK, a stale delta and an orphan temp:
        # they must be pruned, other extensions and wanted assets kept.
        name, body = expected_name_body("v1.0.25")
        self.fake.add_release(
            "showcase-v1.0.25", draft=False, name=name, body=body,
            assets={"app.apk": APK, "app.delta": DELTA,
                    "old-name.apk": b"withdrawn", "stale.delta": b"stale",
                    "gone.apk.mirror-tmp": b"orphan", "notes.txt": b"keep"})
        self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        self.assertFalse(rel["draft"])
        self.assertEqual({a["name"] for a in rel["assets"]},
                         {"app.apk", "app.delta", "notes.txt"})
        self.assertEqual(self.fake.download_calls, [])
        self.assertEqual({m for m, _ in self.mutations()}, {"DELETE"})

    def test_extra_asset_in_draft_deleted_before_publish(self):
        self.fake.add_release(
            "showcase-v1.0.25", draft=True,
            assets={"app.apk": APK, "old-name.apk": b"withdrawn"})
        self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        self.assertFalse(rel["draft"])
        self.assertEqual({a["name"] for a in rel["assets"]},
                         {"app.apk", "app.delta"})
        seq = [(m, u) for m, u, _ in self.fake.calls]
        delete_i = next(i for i, (m, u) in enumerate(seq) if m == "DELETE")
        publish_i = next(i for i, (m, u) in enumerate(seq)
                         if m == "PATCH" and "/assets/" not in u)
        self.assertLess(delete_i, publish_i,
                        "extra must be gone before the draft goes public")

    def test_failed_replacement_prunes_nothing(self):
        # Upload failure: zero deletions — the extra and the old good
        # asset both stay until a later run installs + verifies.
        old = b"old-apk-bytes"
        self.fake.add_release(
            "showcase-v1.0.25", draft=False,
            assets={"app.apk": old, "app.delta": DELTA,
                    "old-name.apk": b"withdrawn"})
        self.fake.fail_upload_names = {"app.apk.mirror-tmp"}
        with self.assertRaises(Exception):
            self.sync()
        rel = self.fake.release("showcase-v1.0.25")
        self.assertEqual({a["name"] for a in rel["assets"]},
                         {"app.apk", "app.delta", "old-name.apk"})
        self.assertEqual([m for m, _ in self.mutations() if m == "DELETE"], [])

    def test_renamed_source_asset_prunes_old_name_after_install(self):
        # Source re-uploaded the APK under a new name: new one installs
        # and verifies first, then the old name is pruned.
        self.fake.add_release(
            "showcase-v1.0.25", draft=False,
            assets={"app.apk": APK, "app.delta": DELTA})
        self.sync(files={"app-v2.apk": APK, "app.delta": DELTA})
        rel = self.fake.release("showcase-v1.0.25")
        self.assertEqual({a["name"] for a in rel["assets"]},
                         {"app-v2.apk", "app.delta"})


class TestSourceToken(MirrorTestCase):
    def test_list_releases_uses_source_token(self):
        mirror.list_releases("Ali-awwww", "apps-showcase", source=True)
        self.assertEqual(self.fake.calls[-1][2], "source-token")

    def test_private_404_without_source_token_clear_error(self):
        mirror.SOURCE_TOKEN = ""
        self.fake.source_list_status = {"write-token": 404}
        with self.assertRaises(RuntimeError) as ctx:
            mirror.list_releases("Ali-awwww", "apps-showcase", source=True)
        self.assertIn("MIRROR_SOURCE_TOKEN", str(ctx.exception))

    def test_private_404_with_source_token_clear_error(self):
        self.fake.source_list_status = {"source-token": 404, "write-token": 404}
        with self.assertRaises(RuntimeError) as ctx:
            mirror.list_releases("Ali-awwww", "apps-showcase", source=True)
        self.assertIn("MIRROR_SOURCE_TOKEN", str(ctx.exception))

    def test_source_token_not_covering_public_falls_back(self):
        # PAT scoped to private repos 404s a public source; the workflow
        # token read must still succeed so public apps keep mirroring.
        self.fake.source_list_status = {"source-token": 404, "write-token": 200}
        self.assertEqual(
            mirror.list_releases("Ali-awwww", "video-hunter", source=True), [])

    def test_download_request_private_uses_api_url_and_token(self):
        asset = source_release("v1", {"app.apk": APK})["assets"][0]
        req = mirror.download_request(asset)
        self.assertEqual(req.full_url, asset["url"])
        self.assertEqual(req.get_header("Authorization"), "Bearer source-token")
        self.assertEqual(req.get_header("Accept"), "application/octet-stream")

    def test_download_request_without_source_token_uses_browser_url(self):
        mirror.SOURCE_TOKEN = ""
        asset = source_release("v1", {"app.apk": APK})["assets"][0]
        req = mirror.download_request(asset)
        self.assertEqual(req.full_url, asset["browser_download_url"])
        self.assertIsNone(req.get_header("Authorization"))

    def test_redirect_strips_authorization_cross_host(self):
        handler = mirror.StripAuthRedirectHandler()
        req = mirror.download_request(
            source_release("v1", {"app.apk": APK})["assets"][0])
        new = handler.redirect_request(
            req, None, 302, "Found", {},
            "https://objects.githubusercontent.com/signed?x=1")
        self.assertIsNone(new.get_header("Authorization"))


class TestSelection(unittest.TestCase):
    def rel(self, tag, pub, assets=("app.apk",)):
        return {"tag_name": tag, "published_at": pub, "draft": False,
                "prerelease": False, "assets": [{"name": a} for a in assets]}

    def test_current_previous(self):
        c, p = mirror.select_current_previous(
            [self.rel("v1.5.23", "2026-11-01"), self.rel("v1.0.12", "2026-12-16"),
             self.rel("v1.0.11", "2026-12-16"), self.rel("v1.0.9", "2026-12-15")])
        self.assertEqual((c["tag_name"], p["tag_name"]), ("v1.0.12", "v1.0.11"))
        c, p = mirror.select_current_previous(
            [self.rel("showcase-v1.0.20", "2026-12-16"),
             self.rel("showcase-v1.0.18", "2026-12-15"),
             self.rel("showcase-v1.0.19", "2026-12-14")])
        self.assertEqual(p["tag_name"], "showcase-v1.0.19")

    def test_tag_and_wanted_assets(self):
        self.assertEqual(mirror.mirror_tag("sadiq", "v1.6.3"), "sadiq-v1.6.3")
        rel = self.rel("v1", "x", ("a.apk", "b.delta", "c.aab", "d.zip"))
        self.assertEqual([a["name"] for a in mirror.wanted_assets(rel)],
                         ["a.apk", "b.delta"])


class TestKonanMirrorDefects(MirrorTestCase):
    def test_previous_failure_does_not_block_current(self):
        prev = source_release("v1.0.24", {"app.apk": APK})
        curr = source_release("v1.0.25", {"app.apk": APK})
        attempted = []
        saved = (mirror.list_releases, mirror.select_current_previous,
                 mirror.sync_release)
        mirror.list_releases = lambda o, r, source=False: [curr, prev]
        mirror.select_current_previous = lambda rels: (curr, prev)

        def flaky(owner, repo, app, source):
            attempted.append(source["tag_name"])
            if source is prev:
                raise RuntimeError("previous boom")
            return "showcase-v1.0.25", "ok"

        mirror.sync_release = flaky
        try:
            failures = mirror.sync_app("Ali-awwww", "abu-muadh-releases", APP)
        finally:
            (mirror.list_releases, mirror.select_current_previous,
             mirror.sync_release) = saved
        self.assertEqual(attempted, ["v1.0.24", "v1.0.25"],
                         "current must be attempted after previous fails")
        self.assertEqual(len(failures), 1)
        self.assertIn("v1.0.24", failures[0])

    def test_expired_source_token_public_source_still_mirrors(self):
        for code in (401, 403):
            with self.subTest(code=code):
                self.fake.calls = []
                self.fake.source_list_status = {"source-token": code,
                                                "write-token": 200}
                self.assertEqual(
                    mirror.list_releases("Ali-awwww", "video-hunter",
                                         source=True), [])

    def test_expired_source_token_private_source_clear_error(self):
        self.fake.source_list_status = {"source-token": 401,
                                        "write-token": 404}
        with self.assertRaises(RuntimeError) as ctx:
            mirror.list_releases("Ali-awwww", "apps-showcase", source=True)
        msg = str(ctx.exception)
        self.assertIn("MIRROR_SOURCE_TOKEN", msg)
        self.assertIn("401", msg)

    def test_rate_limited_source_token_falls_back_public(self):
        # Konan 2026-12-20: 429 / 403-rate-limit is not a dead PAT.
        for code, headers in ((429, {"Retry-After": "60"}),
                              (403, {"X-RateLimit-Remaining": "0"})):
            with self.subTest(code=code):
                self.fake.source_list_status = {"source-token": code,
                                                "write-token": 200}
                self.fake.source_list_headers = {"source-token": headers}
                self.assertEqual(
                    mirror.list_releases("Ali-awwww", "video-hunter",
                                         source=True), [])

    def test_rate_limit_private_source_message_not_renew_pat(self):
        self.fake.source_list_status = {"source-token": 403,
                                        "write-token": 404}
        self.fake.source_list_headers = {
            "source-token": {"X-RateLimit-Remaining": "0"}}
        with self.assertRaises(RuntimeError) as ctx:
            mirror.list_releases("Ali-awwww", "apps-showcase", source=True)
        msg = str(ctx.exception).lower()
        self.assertIn("rate limit", msg)
        self.assertNotIn("renew", msg)

    def test_published_name_body_updated_without_redownload(self):
        name, body = expected_name_body("v1.0.25", notes="old notes")
        self.fake.add_release("showcase-v1.0.25", draft=False,
                              name="stale name", body=body,
                              assets={"app.apk": APK, "app.delta": DELTA})
        self.sync(body="corrected download instructions")
        rel = self.fake.release("showcase-v1.0.25")
        exp_name, exp_body = expected_name_body(
            "v1.0.25", notes="corrected download instructions")
        self.assertEqual(rel["name"], exp_name)
        self.assertEqual(rel["body"], exp_body)
        self.assertEqual(self.fake.download_calls, [])
        self.assertEqual({m for m, _ in self.mutations()}, {"PATCH"})
        # second run: fully idempotent again
        self.fake.calls = []
        self.sync(body="corrected download instructions")
        self.assertEqual(self.mutations(), [])

class TestManifestBuilderApps(unittest.TestCase):
    def test_builder_apps_not_mirrored(self):
        # Builder apps publish straight into abu-muadh-releases; syncing
        # their private sources in the mirror only fails the run when
        # MIRROR_SOURCE_TOKEN cannot read one (phone-agent, Mirror #51).
        import json
        path = os.path.join(os.path.dirname(__file__), "..", "manifest.json")
        with open(path, encoding="utf-8") as f:
            manifest = json.load(f)
        by_id = {a["id"]: a for a in manifest["apps"]}
        for app_id in ("showcase", "vibe", "cloner", "phone-agent",
                       "ai-control"):
            self.assertIs(by_id[app_id].get("mirror"), False, app_id)
        for app_id in ("video-hunter", "sadiq", "scripts-box", "sibaq",
                       "aw"):
            self.assertIsNot(by_id[app_id].get("mirror"), False, app_id)


if __name__ == "__main__":
    unittest.main()
