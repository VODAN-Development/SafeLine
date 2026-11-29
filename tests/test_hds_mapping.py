from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pyshacl import validate
from rdflib import Dataset, Graph, Literal, RDF, RDFS, URIRef

import app as web
from csv_reports_to_rdf import ReleaseValidationError, SORD, convert, build_source_graph, materialize_cdm, validated_graph
from hds_model import load_hds_model
from hds_mapping import HDS, ROOT, incident_counts_query, load_terms, mapped_graph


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
        self.mapping.write_text(json.dumps(self.values))
        # Independent vocabulary fixture with renamed terms in different namespaces.
        self.model.write_text("""
            @prefix owl: <http://www.w3.org/2002/07/owl#> .
            @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
            @prefix skos: <http://www.w3.org/2004/02/skos/core#> .
            @prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
            <urn:example:events:Report> a owl:Class .
            <urn:codes:SV> a skos:Concept .
            <urn:metrics:people> a owl:DatatypeProperty ;
                rdfs:domain <urn:example:events:Report> ; rdfs:range xsd:integer .
            <urn:example:category> a owl:ObjectProperty ;
                rdfs:domain <urn:example:events:Report> ; rdfs:range skos:Concept .
        """)
        settings = patch.dict(os.environ, HDS_MODEL_SOURCE=str(self.model),
                              HDS_TERM_MAPPING=str(self.mapping), SAFELINE_RELEASE_MODE="sord-cdm", HDS_SHARED_SHAPES="",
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
            terms = load_terms()
            incident, = release.subjects(RDF.type, terms["Incident"])
            self.assertIn((incident, terms["incidentDomain"], terms["sexualViolence"]), release)
            self.assertFalse(any(str(term).startswith(str(HDS)) for triple in release for term in triple))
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
            broken = self.model.parent / "broken-alignment.ttl"
            broken.write_text("<urn:wrong> <urn:wrong> <urn:wrong> .")
            previous = set(release)
            with patch("csv_reports_to_rdf.ALIGNMENT_FILE", broken):
                response = client.post(route)
                self.assertEqual(response.status_code, 422)
                self.assertIn("alignment", response.json["message"])
            self.assertEqual(set(release), previous)
            self.assertEqual(post.call_count, 1)

        local = mapped_graph(ROOT / "ontology/safeline-shapes-v1.ttl", terms)
        release.set((incident, terms["victimCount"], Literal("invalid")))
        self.assertFalse(validate(release, shacl_graph=local)[0])
        alignment = mapped_graph(ROOT / "sord_to_cdm_mapper.ttl", terms)
        self.assertIn((SORD.numberOfVictims, RDFS.subPropertyOf, terms["victimCount"]), alignment)

    def test_inconsistent_alignment_blocks_both_uploads_and_file_export(self):
        self.csv.write_text("incident_id,latitude\nTEST,0\n")
        alignment = self.csv.with_suffix(".ttl")
        alignment.write_text((ROOT / "sord_to_cdm_mapper.ttl").read_text() +
                             "\nsord:SexualViolenceIncident owl:disjointWith hds:Incident .\n")
        output = self.csv.with_name("previous.ttl")
        convert(self.csv, output)
        previous = output.read_bytes()
        message = "OWL-RL detected an inconsistency in the release."
        with patch("csv_reports_to_rdf.ALIGNMENT_FILE", alignment), \
             patch.multiple(web, AG_BASE_URL="http://localhost", AG_REPO="test", AG_USER="test", AG_PASSWORD="test"), \
             patch.dict(web.app.config, SECRET_KEY="test"), patch.object(web, "requests") as transport, \
             patch.object(web, "ensure_fuseki_dataset") as ensure, self.assertLogs("csv_reports_to_rdf") as logs:
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["role"] = "reviewer"
            for route in ("/convert_and_upload", "/convert_and_upload_allegrograph"):
                response = client.post(route)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json["message"], message)
            with self.assertRaises(ReleaseValidationError):
                convert(self.csv, output)
        self.assertFalse(transport.mock_calls)
        ensure.assert_not_called()
        self.assertEqual(output.read_bytes(), previous)
        self.assertEqual(len(logs.records), 3)
        for record in logs.records:
            self.assertRegex(record.getMessage(), r"^OWL-RL materialization rejected the release \(\d+ diagnostics\)\.$")

    def test_materialize_from_source_rdf(self):
        terms = load_terms()
        source = build_source_graph(self.csv)
        incident, = source.subjects(RDF.type, SORD.SexualViolenceIncident)
        before = set(source)
        self.assertTrue(all(term not in terms.values() for triple in source for term in triple))
        alignment = mapped_graph(ROOT / "sord_to_cdm_mapper.ttl", terms)
        derived = materialize_cdm(source, alignment, terms, load_hds_model())
        self.assertEqual(set(derived), {
            (incident, RDF.type, terms["Incident"]),
            (incident, terms["incidentDomain"], terms["sexualViolence"]),
            (incident, terms["victimCount"], Literal(3)),
        })
        self.assertEqual(set(source), before)
        self.assertEqual(set(validated_graph(self.csv)), before | set(derived))

    def test_updated_alignment_and_model_materialize_new_term(self):
        # A new CDM property and a two-step path require only Turtle changes.
        with self.model.open("a") as model:
            model.write("<urn:metrics:total> a <http://www.w3.org/2002/07/owl#DatatypeProperty> .\n")
        alignment = self.model.parent / "extended.ttl"
        alignment.write_text((ROOT / "sord_to_cdm_mapper.ttl").read_text() + """
            hds:victimCount rdfs:subPropertyOf <urn:bridge:count> .
            <urn:bridge:count> rdfs:subPropertyOf <urn:metrics:total> .
        """)
        with patch("csv_reports_to_rdf.ALIGNMENT_FILE", alignment):
            release = validated_graph(self.csv)
        self.assertIn((None, URIRef("urn:metrics:total"), Literal(3)), release)
        self.assertNotIn((None, URIRef("urn:bridge:count"), None), release)
        self.assertNotIn((None, RDFS.subPropertyOf, None), release)

    def test_bad_mappings_fail_before_release(self):
        for changes in ({"victimCount": "relative"}, {"victimCount": "urn:metrics:missing"},
                        {"victimCount": self.values["Incident"]}, {"extra": "urn:unused"}):
            with self.subTest(changes=changes):
                self.mapping.write_text(json.dumps(self.values | changes))
                with self.assertRaises(ValueError):
                    validated_graph(self.csv)

    def test_cached_model_must_match_current_mapping(self):
        url = "https://example.invalid/hds.ttl"
        payload = BytesIO(self.model.read_bytes())
        payload.geturl = lambda: url
        with patch.dict(os.environ, HDS_MODEL_CACHE_DIR=str(self.model.parent)):
            with patch("hds_model.urlopen", return_value=payload):
                load_hds_model(url)
            self.mapping.write_text(json.dumps(self.values | {"victimCount": "urn:metrics:updated"}))
            with patch("hds_model.urlopen", side_effect=TimeoutError):
                with self.assertRaisesRegex(ValueError, "required declaration"):
                    load_hds_model(url)
