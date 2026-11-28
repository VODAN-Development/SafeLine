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
        with patch("hds_model.urlopen", return_value=response) as fetch:
            self.assertTrue(isomorphic(load_hds_model(url), load_hds_model()))
        fetch.assert_called_once_with(url, timeout=10)

    def test_missing_local_model_raises(self):
        with TemporaryDirectory() as directory:
            with self.assertRaises(FileNotFoundError):
                load_hds_model(Path(directory) / "missing.ttl")

    def test_remote_failure_is_visible(self):
        with patch("hds_model.urlopen", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                load_hds_model("https://example.org/model.ttl")
