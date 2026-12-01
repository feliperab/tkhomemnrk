"""Publish documented, origin-bound API operations from the discovery snapshot."""

import asyncio
import base64
from copy import deepcopy
import hashlib
import json
import re
from typing import Annotated
from urllib.parse import quote, urlsplit

from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import JsonValue, WithJsonSchema

from product_graph.actions import ActionError, READ_ONLY, ReadResult
from product_graph.contracts import local_target, object_schema
from product_graph.credentials import HEADER, UNSAFE_HEADERS, https_origin
from product_graph.network import BODY_LIMIT

STATIC_PATH = re.compile(r"/(?:[A-Za-z0-9_~-][A-Za-z0-9._~-]*/?)*")
PATH_PARAMETER = re.compile(r"(?<=/)\{([A-Za-z0-9_.-]+)\}(?=/|$)")
OPERATION_ID = re.compile(r"[A-Za-z0-9_.-]{1,59}")
OPERATION_ROUTE = re.compile(r"([A-Z]+) (/\S*)")
JSON_MEDIA = re.compile(r"application/(?:json|[\w.+-]+\+json)")
MULTIPART = "multipart/form-data"
OCTET_STREAM = "application/octet-stream"
PART_MEDIA = r"[A-Za-z0-9][A-Za-z0-9.+-]*/[A-Za-z0-9][A-Za-z0-9.+-]*"
UPLOAD_LIMIT = 10_000_000
DOWNLOAD_LIMIT = 10_000_000
BASE64_LIMIT = 4 * ((UPLOAD_LIMIT + 2) // 3)
SCALAR_TYPES = {"string", "number", "integer", "boolean"}
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class ContractMCP(FastMCP):
    def __init__(self, *args, **kwargs):
        self.contract_schemas = {}
        super().__init__(*args, **kwargs)

    async def list_tools(self):
        tools = await super().list_tools()
        return [tool.model_copy(update={"inputSchema": self.contract_schemas[tool.name]})
                if tool.name in self.contract_schemas else tool for tool in tools]


def encode_path_value(value):
    if not isinstance(value, str):
        value = json.dumps(value)
    if not value or value in {".", ".."} or any(
        character in "/\\%" or ord(character) < 32 or ord(character) == 127
        for character in value
    ):
        raise ActionError("A path parameter must be a single segment without separators or escape sequences.")
    return quote(value, safe="")


def scalar_parameter(schema):
    kind = schema.get("type")
    if isinstance(kind, str):
        return kind in SCALAR_TYPES
    if isinstance(kind, list):
        return bool(kind) and set(kind) <= SCALAR_TYPES
    alternatives = schema.get("oneOf") or schema.get("anyOf") or []
    return bool(alternatives) and all(scalar_parameter(option) for option in alternatives)


def query_string(values, serialization):
    def encode(value):
        return quote(value if isinstance(value, str) else json.dumps(value, allow_nan=False), safe="")

    fields = []
    try:
        for key, value in values.items():
            name = encode(key)
            if not isinstance(value, list):
                fields.append(f"{name}={encode(value)}")
                continue
            items = [encode(item) for item in value]
            if serialization[key]["explode"]:
                fields.extend(f"{name}={item}" for item in items)
            elif items:
                fields.append(f"{name}={','.join(items)}")
    except ValueError:
        raise ActionError("A query value cannot be serialized.") from None
    return "&".join(fields)


def documented_endpoints(inventory, origin):
    for spec in inventory.get("public_sources", {}).get("specifications", []):
        for operation in spec["operations"]:
            for endpoint in operation.get("endpoints", []):
                if endpoint.startswith(f"{origin}/"):
                    yield operation, endpoint


def public_operation_selectors(inventory, origin, *, allow_writes=False):
    return dict.fromkeys(
        f"{operation['method']} {operation['path']}" for operation, _ in documented_endpoints(inventory, origin)
        if allow_writes or operation["method"] == "GET"
    )


def multipart_rule(root, rule):
    seen = set()
    while isinstance(rule, dict) and "$ref" in rule:
        reference = rule["$ref"]
        if len(rule) != 1 or reference in seen:
            raise ValueError("The multipart contract requires a simple, acyclic reference.")
        seen.add(reference)
        rule = local_target(root, reference)
    if not isinstance(rule, dict):
        raise ValueError("The multipart contract requires an explicit schema for each part.")
    return rule


def multipart_schema(root, alternative):
    fields = multipart_rule(root, alternative["properties"]["value"])
    if (fields.get("type") != "object" or not fields.get("properties")
            or fields.keys() - {"type", "properties", "required", "additionalProperties",
                                "minProperties", "maxProperties", "description", "title"}
            or isinstance(fields.get("additionalProperties"), dict)):
        raise ValueError("Multipart requests require an object with named parts.")
    binary = set()
    properties = {}
    for name, raw in fields["properties"].items():
        if not name or any(ord(character) < 32 or ord(character) == 127 for character in name):
            raise ValueError("The multipart contract declares an invalid part name.")
        rule = multipart_rule(root, raw)
        if rule.get("type") == "string" and rule.get("format") == "binary":
            if rule.keys() - {"type", "format", "description", "title", "readOnly", "writeOnly"}:
                raise ValueError("The constraints for this binary part are unsupported.")
            binary.add(name)
            properties[name] = object_schema({
                "filename": {"type": "string", "minLength": 1, "maxLength": 255,
                             "pattern": r'^[^/\\\x00-\x1f\x7f"]+(?![\s\S])'},
                "base64": {"type": "string", "contentEncoding": "base64", "maxLength": BASE64_LIMIT},
                "content_type": {"type": "string", "maxLength": 127,
                                 "pattern": rf"^{PART_MEDIA}(?![\s\S])"},
            }, {"filename", "base64"})
            if "description" in rule:
                properties[name]["description"] = rule["description"]
        elif rule.get("type") == "object" or scalar_parameter(rule):
            properties[name] = raw
        else:
            raise ValueError("The multipart contract requires an unsupported part type.")
    return {**fields, "properties": properties, "additionalProperties": False,
            "minProperties": max(1, fields.get("minProperties", 0))}, binary


def multipart_files(values, binary):
    parts = []
    upload_bytes = 0
    for name, value in values.items():
        if name in binary:
            try:
                data = base64.b64decode(value["base64"], validate=True)
            except ValueError:
                raise ActionError("The file must contain valid base64.") from None
            filename = value["filename"]
            media = value.get("content_type", "application/octet-stream")
        else:
            filename = None
            media = "application/json" if isinstance(value, dict) else "text/plain"
            try:
                text = value if isinstance(value, str) else json.dumps(value, allow_nan=False)
                data = text.encode("utf-8")
            except (ValueError, RecursionError):
                raise ActionError("The multipart part contains an invalid value.") from None
        upload_bytes += len(data)
        if upload_bytes > UPLOAD_LIMIT:
            raise ActionError("The multipart parts exceed the 10 MB limit.")
        parts.append((name, (filename, data, media)))
    return parts


def compile_operation(inventory, selector, origin, *, allow_writes=False):
    route = OPERATION_ROUTE.fullmatch(selector) if isinstance(selector, str) else None
    if route is None and (not isinstance(selector, str) or not OPERATION_ID.fullmatch(selector)):
        raise ValueError("Provide an operationId or a selector in the form 'METHOD /path'.")
    if https_origin(origin) != origin:
        raise ValueError("The API origin must contain only the HTTPS scheme, a host, and an optional port.")
    documented = list(documented_endpoints(inventory, origin))
    if route is None:
        matches = [item for item in documented if item[0].get("operation_id") == selector]
    else:
        matches = [item for item in documented if (item[0]["method"], item[0]["path"]) == route.groups()]
    if len(matches) != 1:
        raise ValueError(f"Expected one documented {selector} operation for {origin}, found {len(matches)}.")
    operation, endpoint = matches[0]
    parsed = urlsplit(endpoint)
    method = operation["method"]
    if method != "GET" and (not allow_writes or method not in WRITE_METHODS):
        raise ValueError(f"The HTTP method {method} is unsupported for published operations.")
    if (parsed.query or parsed.fragment
            or https_origin(endpoint) != origin
            or not STATIC_PATH.fullmatch(PATH_PARAMETER.sub("parameter", parsed.path))):
        raise ValueError("Published operations require path parameters to occupy entire segments.")
    contract = operation.get("contract")
    if not contract:
        raise ValueError("The operation contract is missing.")
    schema = deepcopy(contract["input_schema"])
    groups = schema["properties"]
    allowed_groups = {"path", "query"} if method == "GET" else {"path", "query", "body"}
    if groups.keys() - allowed_groups:
        raise ValueError("The contract requires unsupported parameter serialization.")
    multipart_binary = set()
    if "body" in groups:
        alternatives = []
        for alternative in groups["body"]["oneOf"]:
            media = alternative["properties"]["media_type"]["enum"][0]
            if media == MULTIPART and not contract["serialization"].get("body", {}).get(media):
                try:
                    value_schema, multipart_binary = multipart_schema(schema, alternative)
                except ValueError:
                    if len(groups["body"]["oneOf"]) == 1:
                        raise
                    continue
                alternative["properties"]["value"] = value_schema
                alternatives.append(alternative)
            elif JSON_MEDIA.fullmatch(media):
                alternatives.append(alternative)
        if not alternatives:
            raise ValueError("Published operations require a JSON or multipart body with supported serialization.")
        groups["body"]["oneOf"] = alternatives
    path_schema = groups.get("path", {})
    path_properties = path_schema.get("properties", {})
    placeholders = set(PATH_PARAMETER.findall(parsed.path))
    if (placeholders != path_properties.keys() or placeholders != set(path_schema.get("required", []))
            or bool(placeholders) != ("path" in schema.get("required", []))):
        raise ValueError("The required parameters do not match the operation path.")
    for key, rule in path_properties.items():
        serialization = contract["serialization"]["path"][key]
        if (not scalar_parameter(rule) or serialization.get("style") != "simple"
                or serialization.get("allowReserved")):
            raise ValueError("The path requires unsupported serialization.")
    query_schema = groups.get("query", {"type": "object", "additionalProperties": False})
    for key, rule in query_schema.get("properties", {}).items():
        serialization = contract["serialization"]["query"][key]
        array = (rule.get("type") == "array" and isinstance(rule.get("items"), dict)
                 and scalar_parameter(rule["items"]) and isinstance(serialization.get("explode"), bool))
        if (not (scalar_parameter(rule) or array) or serialization.get("style") != "form"
                or serialization.get("allowReserved")):
            raise ValueError("The query requires unsupported serialization.")

    headers = set()
    for alternative in contract["security"]:
        if len(alternative) != 1:
            continue
        scheme = contract["security_schemes"].get(next(iter(alternative)), {})
        name = scheme.get("name", "")
        if (scheme.get("type") == "apiKey" and scheme.get("in") == "header" and HEADER.fullmatch(name)
                and name.lower() not in UNSAFE_HEADERS | {"accept", "content-type"}):
            headers.add(name.lower())
    if not headers:
        raise ValueError("The operation must declare a header API key authentication option.")

    responses = {}
    for status, response in contract["responses"].items():
        if not re.fullmatch(r"2[0-9]{2}|2XX", status):
            continue
        content = response.get("content", {})
        responses[status] = {media: Draft202012Validator(response_schema)
                             for media, response_schema in content.items() if JSON_MEDIA.fullmatch(media)}
        binary = content.get(OCTET_STREAM, {})
        if (method == "GET" and binary.get("type") == "string" and binary.get("format") == "binary"
                and not binary.keys() - {"$schema", "type", "format", "description", "title"}):
            responses[status][OCTET_STREAM] = None
        if not content and method != "GET":
            responses[status][None] = None
    if not any(responses.values()):
        raise ValueError("The contract must declare a supported success response.")
    operation_id = operation.get("operation_id")
    if operation_id and OPERATION_ID.fullmatch(operation_id) and sum(
        item.get("operation_id") == operation_id for item, _ in documented
    ) == 1:
        name = f"api_{operation_id}"
    else:
        path = operation["path"]
        slug = re.sub(r"[^A-Za-z0-9]+", "_", path).strip("_").lower()[:32].rstrip("_") or "root"
        digest = hashlib.sha256(f"{method} {endpoint}".encode()).hexdigest()[:12]
        name = f"api-route_{method.lower()}_{slug}_{digest}"
    return operation, name, parsed.path, schema, query_schema, headers, responses, multipart_binary


def register_public_read(server, inventory, selector, origin, store, ref):
    return register_public_operation(server, inventory, selector, origin, store, ref, allow_writes=False)


def register_public_operation(server, inventory, selector, origin, store, ref, *, allow_writes=True):
    operation, name, path_template, schema, query_schema, headers, responses, multipart_binary = compile_operation(
        inventory, selector, origin, allow_writes=allow_writes,
    )
    method = operation["method"]
    serialization = operation["contract"]["serialization"].get("query", {})
    accepted_media = {media for variants in responses.values() for media in variants if media}
    validate = Draft202012Validator(schema)
    Path = Annotated[dict[str, JsonValue], WithJsonSchema(schema["properties"].get("path", {}))]
    Query = Annotated[dict[str, JsonValue], WithJsonSchema(query_schema)]

    def perform(arguments):
        error = next(validate.iter_errors(arguments), None)
        if error:
            raise ActionError(f"The arguments violate the API contract ({error.validator}).")
        path = PATH_PARAMETER.sub(lambda match: encode_path_value(arguments["path"][match[1]]), path_template)
        encoded_query = query_string(arguments.get("query", {}), serialization)
        url = origin + path + (f"?{encoded_query}" if encoded_query else "")
        options = {"auth_headers": headers}
        if method == "GET":
            if OCTET_STREAM in accepted_media:
                options["accept"] = ", ".join(sorted(accepted_media))
            request = store.service_get(ref, url, **options)
        else:
            if "body" in arguments:
                supplied = arguments["body"]
                if supplied["media_type"] == MULTIPART:
                    options["files"] = multipart_files(supplied["value"], multipart_binary)
                else:
                    try:
                        content = json.dumps(supplied["value"], allow_nan=False).encode("utf-8")
                    except (ValueError, RecursionError):
                        raise ActionError("The request body is invalid JSON.") from None
                    options.update(content=content, media_type=supplied["media_type"])
            request = store.service_request(ref, method, url, **options)
        with request as response:
            status = response.status_code
            mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            variants = responses.get(str(status), responses.get("2XX", {})) if 200 <= status < 300 else {}
            if mime not in variants and None not in variants:
                raise ActionError(f"The response violates the API contract (HTTP {status} or unexpected content type).")
            limit = DOWNLOAD_LIMIT if mime == OCTET_STREAM else BODY_LIMIT
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=16 * 1024):
                body.extend(chunk)
                if len(body) > limit:
                    raise ActionError("The API response exceeded the size limit.")
        if None in variants:
            if body:
                raise ActionError("The API returned a response body that the contract does not declare.")
            return ReadResult(data=None)
        if variants[mime] is None:
            return ReadResult(data={"media_type": mime, "base64": base64.b64encode(body).decode("ascii")})
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            raise ActionError("The API response is invalid JSON.") from None
        if not variants[mime].is_valid(data):
            raise ActionError("The API response JSON does not match the documented contract.")
        return ReadResult(data=data)

    async def run(query: Query = {}) -> ReadResult:
        return await asyncio.to_thread(perform, {"query": query} if query else {})

    async def run_required(query: Query) -> ReadResult:
        return await asyncio.to_thread(perform, {"query": query})

    async def run_with_path(path: Path, query: Query = {}) -> ReadResult:
        arguments = {"path": path, "query": query} if query else {"path": path}
        return await asyncio.to_thread(perform, arguments)

    async def run_with_required_path_and_query(path: Path, query: Query) -> ReadResult:
        return await asyncio.to_thread(perform, {"path": path, "query": query})

    async def run_write(request: dict[str, JsonValue]) -> ReadResult:
        return await asyncio.to_thread(perform, request)

    required = schema.get("required", [])
    annotations = READ_ONLY
    if method != "GET":
        handler = run_write
        annotations = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
        # Keep local references rooted at the MCP input document, outside Pydantic's model schema.
        published = {key: value for key, value in schema.items() if key not in {"$defs", "$schema"}}
        server.contract_schemas[name] = {
            "type": "object", "properties": {"request": published},
            "required": ["request"], "additionalProperties": False,
            "$defs": schema.get("$defs", {}),
        }
    elif "path" in required:
        handler = run_with_required_path_and_query if "query" in required else run_with_path
    else:
        handler = run_required if "query" in required else run
    server.add_tool(
        handler,
        name=name,
        description=operation.get("summary") or f"{operation['method']} {operation['path']}",
        annotations=annotations,
    )
    return name
