"""Load the configured HDS Turtle vocabulary once per conversion."""

from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

from rdflib import Graph

DEFAULT_MODEL = Path(__file__).resolve().parent / "ontology" / "hds-provisional.ttl"


def load_hds_model(source=DEFAULT_MODEL):
    """Read a local Turtle file or the raw HTTPS file of a Git revision."""
    graph = Graph()
    location = str(source)
    if location.lower().startswith("https://"):
        with urlopen(location, timeout=10) as response:
            return graph.parse(data=response.read(), publicID=response.geturl(), format="turtle")
    if "://" in location:
        raise ValueError(f"Unsupported model URL scheme: {urlsplit(location).scheme}")
    return graph.parse(location=Path(source).resolve().as_uri(), format="turtle")
