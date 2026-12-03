"""Model selection uses one official archive and one optional pair of local files."""
from io import BytesIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from hds_model import DEFAULT_MODEL, OFFICIAL_SOURCE, load_active_model


class ModelCacheTest(unittest.TestCase):
    def setUp(self):
        """Use an isolated cache and package the actual bundled pair as an upstream response."""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cache = self.root / "official.zip"
        self.enterContext(patch("hds_model._active", None))
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE=OFFICIAL_SOURCE,
            HDS_SHARED_SHAPES="", HDS_MODEL_FALLBACK=str(DEFAULT_MODEL), SAFELINE_EXTENSION="",
            SAFELINE_DIRECT_MAPPING="", HDS_MODEL_REFRESH_SECONDS="3600", HDS_MODEL_CACHE_DIR=str(self.root)))
        # A GitHub branch ZIP carries its commit ID in the archive comment.
        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            for name in ("hds-cdm.ttl", "hds-cdm-shapes.ttl"):
                archive.write(DEFAULT_MODEL.with_name(name), "HDS-Centralized-Common-Data-Model-main/" + name)
            archive.comment = b"example-revision"
        self.zip = buffer.getvalue()

    def test_memory_disk_expiry_failed_update_and_manual_recovery(self):
        """Check candidate order, reuse within a process and validation before cache replacement."""
        with patch("hds_model.urlopen", return_value=BytesIO(self.zip)) as fetch:
            first = load_active_model()
            self.assertEqual(first.revision, "example-revision")
            self.assertIs(load_active_model(), first)
            with patch("hds_model._active", None):  # Simulate closing and reopening the app.
                self.assertEqual(load_active_model().source, "Disk cache")
            fetch.assert_called_once()
        os.utime(self.cache, (1, 1))
        with patch("hds_model._active", None), patch("hds_model.urlopen", return_value=BytesIO(b"bad ZIP")) as fetch:
            stale = load_active_model()
            self.assertEqual(stale.source, "Disk cache")
            self.assertTrue(stale.refresh_failed)
            self.assertIs(load_active_model(), stale)
            self.assertEqual(self.cache.read_bytes(), self.zip)
            fetch.assert_called_once()
            fetch.return_value = BytesIO(self.zip)
            self.assertFalse(load_active_model(force=True).refresh_failed)
            self.assertEqual(fetch.call_count, 2)

    def test_removed_approved_property_keeps_the_last_valid_archive(self):
        """Reject an upstream revision that still parses as Turtle but loses an approved property."""
        with patch("hds_model.urlopen", return_value=BytesIO(self.zip)):
            load_active_model()
        broken = BytesIO()
        with ZipFile(BytesIO(self.zip)) as original, ZipFile(broken, "w") as archive:
            for name in original.namelist():
                content = original.read(name)
                if name.endswith("/hds-cdm.ttl"):
                    content = content.replace(b"hds:victimCount", b"hds:otherCount")
                archive.writestr(name, content)
        broken.seek(0)
        with patch("hds_model.urlopen", return_value=broken):
            chosen = load_active_model(force=True)
        self.assertTrue(chosen.refresh_failed)
        self.assertEqual(chosen.revision, "example-revision")
        self.assertEqual(self.cache.read_bytes(), self.zip)

    def test_offline_fallback_and_restart(self):
        """A missing or corrupt cache falls back locally. A restart can immediately retry."""
        with patch("hds_model.urlopen", side_effect=TimeoutError) as fetch:
            fallback = load_active_model()
            self.assertTrue(fallback.source.startswith("Local fallback"))
            self.assertIs(load_active_model(), fallback)
            self.assertFalse(self.cache.exists())  # No retry record was written.
            self.cache.write_bytes(b"damaged")
            with patch("hds_model._active", None):
                self.assertTrue(load_active_model().refresh_failed)
            self.assertEqual(fetch.call_count, 2)

    def test_local_pair_is_reused_and_never_accesses_github(self):
        """Keep using the parsed local graph until refresh, even if a local file disappears."""
        local = self.root / DEFAULT_MODEL.name
        local.write_bytes(DEFAULT_MODEL.read_bytes())
        shared = self.root / "hds-cdm-shapes.ttl"
        shared.write_bytes(DEFAULT_MODEL.with_name(shared.name).read_bytes())
        os.environ["HDS_MODEL_SOURCE"] = str(local)
        with patch("hds_model.urlopen") as fetch:
            original = load_active_model()
            shared.unlink()
            self.assertIs(load_active_model(), original)
            with self.assertRaises(FileNotFoundError):
                load_active_model(force=True)
            fetch.assert_not_called()
