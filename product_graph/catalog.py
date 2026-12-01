"""Project a discovery snapshot into a graph of evidence and action candidates."""

import hashlib
import json
from typing import Literal

import rustworkx as rx
from pydantic import BaseModel, Field

from product_graph.actions import action_contract, observed_reads
from product_graph.coverage import DocumentedRoutes, api_route_keys, probe_association
from product_graph.feature_review import request_route


NodeKind = Literal[
    "page", "documentation", "feature", "control", "interaction", "form", "http_exchange", "api_operation",
    "observed_action", "capability",
]


class Node(BaseModel):
    id: str
    kind: NodeKind
    label: str
    details: dict = Field(default_factory=dict)

    def summary(self):
        if "contract" not in self.details:
            return self
        details = {key: value for key, value in self.details.items() if key != "contract"}
        return self.model_copy(update={"details": {**details, "contract_available": True}})


class EvidenceLink(BaseModel):
    relation: str
    evidence: Node


class CatalogGraph:
    def __init__(self, inventory, service_origins=()):
        self.graph = rx.PyDiGraph(multigraph=False)
        self.index = {}
        self.routes = DocumentedRoutes()
        coverage = inventory.get("coverage", {})
        capabilities = coverage.get("functional_coverage", {}).get("capabilities", [])
        exchange_routes = {(item["page"], item["method"], item["route"]): set()
                           for item in capabilities}
        controls = {(item["page"], item["label"]): item
                    for item in coverage.get("interface_candidates", [])}
        exchanges = {(item["page"], item["method"], item["url"]): item
                     for item in coverage.get("observed_exchanges", [])}

        for document in inventory.get("documentation", {}).get("documents", []):
            self.add_document(document["url"], document["title"], document["kind"], document["operations"])
        for spec in inventory.get("public_sources", {}).get("specifications", []):
            if "operations" in spec:
                self.add_document(spec["url"], "OpenAPI specification", "openapi", spec["operations"])

        for page in inventory["pages"]:
            if page["status"] != "observed":
                continue
            url = page["url"]
            page_index = self.add("page", url, url=url)
            control_nodes = {}
            for label in page["controls"]:
                evidence = controls.get((url, label), {})
                candidate = self.add("control", label, page=url, api_evidence=evidence.get("api_evidence"),
                                     key={"page": url, "label": label})
                control_nodes[label] = candidate
                self.graph.add_edge(candidate, page_index, "observed_on")
                for source in evidence.get("feature_sources", []):
                    doc_id = node_id("documentation", url=source)
                    if doc_id in self.index:
                        self.graph.add_edge(candidate, self.index[doc_id], "documented_in")
            for form in page.get("forms", []):
                form_index = self.add("form", form["label"] or f'{form["method"]} form',
                                      page=url, **form, key={"page": url, "form": form})
                self.graph.add_edge(form_index, page_index, "observed_on")
            for request in page.get("network", []):
                if request["resource_type"] in {"Fetch", "XHR"}:
                    self.add_exchange(url, page_index, request, exchanges, exchange_routes)
            for position, trial in enumerate(page.get("interactions", [])):
                control = trial["control"]
                details = {key: value for key, value in trial.items() if key != "network"}
                identity = {"page": url, "control": control}
                if node_id("interaction", **identity) in self.index:
                    identity["position"] = position
                interaction = self.add("interaction", control["label"], page=url, **details, key=identity)
                self.graph.add_edge(interaction, page_index, "observed_on")
                if control["label"] in control_nodes:
                    control_index = control_nodes[control["label"]]
                    self.graph.add_edge(control_index, interaction, "probed_by")
                    self.graph.add_edge(interaction, control_index, "probes_control")
                for request in trial["network"]:
                    exchange = self.add_exchange(
                        url, page_index, request, exchanges, exchange_routes, control=control,
                    )
                    if request.get("query_changed"):
                        relation = "observed_with_changed_query"
                    else:
                        relation = "also_seen_before_probe" if request["also_seen_before"] else "observed_after_probe"
                    self.graph.add_edge(interaction, exchange, relation)
                    self.graph.add_edge(exchange, interaction,
                                        probe_association(trial, request) or "observed_during_probe")

        for feature in coverage.get("feature_evidence", []):
            self.add_feature(feature)

        if "start" in inventory:
            self.add_observed_actions(inventory, service_origins)
        for capability in capabilities:
            self.add_capability(capability, exchange_routes)

    def add_observed_actions(self, inventory, service_origins):
        observations = {}
        for action in observed_reads(inventory, service_origins, observations=observations):
            index = self.add(
                "observed_action", f"GET {action.origin}{action.path}", tool_name=action.name,
                api_evidence=action.api_evidence, control_label=action.control_label,
                contract=action_contract(action), key={"tool_name": action.name},
            )
            for url, request, control in observations[action.name]:
                exchange = self.index[node_id("http_exchange", **exchange_key(url, request, control))]
                self.graph.add_edge(index, exchange, "derived_from")
                self.graph.add_edge(exchange, index, "supports_action")

    def add_feature(self, feature):
        url = feature["url"]
        details = {key: value for key, value in feature.items() if key != "title"}
        index = self.add("feature", feature["title"], **details, key={"url": url})
        self.link(index, "documented_in", "documentation", url=url)
        for candidate in feature["ui_candidates"]:
            for page in candidate["pages"]:
                self.link(index, "possible_interface_match", "control", page=page, label=candidate["label"])
        for candidate in feature["api_candidates"]:
            self.link(index, "possible_api_match", "api_operation",
                      source=candidate["source"], method=candidate["method"], path=candidate["path"])

    def link(self, origin, relation, kind, **key):
        destination = self.index.get(node_id(kind, **key))
        if destination is not None:
            self.graph.add_edge(origin, destination, relation)

    def add_capability(self, capability, exchange_routes):
        label = capability["label"]
        details = {key: value for key, value in capability.items() if key != "label"}
        index = self.add("capability", label, **details, key={"label": label})
        if capability["document"]:
            self.link(index, "described_in", "feature", url=capability["document"])
        route_key = (capability["page"], capability["method"], capability["route"])
        candidates = set()
        for exchange in sorted(exchange_routes[route_key]):
            self.graph.add_edge(index, exchange, "observed_exchange")
            candidates.update(destination for _, destination, relation in self.graph.out_edges(exchange)
                              if relation == "supports_action")
        for candidate in sorted(candidates):
            self.graph.add_edge(index, candidate, "compiled_read_candidate")
        for key, relation in (("equivalent_operations", "equivalent_api_operation"),
                              ("related_operations", "compared_api_operation")):
            for reference in capability[key]:
                self.link(index, relation, "api_operation", **reference)

    def add_exchange(self, url, page_index, request, exchanges, exchange_routes, *, control=None):
        method, destination = request["method"], request["url"]
        coverage = exchanges.get((url, method, destination), {})
        candidates = coverage.get("api_candidates", [])
        exchange = self.add("http_exchange", f"{method} {destination}", page=url,
                            request=request, api_evidence=coverage.get("api_evidence"), api_candidates=candidates,
                            key=exchange_key(url, request, control))
        self.graph.add_edge(exchange, page_index, "observed_on")
        matching = exchange_routes.get((url, method, request_route(destination))) if exchange_routes else None
        if matching is not None:
            matching.add(exchange)
        exact, path_only = self.routes.match(method, destination)
        for operations, relation in ((exact, "matches_documented_route"),
                                     (path_only, "matches_documented_path")):
            for operation in sorted(operations):
                self.graph.add_edge(exchange, operation, relation)
        for candidate in candidates:
            self.link(exchange, "possible_api_match", "api_operation",
                      source=candidate["source"], method=candidate["method"], path=candidate["path"])
        return exchange

    def add(self, kind, title, *, key=None, **details):
        identifier = node_id(kind, **(key if key is not None else details))
        if identifier not in self.index:
            self.index[identifier] = self.graph.add_node(
                Node(id=identifier, kind=kind, label=title, details=details)
            )
        return self.index[identifier]

    def add_document(self, url, title, kind, operations):
        document = self.add("documentation", title or url, url=url, category=kind, key={"url": url})
        for operation in operations:
            method, path = operation["method"], operation["path"]
            selector = f"{method} {path}"
            label = operation.get("summary") or operation.get("operation_id") or selector
            candidate = self.add("api_operation", label, **operation, source=url, operation_selector=selector,
                                 key={"source": url, "method": method, "path": path})
            self.graph.add_edge(candidate, document, "specified_in")
            for key in api_route_keys(operation):
                self.routes.add(key, candidate)

    def search(self, kind, text, offset, limit):
        query = text.casefold()
        matches = sorted(
            (node for node in self.graph.nodes()
             if (kind is None or node.kind == kind)
             and (query in node.label.casefold() or any(
                 query in str(node.details.get(field, "")).casefold()
                 for field in ("page", "operation_id", "operation_selector", "tool_name")
             ))),
            key=lambda node: (node.label.casefold(), node.id),
        )
        page = [node.summary() for node in matches[offset:offset + limit]]
        return page, len(matches)

    def evidence(self, identifier):
        index = self.index.get(identifier)
        if index is None:
            return None, []
        return self.graph[index], [
            EvidenceLink(relation=relation, evidence=self.graph[destination].summary())
            for _, destination, relation in self.graph.out_edges(index)
        ]


def exchange_key(url, request, control):
    key = {"page": url, "request": request}
    if control:
        key["control"] = control
    return key


def node_id(kind, **key):
    encoded = json.dumps([kind, key], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()
