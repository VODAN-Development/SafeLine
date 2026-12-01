"""Model sources, cache behaviour and compatibility with SafeLine's mapping."""
import json
import os
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.response import addinfourl

from rdflib import Dataset, Graph, Literal, OWL, RDF, RDFS, SKOS, URIRef, XSD
from rdflib.compare import isomorphic

from csv_reports_to_rdf import validated_graph
from hds_mapping import SAFELINE, GEO, HDS, ROOT, incident_counts_query
from hds_model import DEFAULT_EXTENSION, DEFAULT_MODEL, load_hds_model

MODEL_URL = "https://example.invalid/repo/model.ttl"


def turtle_response(content):
    """urlopen reads bytes and supplies the base URL for relative RDF terms."""
    return addinfourl(BytesIO(content), {}, MODEL_URL)


class ModelSourceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cache = self.root / "cache"
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE="", SAFELINE_EXTENSION="", HDS_MODEL_FALLBACK="",
                                     HDS_MODEL_CACHE_DIR=str(self.cache),
                                     SAFELINE_DIRECT_MAPPING="", HDS_SHARED_SHAPES=""))
        self.original = DEFAULT_MODEL.read_bytes()

    def test_bundled_vocabularies_have_separate_owners(self):
        cdm = Graph().parse(DEFAULT_MODEL)
        extension = Graph().parse(DEFAULT_EXTENSION)
        self.assertIn((HDS.Incident, RDF.type, OWL.Class), cdm)
        self.assertIn((SAFELINE.Victim, RDF.type, OWL.Class), extension)
        for subject in cdm.subjects():
            self.assertFalse(str(subject).startswith(str(SAFELINE)), subject)
        for subject in extension.subjects():
            self.assertFalse(str(subject).startswith(str(HDS)), subject)
        self.assertTrue(isomorphic(load_hds_model(), cdm + extension))

    def test_remote_updates_keep_the_last_compatible_model(self):
        updated = self.original + b"\nhds:Extra a owl:Class ."
        with patch("hds_model.urlopen", return_value=turtle_response(self.original)) as fetch:
            first = load_hds_model(MODEL_URL)
            fetch.assert_called_once_with(MODEL_URL, timeout=10)
        self.assertTrue(isomorphic(first, load_hds_model()))
        self.assertIn((HDS.Incident, RDF.type, OWL.Class), first)
        self.assertIn((HDS.sexualViolence, RDF.type, SKOS.Concept), first)
        self.assertNotIn((HDS.Extra, RDF.type, OWL.Class), first)

        with patch("hds_model.urlopen", return_value=turtle_response(updated)):
            accepted = load_hds_model(MODEL_URL)
        self.assertIn((HDS.Extra, RDF.type, OWL.Class), accepted)

        for invalid in (b"not turtle!", updated.replace(b"hds:victimCount", b"hds:count"),
                        updated.replace(b"xsd:integer", b"xsd:string")):
            with patch("hds_model.urlopen", return_value=turtle_response(invalid)):
                self.assertTrue(isomorphic(accepted, load_hds_model(MODEL_URL)))
        with patch("hds_model.urlopen", side_effect=TimeoutError):
            self.assertTrue(isomorphic(accepted, load_hds_model(MODEL_URL)))

    def test_cached_cdm_uses_the_current_local_extension(self):
        extension = self.root / "extension.ttl"
        extension.write_bytes(DEFAULT_EXTENSION.read_bytes())
        os.environ["SAFELINE_EXTENSION"] = str(extension)
        with patch("hds_model.urlopen", return_value=turtle_response(self.original)):
            model = load_hds_model(MODEL_URL)
        self.assertIn((SAFELINE.town, RDFS.range, XSD.string), model)
        cache_file, = self.cache.glob("*.nt")
        self.assertTrue(isomorphic(Graph().parse(cache_file), Graph().parse(DEFAULT_MODEL)))

        local = Graph().parse(extension)
        local.set((SAFELINE.town, RDFS.range, XSD.integer))
        local.serialize(extension, format="turtle")
        with patch("hds_model.urlopen", side_effect=TimeoutError):
            model = load_hds_model(MODEL_URL)
            self.assertEqual(set(model.objects(SAFELINE.town, RDFS.range)), {XSD.integer})
            local.remove((SAFELINE.town, RDF.type, OWL.DatatypeProperty))
            local.serialize(extension, format="turtle")
            with self.assertRaisesRegex(ValueError, "required declaration for town"):
                load_hds_model(MODEL_URL)

    def test_offline_cache_is_specific_to_its_source(self):
        csv_file = self.root / "release.csv"
        csv_file.write_text("incident_id,num_victims\nTEST,2\n")
        with patch("hds_model.urlopen", return_value=turtle_response(self.original)):
            initial = validated_graph(csv_file, MODEL_URL)
        os.environ["HDS_MODEL_FALLBACK"] = str(self.root / "missing.ttl")
        with patch("hds_model.urlopen", side_effect=TimeoutError):
            self.assertTrue(isomorphic(initial, validated_graph(csv_file, MODEL_URL)))
            with self.assertRaises(FileNotFoundError):
                validated_graph(csv_file, MODEL_URL + "?other")

    def test_cold_start_uses_fallback_only_for_unavailable_sources(self):
        with patch("hds_model.urlopen", side_effect=TimeoutError):
            self.assertTrue(isomorphic(load_hds_model(MODEL_URL), load_hds_model()))
        self.assertFalse(self.cache.exists())

        for payload in (b"not turtle!", b"<urn:x> a <urn:y> ."):
            with patch("hds_model.urlopen", return_value=turtle_response(payload)):
                with self.assertRaises(ValueError):
                    load_hds_model(MODEL_URL)
        with self.assertRaises(FileNotFoundError):
            load_hds_model(self.root / "missing.ttl")

    def test_project_env_fallback_recovery_and_process_overrides(self):
        # Resolve .env and relative paths in an isolated project.
        self.enterContext(patch("hds_model.PROJECT_ROOT", self.root))
        self.enterContext(patch("hds_mapping.ROOT", self.root))
        os.environ["SAFELINE_DIRECT_MAPPING"] = str(ROOT / "config/direct-hds.json")
        for key in ("HDS_MODEL_SOURCE", "HDS_MODEL_FALLBACK", "HDS_MODEL_CACHE_DIR"):
            del os.environ[key]
        (self.root / ".env").write_text(f"HDS_MODEL_SOURCE={MODEL_URL}\nHDS_MODEL_FALLBACK=local.ttl\n"
                                         "HDS_MODEL_CACHE_DIR=file-cache\n")
        fallback = self.root / "local.ttl"
        fallback.write_bytes(self.original + b"\nhds:Local a owl:Class .")
        with patch("hds_model.urlopen", side_effect=TimeoutError) as fetch:
            self.assertIn((HDS.Local, RDF.type, OWL.Class), load_hds_model())
            fetch.assert_called_once_with(MODEL_URL, timeout=10)
            fallback.write_text("<urn:x> a <urn:y> .")
            with self.assertRaisesRegex(ValueError, "required declaration"):
                load_hds_model()

        for directory in ("file-cache", "process-cache"):
            if directory == "process-cache":
                os.environ["HDS_MODEL_CACHE_DIR"] = directory
            with patch("hds_model.urlopen", return_value=turtle_response(self.original)):
                self.assertNotIn((HDS.Local, RDF.type, OWL.Class), load_hds_model())
            self.assertEqual(len(list((self.root / directory).glob("*.nt"))), 1)


class MappingTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.csv = root / "release.csv"
        self.csv.write_text("incident_id,num_victims,violence_type,victim_age\nTEST,3,Sexual Assault,35\n")
        self.model = root / "model.ttl"
        self.extension = root / "extension.ttl"
        self.extension.write_bytes(DEFAULT_EXTENSION.read_bytes())
        self.mapping = root / "mapping.json"
        self.profile = json.loads((ROOT / "config/direct-hds.json").read_text(encoding="utf-8"))
        self.mapping.write_text(json.dumps(self.profile))
        self.model.write_bytes(DEFAULT_MODEL.read_bytes())
        self.enterContext(patch.dict(os.environ, HDS_MODEL_SOURCE=str(self.model), SAFELINE_EXTENSION=str(self.extension), HDS_SHARED_SHAPES="",
                                     SAFELINE_DIRECT_MAPPING=str(self.mapping), HDS_MODEL_CACHE_DIR=str(root)))

    def test_custom_terms_drive_conversion_reporting_and_shapes(self):
        terms = {"Incident": "urn:events:Report", "victimCount": "urn:metrics:people",
                 "incidentDomain": "urn:events:category", "sexualViolence": "urn:codes:SV",
                 "age": "urn:metrics:age"}
        self.profile["termOverrides"].update(terms)
        self.mapping.write_text(json.dumps(self.profile))
        # Replace the same term wherever it occurs, including domains and ranges.
        renamed = {HDS.Incident: URIRef(terms["Incident"]), HDS.victimCount: URIRef(terms["victimCount"]),
                   HDS.incidentDomain: URIRef(terms["incidentDomain"]), HDS.sexualViolence: URIRef(terms["sexualViolence"]),
                   SAFELINE.age: URIRef(terms["age"])}
        for path in (self.model, self.extension):
            model = Graph()
            for subject, predicate, value in Graph().parse(path):
                model.add((renamed.get(subject, subject), renamed.get(predicate, predicate), renamed.get(value, value)))
            model.serialize(path, format="turtle")

        release = validated_graph(self.csv)
        incident, = release.subjects(RDF.type, URIRef("urn:events:Report"))
        self.assertIn((incident, URIRef("urn:events:category"), URIRef("urn:codes:SV")), release)
        self.assertNotIn((incident, RDF.type, HDS.Incident), release)
        self.assertIn((None, URIRef("urn:metrics:age"), Literal(35)), release)
        store = Dataset()
        target = URIRef("urn:test:release")
        named_graph = store.graph(target)
        for triple in release:
            named_graph.add(triple)
        self.assertEqual(list(store.query(incident_counts_query())), [(target, Literal(1), Literal(3))])

        self.csv.write_text("incident_id,num_victims,victim_age\nTEST,3,131\n")
        with self.assertRaisesRegex(ValueError, "Victim age"):
            validated_graph(self.csv)
        self.csv.write_text("incident_id,num_victims,victim_age\nTEST,3,35\n")
        shapes = self.model.with_name("shared.ttl")
        shapes.write_text("""
            @prefix sh: <http://www.w3.org/ns/shacl#> .
            <urn:rule> sh:targetClass <urn:events:Report> ; sh:path <urn:metrics:people> ; sh:maxInclusive 2 .
        """)
        os.environ["HDS_SHARED_SHAPES"] = str(shapes)
        with self.assertRaisesRegex(ValueError, "shared HDS"):
            validated_graph(self.csv)

    def test_invalid_mapping_terms_block_release(self):
        for role, iri in [("victimCount", "relative"), ("age", "urn:undeclared:age"),
                          ("victimCount", str(HDS.Incident)), ("extra", "urn:unused")]:
            with self.subTest(role=role, iri=iri):
                overrides = dict(self.profile["termOverrides"])
                overrides[role] = iri
                profile = self.profile.copy()
                profile["termOverrides"] = overrides
                self.mapping.write_text(json.dumps(profile))
                with self.assertRaises(ValueError):
                    validated_graph(self.csv)

    def test_deprecated_terms_and_incompatible_ranges_block_release(self):
        for triple in [(SAFELINE.age, OWL.deprecated, Literal(True)), (GEO.lat, RDFS.range, XSD.date),
                       (SAFELINE.age, RDFS.range, XSD.string)]:
            with self.subTest(triple=triple):
                model = Graph().parse(DEFAULT_EXTENSION)
                model.set(triple)
                model.serialize(self.extension, format="turtle")
                with self.assertRaises(ValueError):
                    validated_graph(self.csv)

    def test_cache_is_checked_against_the_current_mapping(self):
        with patch("hds_model.urlopen", return_value=turtle_response(self.model.read_bytes())):
            load_hds_model(MODEL_URL)
        self.profile["termOverrides"]["victimCount"] = "urn:metrics:missing"
        self.mapping.write_text(json.dumps(self.profile))
        with patch("hds_model.urlopen", side_effect=TimeoutError):
            with self.assertRaisesRegex(ValueError, "required declaration"):
                load_hds_model(MODEL_URL)
