from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from rdflib import Dataset, Graph, Literal, OWL, RDF, URIRef

import app as web
from csv_reports_to_rdf import validated_graph
from hds_model import load_hds_model
from hds_mapping import HDS, ROOT, incident_counts_query, load_profile


class MappingTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.model = root / "model.ttl"
        self.mapping = root / "mapping.json"
        self.shared = root / "shared.ttl"
        self.csv = root / "release.csv"
        self.csv.write_text("incident_id,num_victims,violence_type\nTEST,3,Sexual Assault\n")
        self.values = {"Incident": "urn:example:events:Report", "victimCount": "urn:metrics:people",
                       "incidentDomain": "urn:example:category", "sexualViolence": "urn:codes:SV"}
        self.profile = json.loads((ROOT / "config/direct-hds.json").read_text())
        self.profile["termOverrides"].update(self.values)
        self.mapping.write_text(json.dumps(self.profile))
        # Rename the four core terms in a complete model, including property domains.
        original = Graph().parse(ROOT / "ontology/hds-provisional.ttl")
        replacements = {HDS[role]: URIRef(iri) for role, iri in self.values.items()}
        renamed = Graph()
        for statement in original:
            renamed.add(tuple(replacements.get(term, term) for term in statement))
        renamed.serialize(self.model, format="turtle")
        settings = patch.dict(os.environ, HDS_MODEL_SOURCE=str(self.model),
                              SAFELINE_DIRECT_MAPPING=str(self.mapping), HDS_SHARED_SHAPES="",
                              SAFELINE_RELEASE_CSV=str(self.csv), AG_RELEASE_GRAPH="urn:test:release")
        settings.start()
        self.addCleanup(settings.stop)

    def test_mapped_release_and_shared_shapes(self):
        store = Dataset()
        target = URIRef("urn:test:release")

        def upload(url, data, **kwargs):
            self.assertEqual(data["infer"], "false")
            store.update(data["query"])
            return Mock()

        with patch.multiple(web, AG_BASE_URL="https://example.invalid", AG_REPO="test",
                            AG_USER="test", AG_PASSWORD="test"), patch.dict(web.app.config, SECRET_KEY="test"), \
             patch.object(web.requests, "post", side_effect=upload) as post:
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reviewer"
            route = "/convert_and_upload_allegrograph"
            self.assertEqual(client.post(route).status_code, 200)
            self.assertEqual(list(store.query(incident_counts_query())), [(target, Literal(1), Literal(3))])
            release = store.graph(target)
            terms = load_profile().terms
            incident, = release.subjects(RDF.type, terms["Incident"])
            self.assertIn((incident, terms["incidentDomain"], terms["sexualViolence"]), release)
            self.assertNotIn((incident, RDF.type, HDS.Incident), release)
            previous = set(release)
            # A separate application's shared rule uses only the external model's IRIs.
            self.shared.write_text("""
                @prefix sh: <http://www.w3.org/ns/shacl#> .
                <urn:test:shape> a sh:PropertyShape ; sh:targetClass <urn:example:events:Report> ;
                    sh:path <urn:metrics:people> ; sh:maxInclusive 2 .
            """)
            with patch.dict(os.environ, HDS_SHARED_SHAPES=str(self.shared)):
                response = client.post(route)
                self.assertEqual(response.status_code, 422)
                self.assertIn("shared HDS", response.json["message"])
            self.assertEqual(set(release), previous)
            self.assertEqual(post.call_count, 1)

    def test_bad_mappings_fail_before_release(self):
        for changes in ({"victimCount": "relative"}, {"victimCount": "urn:metrics:missing"},
                        {"victimCount": self.values["Incident"]}, {"extra": "urn:unused"}):
            with self.subTest(changes=changes):
                profile = self.profile.copy()
                profile["termOverrides"] = self.profile["termOverrides"] | changes
                self.mapping.write_text(json.dumps(profile))
                with self.assertRaises(ValueError):
                    validated_graph(self.csv)

    def test_missing_role_and_deprecated_term_block_release(self):
        model = Graph().parse(self.model)
        model.add((HDS.age, OWL.deprecated, Literal(True)))
        model.serialize(self.model, format="turtle")
        with self.assertRaisesRegex(ValueError, "Deprecated HDS term for age"):
            validated_graph(self.csv)

        self.profile["termOverrides"]["age"] = "urn:undeclared:age"
        self.mapping.write_text(json.dumps(self.profile))
        with self.assertRaisesRegex(ValueError, "required declaration for age"):
            validated_graph(self.csv)

    def test_cached_model_must_match_current_mapping(self):
        url = "https://example.invalid/hds.ttl"
        payload = BytesIO(self.model.read_bytes())
        payload.geturl = lambda: url
        with patch.dict(os.environ, HDS_MODEL_CACHE_DIR=str(self.model.parent)):
            with patch("hds_model.urlopen", return_value=payload):
                load_hds_model(url)
            self.profile["termOverrides"]["victimCount"] = "urn:metrics:updated"
            self.mapping.write_text(json.dumps(self.profile))
            with patch("hds_model.urlopen", side_effect=TimeoutError):
                with self.assertRaisesRegex(ValueError, "required declaration"):
                    load_hds_model(url)
