"""Validate functional coverage decisions against the discovery snapshot."""

from collections import Counter
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from product_graph.storage import site_origin

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class OperationReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: NonEmpty
    method: NonEmpty
    path: NonEmpty


class FeatureDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: NonEmpty
    status: Literal["documented", "gap_in_compared_api", "unresolved"]
    rationale: NonEmpty
    document: NonEmpty | None = None
    page: NonEmpty
    method: NonEmpty
    route: NonEmpty
    equivalent_operations: list[OperationReference] = Field(default_factory=list)
    related_operations: list[OperationReference] = Field(default_factory=list)


def request_route(url):
    return site_origin(url) + (urlsplit(url).path or "/")


def validate_feature_decisions(raw_decisions, features, exchanges, operations):
    decisions = TypeAdapter(list[FeatureDecision]).validate_python(raw_decisions)
    documents = {feature["url"]: feature for feature in features}
    observed = {(exchange["page"], exchange["method"], request_route(exchange["url"]))
                for exchange in exchanges}
    seen = set()
    reviewed = []
    for decision in decisions:
        if decision.label.casefold() in seen:
            raise ValueError(f"Duplicate capability label: {decision.label}")
        seen.add(decision.label.casefold())
        document = documents.get(decision.document)
        if decision.document and document is None:
            raise ValueError(f"{decision.label}: feature document is absent from the archive")
        if (decision.page, decision.method, decision.route) not in observed:
            raise ValueError(f"{decision.label}: cited method and route were absent on the cited page")
        if (decision.status == "documented") != bool(decision.equivalent_operations):
            raise ValueError(f"{decision.label}: documented coverage requires an equivalent operation")
        if decision.status == "gap_in_compared_api" and (document is None or not operations):
            raise ValueError(f"{decision.label}: a gap requires a feature document and API reference")
        references = [*decision.equivalent_operations, *decision.related_operations]
        keys = [(ref.source, ref.method, ref.path) for ref in references]
        if len(set(keys)) != len(keys) or any(key not in operations for key in keys):
            raise ValueError(f"{decision.label}: duplicate or unknown API operation reference")
        reviewed.append({
            **decision.model_dump(),
            "document_in_sitemap": document["sitemap_listed"] if document else None,
        })
    statuses = Counter(decision.status for decision in decisions)
    return {"capabilities": reviewed, "counts": dict(sorted(statuses.items()))}
