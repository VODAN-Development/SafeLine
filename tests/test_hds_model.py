"""Check the model sources and the release graph using the bundled shared-CDM proposal."""
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from rdflib import Graph, SH
from rdflib.compare import isomorphic

from csv_reports_to_rdf import validated_graph
from hds_mapping import HDS, ROOT, load_profile
from hds_model import DEFAULT_MODEL, OFFICIAL_SOURCE, ModelError, load_active_model

FIXTURES = ROOT / "tests/fixtures"
RELEASE_CSV = (FIXTURES / "direct-release.csv").read_text(encoding="utf-8")
# Fixed test key: expected-release.ttl contains the pseudonym it produces for incident TEST.
DEID_KEY = "test-deidentification-key-0123456789abcdef"


def github_archive(vocabulary):
    """Put the supplied Turtle text and paired shared shapes in a GitHub-style response."""
    folder = "HDS-Centralized-Common-Data-Model-main/"
    response = BytesIO()
    with ZipFile(response, "w") as archive:
        archive.writestr(folder + "hds-cdm.ttl", vocabulary)
        archive.write(DEFAULT_MODEL.with_name("hds-cdm-shapes.ttl"), folder + "hds-cdm-shapes.ttl")
        archive.comment = b"test-revision"
    # Start reading at the first byte, as with a newly opened HTTP response.
    response.seek(0)
    return response


class ModelAndReleaseTest(unittest.TestCase):
    def setUp(self):
        """Keep cache writes private and check the model source on each load."""
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE=OFFICIAL_SOURCE,
            HDS_MODEL_CACHE_DIR=str(self.folder), HDS_MODEL_FALLBACK=str(DEFAULT_MODEL),
            HDS_MODEL_REFRESH_SECONDS="0", HDS_SHARED_SHAPES="", SAFELINE_DIRECT_MAPPING="",
            DEID_KEY=DEID_KEY, SECRET_KEY="test-session-key"))
        self.profile = load_profile()

    def test_downloaded_model_and_shapes_remain_available_from_cache(self):
        """Load the official pair once and recover the same revision from disk during an outage."""
        vocabulary = DEFAULT_MODEL.read_text(encoding="utf-8")
        with patch("hds_model.urlopen", return_value=github_archive(vocabulary)):
            online = load_active_model(self.profile)
        self.assertEqual(online.revision, "test-revision")
        with patch("hds_model.urlopen", side_effect=TimeoutError):
            cached = load_active_model(self.profile)
        self.assertIn("Disk cache", cached.source)
        self.assertEqual(cached.revision, online.revision)
        # The shared shapes define rules for an HDS Report; the SafeLine shapes alone do not.
        self.assertIn((None, SH.targetClass, HDS.Report), cached.shapes)

    def test_first_offline_run_uses_the_bundled_fallback(self):
        """Without a download or previous cache, the bundled CDM can still validate a release."""
        with patch("hds_model.urlopen", side_effect=TimeoutError):
            model = load_active_model(self.profile)
            graph = validated_graph(RELEASE_CSV)
        self.assertIn("Local fallback", model.source)
        self.assertIn((None, HDS.victimCount, None), graph)

    def test_downloaded_model_missing_a_used_property_blocks_release(self):
        """A downloaded incompatible revision must fail even when a compatible cache and fallback exist."""
        vocabulary = DEFAULT_MODEL.read_text(encoding="utf-8")
        with patch("hds_model.urlopen", return_value=github_archive(vocabulary)):
            load_active_model(self.profile)
        # Simulate the upstream removal of the proposed property used by the de-identified victim age column.
        changed = vocabulary.replace("hds:reportedAgeGroup", "hds:otherAgeGroup")
        with patch("hds_model.urlopen", return_value=github_archive(changed)):
            with self.assertRaisesRegex(ModelError, "Missing RDF property.*reportedAgeGroup"):
                validated_graph(RELEASE_CSV)

    def test_csv_converts_to_the_expected_release_graph(self):
        """Compare every published field of one synthetic report with its de-identified reference RDF."""
        os.environ["HDS_MODEL_SOURCE"] = str(DEFAULT_MODEL)
        release = validated_graph(RELEASE_CSV)
        expected = Graph().parse(FIXTURES / "expected-release.ttl")
        # Equivalent Turtle files can list statements in different orders.
        self.assertTrue(isomorphic(release, expected))

    def test_unknown_csv_column_blocks_release(self):
        """Reject a column that would otherwise be silently dropped during conversion."""
        os.environ["HDS_MODEL_SOURCE"] = str(DEFAULT_MODEL)
        with self.assertRaisesRegex(ValueError, "unapproved CSV column"):
            validated_graph("incident_id,unapproved_note\nONE,example\n")
