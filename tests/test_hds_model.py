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

    def test_missing_local_model_raises(self):
        with TemporaryDirectory() as directory:
            with self.assertRaises(FileNotFoundError):
                load_hds_model(Path(directory) / "missing.ttl")

    def test_remote_failure_is_visible(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", HDS_MODEL_CACHE_DIR=directory), \
             patch("hds_model.urlopen", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                load_hds_model("https://example.org/model.ttl")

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
                with self.assertRaises(TimeoutError):
                    validated_graph(csv_file, url + "?other")
