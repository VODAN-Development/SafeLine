import os
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rdflib import Namespace, RDF, OWL, SKOS
from rdflib.compare import isomorphic

from hds_model import DEFAULT_MODEL, load_hds_model

HDS = Namespace("urn:safeline:provisional:hds:")


class ModelTest(unittest.TestCase):
    def setUp(self):
        config = patch.dict("os.environ", HDS_MODEL_SOURCE="", HDS_MODEL_FALLBACK="", HDS_TERM_MAPPING="", SAFELINE_RELEASE_MODE="sord-cdm", HDS_SHARED_SHAPES="")
        config.start()
        self.addCleanup(config.stop)

    def test_provisional_terms(self):
        graph = load_hds_model()
        self.assertIn((HDS.Incident, RDF.type, OWL.Class), graph)
        self.assertIn((HDS.sexualViolence, RDF.type, SKOS.Concept), graph)

    def test_raw_git_response_matches_local_model(self):
        url = "https://example.org/repo/revision/model.ttl"
        response = BytesIO(DEFAULT_MODEL.read_bytes())
        response.geturl = lambda: url
        with TemporaryDirectory() as directory, patch.dict("os.environ", HDS_MODEL_CACHE_DIR=directory), \
             patch("hds_model.urlopen", return_value=response) as fetch:
            self.assertTrue(isomorphic(load_hds_model(url), load_hds_model()))
        fetch.assert_called_once_with(url, timeout=10)

    def test_remote_cache_reads_project_env_and_process_override(self):
        url = "https://example.org/model.ttl"
        with TemporaryDirectory() as directory, patch("hds_mapping.ROOT", Path(directory)):
            root = Path(directory)
            (root / ".env").write_text("HDS_MODEL_CACHE_DIR=cache-from-file\n")
            with patch.dict(os.environ, HDS_TERM_MAPPING=str(DEFAULT_MODEL.parent.parent / "config/hds-terms.json")):
                os.environ.pop("HDS_MODEL_CACHE_DIR", None)
                for cache in ("cache-from-file", "cache-from-process"):
                    if cache == "cache-from-process":
                        os.environ["HDS_MODEL_CACHE_DIR"] = cache
                    response = BytesIO(DEFAULT_MODEL.read_bytes())
                    response.geturl = lambda: url
                    with patch("hds_model.urlopen", return_value=response):
                        load_hds_model(url)
                    self.assertEqual(len(list((root / cache).glob("*.nt"))), 1)

    def test_missing_local_model_raises(self):
        with TemporaryDirectory() as directory:
            with self.assertRaises(FileNotFoundError):
                load_hds_model(Path(directory) / "missing.ttl")

    def test_offline_cold_start_uses_default_fallback(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", HDS_MODEL_CACHE_DIR=directory), \
             patch("hds_model.urlopen", side_effect=TimeoutError):
            self.assertTrue(isomorphic(load_hds_model("https://example.org/model.ttl"), load_hds_model()))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_update_sequence_survives_incompatible_and_unavailable_git(self):
        url = "https://example.org/repo/main/model.ttl"
        original = DEFAULT_MODEL.read_bytes()
        updated = original + b"\nhds:Extra a owl:Class ."
        candidates = [original, updated, updated.replace(b"hds:victimCount", b"hds:count"),
                      updated.replace(b"xsd:integer", b"xsd:string"), b"not turtle!", TimeoutError()]

        def fetch(location, timeout):
            value = candidates.pop(0)
            if isinstance(value, Exception):
                raise value
            response = BytesIO(value)
            response.geturl = lambda: location
            return response

        with TemporaryDirectory() as directory, patch.dict("os.environ", HDS_MODEL_CACHE_DIR=directory), \
             patch("hds_model.urlopen", side_effect=fetch):
            self.assertNotIn((HDS.Extra, RDF.type, OWL.Class), load_hds_model(url))
            accepted = load_hds_model(url)
            self.assertIn((HDS.Extra, RDF.type, OWL.Class), accepted)
            for _ in range(4):
                self.assertTrue(isomorphic(accepted, load_hds_model(url)))
            self.assertEqual(len(list(Path(directory).glob("*.nt"))), 1)

    def test_normal_conversion_uses_only_its_own_accepted_source(self):
        from csv_reports_to_rdf import HDS, validated_graph

        url = "https://example.org/a/model.ttl"
        response = BytesIO(DEFAULT_MODEL.read_bytes())
        response.geturl = lambda: url
        with TemporaryDirectory() as directory, patch.dict("os.environ", HDS_MODEL_CACHE_DIR=directory):
            csv_file = Path(directory) / "synthetic.csv"
            csv_file.write_text("incident_id,num_victims\nTEST,2\n")
            with patch("hds_model.urlopen", return_value=response):
                initial = validated_graph(csv_file, url)
            with patch("hds_model.urlopen", side_effect=TimeoutError):
                self.assertTrue(isomorphic(initial, validated_graph(csv_file, url)))
                self.assertIn((None, HDS.victimCount, None), initial)
                with patch.dict("os.environ", HDS_MODEL_FALLBACK=str(Path(directory) / "missing.ttl")):
                    with self.assertRaises(FileNotFoundError):
                        validated_graph(csv_file, url + "?other")

    def test_configured_fallback_and_recovery(self):
        url = "https://example.org/branch/model.ttl"
        with TemporaryDirectory() as directory:
            fallback = Path(directory) / "fallback.ttl"
            fallback.write_bytes(DEFAULT_MODEL.read_bytes() + b"\nhds:Local a owl:Class .")
            with patch.dict("os.environ", HDS_MODEL_SOURCE=url, HDS_MODEL_FALLBACK=str(fallback),
                            HDS_MODEL_CACHE_DIR=directory):
                with patch("hds_model.urlopen", side_effect=TimeoutError):
                    self.assertIn((HDS.Local, RDF.type, OWL.Class), load_hds_model())
                    fallback.write_text("<urn:x> a <urn:y> .")
                    with self.assertRaisesRegex(ValueError, "required declaration"):
                        load_hds_model()
                response = BytesIO(DEFAULT_MODEL.read_bytes())
                response.geturl = lambda: url
                with patch("hds_model.urlopen", return_value=response):
                    recovered = load_hds_model()
                self.assertNotIn((HDS.Local, RDF.type, OWL.Class), recovered)
                with patch("hds_model.urlopen", side_effect=TimeoutError):
                    self.assertTrue(isomorphic(load_hds_model(), recovered))

    def test_incompatible_remote_without_cache_fails_closed(self):
        url = "https://example.org/model.ttl"
        with TemporaryDirectory() as directory, patch.dict("os.environ", HDS_MODEL_CACHE_DIR=directory):
            for payload in (b"not turtle!", b"<urn:x> a <urn:y> ."):
                response = BytesIO(payload)
                response.geturl = lambda: url
                with patch("hds_model.urlopen", return_value=response), self.assertRaises(ValueError):
                    load_hds_model(url)

    def test_release_reads_project_env_and_relative_fallback(self):
        from csv_reports_to_rdf import validated_graph

        with TemporaryDirectory() as directory, patch("hds_model.PROJECT_ROOT", Path(directory)):
            root = Path(directory)
            (root / ".env").write_text("HDS_MODEL_SOURCE=https://example.org/model.ttl\n"
                                       "HDS_MODEL_FALLBACK=approved.ttl\n")
            (root / "approved.ttl").write_bytes(DEFAULT_MODEL.read_bytes())
            csv_file = root / "release.csv"
            csv_file.write_text("incident_id,num_victims\nTEST,2\n")
            with patch.dict(os.environ, HDS_MODEL_CACHE_DIR=directory):
                del os.environ["HDS_MODEL_SOURCE"], os.environ["HDS_MODEL_FALLBACK"]
                with patch("hds_model.urlopen", side_effect=TimeoutError) as fetch:
                    graph = validated_graph(csv_file)
                fetch.assert_called_once_with("https://example.org/model.ttl", timeout=10)
                self.assertIn((None, HDS.victimCount, None), graph)
