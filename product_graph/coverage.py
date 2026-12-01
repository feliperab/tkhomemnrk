"""Compare independently collected documentation, interface, and API evidence."""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from product_graph.documentation import same_feature_section
from product_graph.feature_review import validate_feature_decisions
from product_graph.reconciliation import ExchangeOperationIndex, feature_evidence, sitemap_key
from product_graph.storage import save_inventory, site_origin, write_atomic


def terms(text):
    separated = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text or "")
    return frozenset(re.findall(r"[a-z0-9]+", separated.lower()))


def route(path):
    return re.sub(r"\{[^}]+\}", "{}", path).rstrip("/") or "/"


def api_route_keys(operation):
    method = operation["method"]
    if "endpoints" not in operation:
        return [(None, method, route(operation["path"]))]
    return [(site_origin(endpoint), method, route(urlsplit(endpoint).path))
            for endpoint in operation["endpoints"]]


class DocumentedRoutes:
    def __init__(self):
        self.exact = defaultdict(set)
        self.templates = defaultdict(dict)

    def add(self, key, value):
        origin, method, path = key
        if "{}" not in path:
            self.exact[key].add(value)
            return
        templates = self.templates[origin, method]
        if path not in templates:
            pattern = re.compile(re.escape(path).replace(re.escape("{}"), r"[^/]+"))
            specificity = (sum("{}" not in segment for segment in path.split("/")),
                           len(path.replace("{}", "")), -path.count("{}"))
            templates[path] = pattern, specificity, set()
        templates[path][2].add(value)

    def __bool__(self):
        return bool(self.exact or self.templates)

    def match(self, method, url):
        path = urlsplit(url).path.rstrip("/") or "/"
        return self._match(site_origin(url), method, path), self._match(None, method, path)

    def _match(self, origin, method, path):
        exact = self.exact.get((origin, method, path))
        if exact:
            return exact
        matches = set()
        best = None
        for pattern, specificity, values in self.templates.get((origin, method), {}).values():
            if (best is not None and specificity < best) or not pattern.fullmatch(path):
                continue
            if best != specificity:
                matches.clear()
                best = specificity
            matches.update(values)
        return matches


def probe_association(interaction, request):
    if interaction["status"] == "changed" and request.get("query_changed") is True:
        return "linked_to_filter_change"
    if interaction["status"] == "opened" and request.get("also_seen_before") is False:
        return "first_seen_after_open"
    return None


def network_observations(page, *, successful_probes_only=False):
    for request in page.get("network", []):
        if request["resource_type"] in {"Fetch", "XHR"}:
            yield None, request
    for interaction in page.get("interactions", []):
        for request in interaction["network"]:
            if not successful_probes_only or probe_association(interaction, request):
                yield interaction["control"], request


def feature_sitemap_coverage(documentation, sitemap):
    crawl = documentation.get("feature_crawl", {})
    errors = {error["url"]: error for error in crawl.get("errors", ())}
    pending = set(crawl.get("pending", ()))
    visited = set(crawl.get("visited", ()))
    documents = {sitemap_key(page["url"]) for page in documentation["documents"]
                 if page["kind"] == "features"}
    sitemap_urls = sorted(set(sitemap.get("urls", ())))
    sections = []
    for root in crawl.get("roots", ()):
        counts = Counter()
        unresolved = []
        archived_with_error = []
        archived_via_redirect = []
        for url in sitemap_urls:
            if not same_feature_section(root, url):
                continue
            failure = errors.get(url)
            destination = crawl.get("redirects", {}).get(url)
            archived_destination = (
                destination and same_feature_section(root, destination) and sitemap_key(destination) in documents
            )
            if sitemap_key(url) in documents or archived_destination:
                counts["archived"] += 1
                if archived_destination:
                    archived_via_redirect.append({"url": url, "destination": destination})
                if failure:
                    archived_with_error.append(failure)
                continue
            if url in pending:
                status = "pending"
            elif failure:
                status = "failed"
            else:
                status = "visited_without_document" if url in visited else "unseen"
            counts[status] += 1
            row = {"url": url, "status": status}
            if failure:
                row["last_error"] = failure
            unresolved.append(row)
        section = {
            "root": root, "sitemap_urls": counts.total(), "archived_urls": counts["archived"],
            "unresolved_urls": unresolved, "archived_with_error": archived_with_error,
        }
        if archived_via_redirect:
            section["archived_via_redirect"] = archived_via_redirect
        sections.append(section)
    return {"sections": sections, "crawl_errors": dict(sorted(Counter(
        error["error"] for error in crawl.get("errors", ())
    ).items()))}


def compare(documentation, public, inventory):
    routes = DocumentedRoutes()
    operations = {}
    for source in [*public.get("specifications", []), *documentation["documents"]]:
        for operation in source.get("operations", []):
            identity = (source["url"], operation["method"], operation["path"])
            operations[identity] = operation
            for key in api_route_keys(operation):
                routes.add(key, source["url"])
    api_terms = {terms(operation.get(field)) for operation in operations.values()
                 for field in ("summary", "operation_id")} - {frozenset()}
    operation_index = ExchangeOperationIndex(operations)
    operation_candidates = {}
    feature_pages = {}
    for document in documentation["documents"]:
        if document["kind"] == "features":
            for label in [document["title"], *document["headings"]]:
                key = terms(label)
                if key:
                    feature_pages.setdefault(key, {"label": label, "urls": set()})["urls"].add(document["url"])

    matched_features = set()
    candidates = []
    exchanges = []
    for page in inventory["pages"]:
        if page["status"] != "observed":
            continue
        for label in page["controls"]:
            key = terms(label)
            feature = feature_pages.get(key) if len(key) > 1 else None
            if feature:
                matched_features.add(key)
            candidates.append({"label": label, "page": page["url"],
                               "feature_sources": sorted(feature["urls"]) if feature else [],
                               "api_evidence": ("label_match" if key in api_terms
                                                else "unmatched" if api_terms else "unknown")})
        for control, request in network_observations(page):
            full, path_only = routes.match(request["method"], request["url"])
            evidence = ("route_match" if full else "path_match" if path_only
                        else "unmatched" if routes else "unknown")
            exchange = {"page": page["url"], "url": request["url"], "method": request["method"],
                        "api_evidence": evidence,
                        "api_sources": sorted(full | path_only)}
            if evidence == "unmatched":
                key = (request["method"], request["url"])
                if key not in operation_candidates:
                    operation_candidates[key] = operation_index.match(*key)
                exchange["api_candidates"] = operation_candidates[key]
            if control is not None:
                exchange.update(control=control, also_seen_before=request["also_seen_before"])
            exchanges.append(exchange)
    sitemap = public.get("sitemap", {})
    features = feature_evidence(documentation["documents"], operations, inventory["pages"],
                                sitemap.get("urls", []))
    report = {"api_operations_compared": len(operations), "interface_candidates": candidates,
            "feature_evidence": features,
            "feature_sitemap_coverage": feature_sitemap_coverage(documentation, sitemap),
            "observed_exchanges": exchanges, "documented_features_without_label_match": [
                {"label": feature["label"], "urls": sorted(feature["urls"])}
                for key, feature in feature_pages.items() if key not in matched_features
            ]}

    if "feature_decisions" in inventory:
        report["functional_coverage"] = validate_feature_decisions(
            inventory["feature_decisions"], features, exchanges, operations,
        )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--database", help="Optional catalog database URL")
    parser.add_argument("--feature-docs", type=Path, metavar="REPORT",
                        help="Merge the resumed documentation report before recalculating coverage")
    parser.add_argument("--feature-decisions", type=Path,
                        help="Record functional coverage decisions with inventory references")
    args = parser.parse_args()
    inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
    if "documentation" not in inventory or "public_sources" not in inventory:
        parser.error("the inventory must contain documentation and public_sources")
    if args.feature_docs:
        report = json.loads(args.feature_docs.read_text(encoding="utf-8"))
        resumed = report.get("documentation", report)
        current = inventory["documentation"]
        known_roots = set(current.get("feature_crawl", {}).get("roots", ()))
        known_roots.update(item["url"] for item in current["documents"] if item["kind"] == "features")
        roots = set(resumed["feature_crawl"]["roots"])
        if not roots or not roots <= known_roots:
            parser.error("the report must resume sections already approved in the inventory")
        http_failures = {
            error["url"] for error in resumed["feature_crawl"]["errors"]
            if error["error"] == "DocumentHTTPError"
        }
        documents = {(item["kind"], item["url"]): item for item in current["documents"]}
        for item in resumed["documents"]:
            if item["kind"] == "features" and item.get("section", item["url"]) in roots:
                documents[item["kind"], item["url"]] = item
        for url in http_failures:
            documents.pop(("features", url), None)
        current["documents"] = list(documents.values())
        current["feature_crawl"] = resumed["feature_crawl"]
    try:
        if args.feature_decisions:
            inventory["feature_decisions"] = json.loads(args.feature_decisions.read_text(encoding="utf-8"))
        inventory["coverage"] = compare(inventory["documentation"], inventory["public_sources"], inventory)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    write_atomic(args.output, (json.dumps(inventory, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    print(f"{len(inventory['coverage']['feature_evidence'])} feature documentation pages in {args.output}.")
    if args.database:
        print(f"Saved the discovery run in the catalog with ID {save_inventory(args.database, inventory)}.")


if __name__ == "__main__":
    main()
