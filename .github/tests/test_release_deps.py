import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def _load(name):
    script = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release_deps = _load("release_deps")
cache_save = _load("prepare_cache_save")


class ReleaseDepsTests(unittest.TestCase):
    def test_split_and_reassemble_roundtrip(self):
        payload = b"AstraGram-deps-chunk-test-" * 500
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "deps.tar.zst"
            archive.write_bytes(payload)
            staging = root / "staging"
            manifest = release_deps.split_archive(archive, staging, chunk_bytes=4096)
            self.assertEqual(manifest["total_bytes"], len(payload))
            self.assertGreater(len(manifest["chunks"]), 2)
            (staging / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            out = io.BytesIO()
            total = release_deps.reassemble_stream(staging, out)
            self.assertEqual(total, len(payload))
            self.assertEqual(out.getvalue(), payload)

    def test_probe_release_matches_complete_release_newest_first(self):
        releases = [
            {
                "tag_name": "deps-macos-universal-v6-oldxcode-bf756767985fbee0",
                "created_at": "2026-12-09T00:00:00Z",
                "assets": [{"name": "manifest.json"}],
            },
            {
                "tag_name": "deps-macos-universal-v6-newxcode-bf756767985fbee0",
                "created_at": "2026-12-11T00:00:00Z",
                "assets": [{"name": "manifest.json"}],
            },
            {
                "tag_name": "deps-macos-universal-v6-incomplete-bf756767985fbee0",
                "created_at": "2026-12-12T00:00:00Z",
                "assets": [{"name": "bundle.part-000"}],
            },
            {
                "tag_name": "deps-macos-arm64-v5-18730ed2ae28-bf756767985fbee0",
                "created_at": "2026-12-12T00:00:00Z",
                "assets": [{"name": "manifest.json"}],
            },
        ]
        with patch.object(release_deps, "_list_releases", return_value=releases):
            matched = release_deps.probe_release(
                "Kindness-Net/Test",
                "deps-macos-universal-v6-",
                "-bf756767985fbee0",
            )
            missing = release_deps.probe_release(
                "Kindness-Net/Test",
                "deps-macos-universal-v6-",
                "-0000000000000000",
            )
        self.assertEqual(matched, "deps-macos-universal-v6-newxcode-bf756767985fbee0")
        self.assertIsNone(missing)

    def test_workflow_preserves_universal_libraries_for_incremental_rebuilds(self):
        workflow = (
            Path(__file__).resolve().parents[1] / "workflows" / "build.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("DEPS_RELEASE_PREFIX: deps-macos-universal-v6-", workflow)
        self.assertNotIn("trim_macos_libraries.sh Libraries \"", workflow)
        self.assertIn("trim_macos_libraries.sh Libraries\n", workflow)

    def test_quota_eviction_retires_legacy_and_protects_hot_prefixes(self):
        caches = [
            {"id": 1, "key": "win-libs-x64-old", "ref": "refs/heads/main", "created_at": "2026-12-01T00:00:00Z", "last_accessed_at": "2026-12-01T00:00:00Z", "size_in_bytes": 5_000_000_000},
            {"id": 2, "key": "win-submodules-x64-v1-a", "ref": "refs/heads/main", "created_at": "2026-12-02T00:00:00Z", "last_accessed_at": "2026-12-02T00:00:00Z", "size_in_bytes": 600_000_000},
            {"id": 3, "key": "win-old-misc-1", "ref": "refs/heads/main", "created_at": "2026-12-03T00:00:00Z", "last_accessed_at": "2026-12-03T00:00:00Z", "size_in_bytes": 3_000_000_000},
            {"id": 4, "key": "win-ccache-x64-v2-old", "ref": "refs/heads/main", "created_at": "2026-12-04T00:00:00Z", "last_accessed_at": "2026-12-04T00:00:00Z", "size_in_bytes": 3_500_000_000},
        ]
        evicted = cache_save.select_evictions(
            caches,
            deleted_ids={4},
            retire_prefixes=("win-libs-x64-",),
            protected_prefixes=("win-submodules-x64-", "win-ccache-x64-v2-"),
            max_repo_bytes=9_000_000_000,
            incoming_bytes=6_000_000_000,
            ref="refs/heads/main",
        )
        # Retires win-libs-x64- (id 1) and evicts unprotected win-old-misc-1 (id 3), preserving protected submodules (id 2).
        self.assertEqual(evicted, [1, 3])

    def test_retire_prefixes_only_deletes_matching_ref_only(self):
        deleted = []

        def fake_api(endpoint, *, paginate=False, method="GET"):
            if method == "GET":
                return [
                    {
                        "actions_caches": [
                            {"id": 10, "key": "win-libs-x64-1", "ref": "refs/heads/main"},
                            {"id": 11, "key": "win-libs-x64-2", "ref": "refs/heads/other"},
                            {"id": 12, "key": "win-ccache-x64-v2-1", "ref": "refs/heads/main"},
                        ]
                    }
                ]
            deleted.append(endpoint)
            return None

        removed = cache_save.retire_prefixes_only(
            repository="Kindness-Net/Test",
            ref="refs/heads/main",
            retire_prefixes=("win-libs-x64-",),
            api=fake_api,
        )
        self.assertEqual(removed, [10])
        self.assertEqual(deleted, ["repos/Kindness-Net/Test/actions/caches/10"])


if __name__ == "__main__":
    unittest.main()
