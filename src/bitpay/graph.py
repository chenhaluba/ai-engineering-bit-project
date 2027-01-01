"""Prepared questions to the knowledge graph. Callers choose a query and a customer; there is no way to send SPARQL.

`OntopGraph` is the product's path: Ontop rewrites SPARQL to SQL over the kg views. `LocalGraph` answers the same query files
over triples built from the same mapping file. It serves tests and the demonstration without containers, and is not Ontop.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path

import requests

from .config import ROOT
from .db import Database
from .errors import InvalidInput, Unavailable

INPUT_DIR, QUERY_DIR = ROOT / "ontop" / "input", ROOT / "ontop" / "queries"
QUERIES = ("pending_transfers", "active_products", "available_plans", "offer_history", "interactions", "follow_ups", "deposits_liquidity", "blockers")
CUSTOMER_ID = re.compile(r"C\d{3,9}")
VALUES_MARKER = "#VALUES#"
TIMEOUT_SECONDS = 20
XSD = "http://www.w3.org/2001/XMLSchema#"
MAPPING = re.compile(r"mappingId\s+(?P<name>\S+)\s+target\s+(?P<target>.+?)\s*\nsource\s+(?P<source>.+)")
NAME = re.compile(r"\{(\w+)\}")


def sparql(query_id: str, customer_id: str, at: datetime) -> str:
    """A fixed query file with two checked values placed in it."""
    if query_id not in QUERIES:
        raise InvalidInput("שאילתת הקשרים אינה מוכרת", allowed=list(QUERIES))

    if not CUSTOMER_ID.fullmatch(customer_id or ""):
        raise InvalidInput("מזהה הלקוח אינו תקין")

    bound = f'VALUES (?customerId ?at) {{ ("{customer_id}" "{at.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"^^<{XSD}dateTime>) }}'

    return (QUERY_DIR / f"{query_id}.rq").read_text(encoding="utf-8").replace(VALUES_MARKER, bound)


def _convert(text: str, datatype: str) -> object:
    readers = {f"{XSD}boolean": lambda raw: raw in ("true", "1"), f"{XSD}integer": int}

    return readers.get(datatype, str)(text)


class OntopGraph:
    backend = "ONTOP"

    def __init__(self, url: str | None = None):
        self.url = url or os.environ.get("ONTOP_URL", f"http://127.0.0.1:{os.environ.get('ONTOP_PORT', '48084')}/sparql")

    def ask(self, query_id: str, customer_id: str, at: datetime) -> list[dict]:
        question = sparql(query_id, customer_id, at)

        try:
            response = requests.post(self.url, data={"query": question}, headers={"Accept": "application/sparql-results+json"}, timeout=TIMEOUT_SECONDS)
            response.raise_for_status()
            bindings = response.json()["results"]["bindings"]
        except (requests.RequestException, ValueError, KeyError) as problem:
            raise Unavailable("גרף הקשרים אינו זמין כעת", system="ONTOP") from problem

        return [{name: _convert(cell["value"], cell.get("datatype", "")) for name, cell in row.items()} for row in bindings]


class LocalGraph:
    backend = "LOCAL_TRIPLES"

    def __init__(self, db: Database):
        self.db = db

    def ask(self, query_id: str, customer_id: str, at: datetime) -> list[dict]:
        answer = self._triples().query(sparql(query_id, customer_id, at))

        return [{str(name): _convert(str(term), str(getattr(term, "datatype", "") or "")) for name, term in row.asdict().items()} for row in answer]

    @cached_property
    def _ontology(self):
        from rdflib import Graph  # a development dependency: the container setup never loads it

        return Graph().parse(INPUT_DIR / "ontology.ttl")

    def _triples(self):
        """Apply every mapping to the current rows, then add what OWL 2 QL derives from the two hierarchies."""
        from rdflib import RDF, RDFS, Graph

        graph = Graph()
        mapping = (INPUT_DIR / "mapping.obda").read_text(encoding="utf-8")
        prefixes = "".join(f"@prefix {name} <{iri}> .\n" for name, iri in re.findall(r"^(\w*:)\s+(http\S+)$", mapping, re.M))
        turtle = [_filled(found["target"], row) for found in MAPPING.finditer(mapping) for row in self.db.fetch(found["source"])]
        graph.parse(data=prefixes + "\n".join(turtle), format="turtle")
        parents = {kind: set(self._ontology.transitive_objects(kind, RDFS.subClassOf)) for kind in self._ontology.subjects(RDFS.subClassOf)}
        wider = {relation: set(self._ontology.transitive_objects(relation, RDFS.subPropertyOf)) for relation in self._ontology.subjects(RDFS.subPropertyOf)}
        derived = [(subject, RDF.type, parent) for kind, above in parents.items() for subject in graph.subjects(RDF.type, kind) for parent in above]
        derived += [(subject, parent, target) for relation, above in wider.items() for subject, target in graph.subject_objects(relation) for parent in above]

        for triple in derived:
            graph.add(triple)

        return graph


def _filled(target: str, row: dict) -> str:
    """One row in the mapping's template. A statement whose column is NULL is left out, as in Ontop."""
    statements = []

    for block in re.split(r"\s\.(?:\s+|$)", target.strip()):
        subject, *parts = [part.strip() for part in block.split(" ; ")]
        known = [part for part in [subject, *parts] if all(row[name] is not None for name in NAME.findall(part))]

        if block.strip() and subject in known:
            statements.append(" ; ".join(_term(part, row) for part in known) + " .")

    return "\n".join(statements)


def _term(template: str, row: dict) -> str:
    literal = re.compile(r"\{(\w+)\}\^\^xsd:(\w+)")
    iri = re.compile(r":(\w+)/\{(\w+)\}")
    # RDF 1.1 makes "a" and "a"^^xsd:string one value, but rdflib compares them as two, so strings are written plain
    with_literals = literal.sub(lambda found: _quoted(row[found[1]]) + ("" if found[2] == "string" else f"^^xsd:{found[2]}"), template)

    return iri.sub(lambda found: f"<http://example.org/bitpay/data/{found[1]}/{row[found[2]]}>", with_literals)


def _quoted(content: object) -> str:
    text = str(content).lower() if isinstance(content, bool) else content.isoformat() if isinstance(content, datetime) else str(content)
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")

    return f'"{escaped}"'


def connect(db: Database) -> OntopGraph | LocalGraph:
    """GRAPH_BACKEND=local is for running without containers; anything else uses Ontop."""
    return LocalGraph(db) if os.environ.get("GRAPH_BACKEND") == "local" else OntopGraph()
