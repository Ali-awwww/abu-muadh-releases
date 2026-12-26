#!/usr/bin/env python3
"""Unit tests for scripts/delta_backfill.py + central-delta prune guard."""
import importlib.util
import os
import unittest

HERE = os.path.dirname(__file__)


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(HERE, "..", "scripts", name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


backfill = load("delta_backfill")
mirror = load("mirror")


def rel(tag, assets, draft=False, prerelease=False):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease,
            "assets": [{"name": n, "size": s} for n, s in assets]}


def app_releases(app, versions, deltas_on_latest=()):
    out = []
    for i, v in enumerate(versions):
        assets = [("app.apk", 1000)]
        if i == len(versions) - 1:
            assets += [(d, 10) for d in deltas_on_latest]
        out.append(rel(f"{app}-v{v}", assets))
    return out


class TestSelectTargets(unittest.TestCase):
    def test_last_ten_previous_only(self):
        versions = [f"1.0.{i}" for i in range(15)]
        latest, targets = backfill.select_targets(
            app_releases("x", versions), {"id": "x"}, count=10)
        self.assertEqual(latest["tag_name"], "x-v1.0.14")
        self.assertEqual([t[0] for t in targets],
                         [f"1.0.{i}" for i in range(13, 3, -1)])

    def test_floor_blocks_across_rotation(self):
        versions = ["1.4.36", "1.4.38", "1.4.39", "1.4.40", "1.4.51"]
        _, targets = backfill.select_targets(
            app_releases("phone-agent", versions),
            {"id": "phone-agent", "deltaFloor": "1.4.39"}, count=10)
        self.assertEqual([t[0] for t in targets], ["1.4.40", "1.4.39"])

    def test_latest_at_floor_no_targets(self):
        versions = ["1.2.7", "1.2.8", "1.2.10"]
        _, targets = backfill.select_targets(
            app_releases("cloner", versions),
            {"id": "cloner", "deltaFloor": "1.2.10"}, count=10)
        self.assertEqual(targets, [])

    def test_existing_delta_inspected_missing_kept(self):
        # Existing deltas are targets for inspection (broken-format
        # ones get replaced), never blindly skipped.
        versions = ["0.3.73", "0.3.78", "0.3.79"]
        _, targets = backfill.select_targets(
            app_releases("video-hunter", versions,
                         deltas_on_latest=["update-from-0.3.78.delta"]),
            {"id": "video-hunter"}, count=10)
        self.assertEqual([t[0] for t in targets], ["0.3.78", "0.3.73"])
        self.assertIsNotNone(targets[0][2])
        self.assertIsNone(targets[1][2])

    def test_draft_prerelease_and_apkless_ignored(self):
        rels = app_releases("x", ["1.0.1", "1.0.2"])
        rels.append(rel("x-v1.0.3", [("app.apk", 1)], draft=True))
        rels.append(rel("x-v1.0.4", [("app.apk", 1)], prerelease=True))
        rels.append(rel("x-v1.0.5", [("notes.txt", 1)]))
        rels.append(rel("other-v9.9.9", [("app.apk", 1)]))
        latest, targets = backfill.select_targets(rels, {"id": "x"}, count=10)
        self.assertEqual(latest["tag_name"], "x-v1.0.2")
        self.assertEqual([t[0] for t in targets], ["1.0.1"])

    def test_existing_builder_deltas_count_inside_window(self):
        # Builder already uploaded newest 3; center inspects those 3
        # and completes the SAME last-10 window (7 more missing),
        # never 10 more beyond it (13 total).
        versions = [f"1.0.{i}" for i in range(15)]
        _, targets = backfill.select_targets(
            app_releases("x", versions, deltas_on_latest=[
                "update-from-1.0.13.delta", "update-from-1.0.12.delta",
                "update-from-1.0.11.delta"]),
            {"id": "x"}, count=10)
        self.assertEqual([t[0] for t in targets],
                         [f"1.0.{i}" for i in range(13, 3, -1)])
        self.assertEqual([t[2] is not None for t in targets],
                         [True, True, True] + [False] * 7)

    def test_no_releases(self):
        latest, targets = backfill.select_targets([], {"id": "x"}, count=10)
        self.assertIsNone(latest)
        self.assertEqual(targets, [])


def make_delta_bytes(block_magic):
    import hashlib
    import json as _json

    def enc(x):
        return x.to_bytes(8, "little")

    blocks = [block_magic + b"ctrl", block_magic + b"diff",
              block_magic + b"extra"]
    patch = (b"BSDIFF40" + enc(len(blocks[0])) + enc(len(blocks[1]))
             + enc(123) + b"".join(blocks))
    header = {"package": "x", "fromVersion": "1.0.0",
              "toVersion": "1.0.1", "oldSha256": "0" * 64,
              "patchSha256": hashlib.sha256(patch).hexdigest(),
              "newSha256": "1" * 64}
    return b"ABMDELTA1 " + _json.dumps(header).encode() + b"\n" + patch


class TestAppOrder(unittest.TestCase):
    def test_missing_first_newest_first(self):
        rels = []
        for app, published, deltas in [
                ("old-complete", "2026-12-20T00:00:00Z",
                 ["update-from-1.0.0.delta"]),
                ("new-missing", "2026-12-26T20:00:00Z", []),
                ("older-missing", "2026-12-25T00:00:00Z", [])]:
            versions = ["1.0.0", "1.0.1"]
            rs = app_releases(app, versions, deltas_on_latest=deltas)
            rs[-1]["published_at"] = published
            rels += rs
        apps = [{"id": "old-complete"}, {"id": "older-missing"},
                {"id": "new-missing"}]
        self.assertEqual([a["id"] for a in backfill.app_order(apps, rels)],
                         ["new-missing", "older-missing", "old-complete"])


class TestDeltaNeedsRepair(unittest.TestCase):
    def test_raw_bzip2_blocks_need_repair(self):
        self.assertTrue(backfill.delta_needs_repair(
            make_delta_bytes(b"BZh9")))

    def test_gzip_blocks_are_sound(self):
        self.assertFalse(backfill.delta_needs_repair(
            make_delta_bytes(b"\x1f\x8b\x08\x00")))

    def test_garbage_needs_repair(self):
        self.assertTrue(backfill.delta_needs_repair(b"not a delta"))
        self.assertTrue(backfill.delta_needs_repair(b""))


class TestUploadCap(unittest.TestCase):
    def test_eighty_percent_cap(self):
        self.assertTrue(backfill.should_upload(800, 1000))
        self.assertFalse(backfill.should_upload(801, 1000))
        self.assertFalse(backfill.should_upload(1000, 1000))
        self.assertFalse(backfill.should_upload(0, 1000))


class TestCentralDeltaPruneGuard(unittest.TestCase):
    def test_mirror_never_prunes_central_delta(self):
        assets = [{"name": "update-from-0.3.73.delta"},
                  {"name": "stale.delta"},
                  {"name": "old.apk"},
                  {"name": "gone.apk.mirror-tmp"}]
        pruned = {a["name"] for a in mirror.extra_assets(assets, [])}
        self.assertEqual(pruned, {"stale.delta", "old.apk",
                                  "gone.apk.mirror-tmp"})


if __name__ == "__main__":
    unittest.main()
