"""Compile and verify direct HTTP tools from recorded application traffic."""

import argparse
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, create_model

from product_graph.coverage import network_observations, probe_association
from product_graph.discover import SIDE_EFFECT_ROUTE
from product_graph.network import BODY_LIMIT, complete_query_keys
from product_graph.storage import site_origin, write_atomic

PATH = re.compile(r"/(?:[A-Za-z_][A-Za-z0-9_.-]*/?)*\Z")
SESSION_ROUTE = re.compile(
    r"(?:^|[/_-])(?:auth|oauth[0-9]*|login|signin|sign-in|token|tokens|credentials|secrets)(?:$|[/_-])",
    re.I,
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
LOGGER = logging.getLogger(__name__)
SENSITIVE_QUERY = re.compile(r"auth|token|password|secret|session|signature|apikey|credential")
CREDENTIAL_FIELDS = {
    "accesstoken", "apikey", "apisecret", "authorization", "authtoken", "bearertoken",
    "clientsecret", "cookie", "csrftoken", "idtoken", "oauthtoken", "password",
    "privatekey", "refreshtoken", "sessioncookie", "sessionid", "sessiontoken",
    "setcookie", "token", "xsrftoken",
}
QueryValue = Annotated[StrictStr, Field(max_length=2048)]

FETCH = """async ({origin, browserOrigin, path, query, status, limit}) => {
    if (location.origin !== browserOrigin) return {error: 'Wrong site in the authenticated tab'};
    const suffix = query.length ? '?' + new URLSearchParams(query).toString() : '';
    const response = await fetch(origin + path + suffix, {
        method: 'GET', credentials: origin === browserOrigin ? 'same-origin' : 'include',
        redirect: 'error', cache: 'no-store',
        headers: {Accept: 'application/json'}, signal: AbortSignal.timeout(10000)
    });
    const mime = (response.headers.get('content-type') || '').split(';')[0].trim();
    if (response.status !== status || !/^[\\w.+-]+\\/(?:json|[\\w.+-]+\\+json)$/i.test(mime)) {
        return {error: 'Unexpected response status or content type'};
    }
    const reader = response.body?.getReader();
    if (!reader) return {error: 'Expected a response body'};
    const decoder = new TextDecoder();
    let text = '', bytes = 0;
    try {
        while (true) {
            const {value, done} = await reader.read();
            if (done) break;
            bytes += value.byteLength;
            if (bytes > limit) return {error: 'Response exceeded the size limit'};
            text += decoder.decode(value, {stream: true});
        }
        return {data: JSON.parse(text + decoder.decode())};
    } finally {
        await reader.cancel();
    }
}"""


class ReadAction(BaseModel):
    name: str
    origin: str
    browser_origin: str | None = None
    path: str
    status: int
    response_schema: dict
    api_evidence: Literal["route_match", "path_match", "unmatched", "unknown"]
    control_label: str | None = None
    query_keys: tuple[str, ...] = ()


class ReadResult(BaseModel):
    data: JsonValue


class ActionError(RuntimeError):
    pass


def credential_field(names):
    return any(re.sub(r"[^a-z0-9]", "", name.lower()) in CREDENTIAL_FIELDS for name in names)


def schema_has_credentials(contract):
    if not isinstance(contract, dict):
        return False
    properties = contract.get("properties", {})
    if isinstance(properties, dict) and (
        credential_field(properties) or any(map(schema_has_credentials, properties.values()))
    ):
        return True
    variants = contract.get("anyOf", [])
    return schema_has_credentials(contract.get("items")) or (
        isinstance(variants, list) and any(map(schema_has_credentials, variants))
    )


def response_has_credentials(value):
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if credential_field(item):
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def read_contract(request, allowed):
    if request.get("method") != "GET":
        return "unsupported_method", None, ()
    status = request.get("status")
    if request.get("result") != "finished" or not isinstance(status, int) or not 200 <= status < 300:
        return "no_successful_response", None, ()
    if request.get("exact_path") is not True:
        return "path_requires_reconstruction", None, ()
    if request.get("has_request_body") is not False:
        return "request_body_present_or_unknown", None, ()
    contract = request.get("response_body")
    if not isinstance(contract, dict) or not contract.get("type"):
        return "missing_json_response_schema", None, ()
    if request.get("has_query") is True:
        keys = request.get("query_keys")
        if (not isinstance(keys, list) or not all(isinstance(key, str) for key in keys)
                or not complete_query_keys(keys) or sorted(set(keys)) != request.get("query_fields")):
            return "incomplete_query_shape", None, ()
        if any(SENSITIVE_QUERY.search(re.sub(r"[^a-z]", "", key.lower())) for key in keys):
            return "credential_like_query_parameter", None, ()
        query_keys = tuple(keys)
    elif request.get("has_query") is False:
        query_keys = ()
    else:
        return "unknown_query_shape", None, ()
    parsed = urlsplit(request["url"])
    if parsed.query or parsed.fragment or not PATH.fullmatch(parsed.path):
        return "unsupported_path", None, ()
    if SIDE_EFFECT_ROUTE.search(parsed.path) or SESSION_ROUTE.search(parsed.path):
        return "session_or_side_effect_route", None, ()
    if contract.get("properties"):
        contract = {**contract, "required": sorted(contract["properties"])}
    try:
        Draft202012Validator.check_schema(contract)
    except SchemaError:
        return "invalid_json_response_schema", None, ()
    if site_origin(request["url"]) not in allowed:
        return "service_origin_not_enabled", None, ()
    return None, contract, query_keys


def observed_reads(inventory, service_origins=(), *, audit=None, observations=None):
    browser_origin = site_origin(inventory["start"])
    allowed = {browser_origin, *(site_origin(url) for url in service_origins)}
    evidence = {
        item["url"]: item["api_evidence"] for item in inventory.get("coverage", {}).get("observed_exchanges", [])
        if item["method"] == "GET"
    }
    observed_pages = [page for page in inventory["pages"] if page.get("status") == "observed"]
    credential_routes = set()
    actions = {}
    for page in observed_pages:
        for _, request in network_observations(page):
            key = request["method"], request["url"]
            if audit is not None:
                audit.setdefault(key, Counter())["outside_compiler_observation_scope"] += 1
            if request["method"] == "GET" and schema_has_credentials(request.get("response_body")):
                credential_routes.add(request["url"])
    for page in observed_pages:
        for control, request in network_observations(page, successful_probes_only=True):
            if request.get("resource_type") not in {"XHR", "Fetch"}:
                continue
            url = request["url"]
            reason, contract, query_keys = read_contract(request, allowed)
            if not reason and url in credential_routes:
                reason = "credential_field_in_observed_response"
            if audit is not None:
                counts = audit[request["method"], url]
                counts["outside_compiler_observation_scope"] -= 1
                counts[reason or "eligible"] += 1
            if reason:
                continue
            path = urlsplit(url).path
            origin = site_origin(url)
            slug = re.sub(r"[^a-z0-9]+", "_", path.lower()).strip("_")[:38] or "root"
            identity = (url, query_keys)
            name_source = json.dumps(identity) if query_keys else url
            digest = hashlib.sha256(name_source.encode()).hexdigest()[:12]
            name = f"get_{slug}_{digest}"
            if observations is not None:
                observations.setdefault(name, []).append((page["url"], request, control))
            if existing := actions.get(identity):
                if control and not existing.control_label:
                    actions[identity] = existing.model_copy(update={"control_label": control["label"]})
                continue
            actions[identity] = ReadAction(
                name=name, origin=origin, browser_origin=browser_origin, path=path,
                status=request["status"],
                response_schema=contract, api_evidence=evidence.get(url, "unknown"),
                control_label=control["label"] if control else None, query_keys=query_keys,
            )
    return [actions[key] for key in sorted(actions)]


def audit_read_routes(inventory, service_origins=()):
    reasons = {}
    candidates = defaultdict(list)
    for action in observed_reads(inventory, service_origins, audit=reasons):
        candidates["GET", action.origin + action.path].append(action.name)
    pages = defaultdict(set)
    controls = defaultdict(set)
    for page in inventory["pages"]:
        if page.get("status") != "observed":
            continue
        for _, request in network_observations(page):
            pages[request["method"], request["url"]].add(page["url"])
        for interaction in page.get("interactions", []):
            for request in interaction["network"]:
                association = probe_association(interaction, request)
                if association:
                    controls[request["method"], request["url"]].add(
                        (page["url"], interaction["control"]["label"], association)
                    )
    comparisons = {}
    for exchange in inventory.get("coverage", {}).get("observed_exchanges", []):
        key = exchange["method"], exchange["url"]
        comparisons[key] = {
            "status": exchange["api_evidence"], "sources": exchange.get("api_sources", []),
            "operation_candidates": exchange.get("api_candidates", []),
        }
    return [
        {"method": method, "url": url, "observations": {reason: count for reason, count in counts.items() if count},
         "candidate_tools": candidates[method, url], "observed_on": sorted(pages[method, url]),
         "linked_controls": [
             {"page": page, "label": label, "association": association}
             for page, label, association in sorted(controls[method, url])
         ],
         "api_comparison": comparisons.get((method, url))}
        for (method, url), counts in sorted(reasons.items())
    ]


def query_model(action):
    fields = {}
    for index, (key, count) in enumerate(Counter(action.query_keys).items()):
        if count == 1:
            fields[f"argument_{index}"] = (QueryValue, Field(alias=key))
        else:
            fields[f"argument_{index}"] = (
                list[QueryValue], Field(alias=key, min_length=count, max_length=count),
            )
    return create_model(f"{action.name}_query", __config__=ConfigDict(extra="forbid"), **fields)


def action_contract(action):
    fields = {"query": (query_model(action), ...)} if action.query_keys else {}
    return {
        "input_schema": create_model("ReadArguments", **fields).model_json_schema(),
        "request": {"method": "GET", "url": action.origin + action.path, "query_keys": list(action.query_keys)},
        "response": {"status": action.status, "data_schema": action.response_schema},
        "preconditions": {"authenticated_browser_origin": action.browser_origin or action.origin},
    }


async def execute_read(page, action, query=None):
    values = query.model_dump(by_alias=True) if query is not None else {}
    parameters = {key: iter([value] if isinstance(value, str) else value) for key, value in values.items()}
    pairs = [(key, next(parameters[key])) for key in action.query_keys]
    payload = json.dumps(dict(origin=action.origin, browserOrigin=action.browser_origin or action.origin,
                              path=action.path, query=pairs, status=action.status, limit=BODY_LIMIT))
    try:
        result = await page.evaluate(f"({FETCH})({payload})")
    except Exception:
        raise ActionError("The browser could not complete the direct request") from None
    if isinstance(result, dict) and result.get("error") in (
        "Wrong site in the authenticated tab", "Unexpected response status or content type",
        "Expected a response body", "Response exceeded the size limit",
    ):
        raise ActionError(result["error"])
    if not isinstance(result, dict) or "data" not in result:
        raise ActionError("The direct request returned an unexpected response")
    data = result["data"]
    if response_has_credentials(data):
        raise ActionError("The response included a credential-like field")
    if not Draft202012Validator(action.response_schema).is_valid(data):
        raise ActionError("The response did not match the observed JSON contract")
    return ReadResult(data=data)


async def register_reads(server, page, actions):
    def tool(action):
        if action.query_keys:
            async def run_query(query: query_model(action)) -> ReadResult:
                return await execute_read(page, action, query)

            return run_query

        async def run() -> ReadResult:
            return await execute_read(page, action)
        return run

    registered = []
    for action in actions:
        if not action.query_keys:
            try:
                await execute_read(page, action)
            except ActionError as error:
                LOGGER.warning("HTTP action %s could not be verified: %s", action.name, error)
                continue
        coverage = {
            "route_match": "Matches a public API operation by origin, method and path.",
            "path_match": "A public API reference lists the same method and path.",
            "unmatched": "The collected public API references have no matching method and path. Feature coverage requires a separate comparison.",
            "unknown": "Public API coverage has yet to be established.",
        }[action.api_evidence]
        description = f"Read {action.path} on {action.origin}. {coverage}"
        if action.query_keys:
            description += " Supply query parameter values as strings. The live response is checked on each call."
        if action.control_label:
            description += f" Observed after interacting with the UI control {action.control_label!r}."
        server.add_tool(tool(action), name=action.name, description=description, annotations=READ_ONLY)
        registered.append(action.name)
    return registered


def main():
    parser = argparse.ArgumentParser(description="Audit HTTP read candidates in a saved inventory without sending requests.")
    parser.add_argument("inventory", type=Path)
    parser.add_argument("--service-origin", action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
    report = {
        "site": site_origin(inventory["start"]),
        "service_origins": sorted({site_origin(url) for url in args.service_origin}),
        "routes": audit_read_routes(inventory, args.service_origin),
    }
    write_atomic(args.output, (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    print(f"Audited {len(report['routes'])} routes in {args.output}.")


if __name__ == "__main__":
    main()
