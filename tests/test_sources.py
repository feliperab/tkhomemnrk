import base64
from contextlib import contextmanager
from datetime import timedelta
from email.parser import BytesParser
from email.policy import default
import json
from pathlib import Path

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from jsonschema import Draft202012Validator
from sqlalchemy import create_engine

from product_graph.catalog import CatalogGraph
from product_graph.coverage import compare, feature_sitemap_coverage
from product_graph.credentials import CredentialRef, OpenBaoCredentials
from product_graph.documentation import crawl_features
from product_graph.public_api import (
    ContractMCP, compile_operation, public_operation_selectors, register_public_operation, register_public_read,
)
from product_graph.server import load_api_operations
from product_graph.sources import api_operations, sitemap_urls
from product_graph.storage import Base, save_inventory


def test_api_methods_exclude_path_metadata():
    document = {"paths": {"/forms": {"parameters": [], "get": {"operationId": "forms"}}}}
    assert api_operations(document) == [
        {"method": "GET", "path": "/forms", "operation_id": "forms", "summary": None}
    ]


def test_coverage_links_concrete_requests_to_documented_route_templates():
    origin = "https://api.sample.test"
    page = "https://app.sample.test/contacts"
    spec = origin + "/openapi.json"
    reference = origin + "/reference"
    document = {
        "openapi": "3.0.3",
        "servers": [{"url": origin + "/v1"}],
        "paths": {
            "/contacts/{id}": {"get": {"operationId": "getContact"}},
            "/contacts/search": {"get": {"operationId": "searchContacts"}},
        },
    }
    documented = {"documents": [{"url": reference, "title": "Reference", "kind": "api",
                                 "operations": [{"method": "GET", "path": "/legacy/{id}"}]}]}
    public = {"specifications": [{"url": spec, "operations": api_operations(document, spec)}]}
    cases = [
        ("GET", origin + "/v1/contacts/123?view=summary", "route_match", spec, "/contacts/{id}"),
        ("GET", origin + "/v1/contacts/search", "route_match", spec, "/contacts/search"),
        ("GET", page + "/123", "unmatched", None, None),
        ("GET", origin + "/v1/contacts/123/history", "unmatched", None, None),
        ("POST", origin + "/v1/contacts/123", "unmatched", None, None),
        ("GET", "https://app.sample.test/legacy/abc", "path_match", reference, "/legacy/{id}"),
    ]
    inventory = {
        "documentation": documented, "public_sources": public,
        "pages": [{"url": page, "status": "observed", "controls": [], "network": [
            {"method": method, "url": url, "resource_type": "XHR"} for method, url, *_ in cases
        ]}],
    }
    inventory["coverage"] = compare(documented, public, inventory)
    graph = CatalogGraph(inventory)
    nodes, _ = graph.search("http_exchange", "", 0, len(cases))
    for exchange, (method, url, status, source, path) in zip(
        inventory["coverage"]["observed_exchanges"], cases, strict=True,
    ):
        assert exchange["api_evidence"] == status
        assert exchange["api_sources"] == ([source] if source else [])
        node = next(node for node in nodes if node.label == f"{method} {url}")
        _, links = graph.evidence(node.id)
        matches = [(link.relation, link.evidence.details["path"]) for link in links
                   if link.relation in {"matches_documented_route", "matches_documented_path"}]
        assert matches == ([(f"matches_documented_{status.removesuffix('_match')}", path)] if path else [])


def test_swagger_required_parameters_belong_to_the_enclosing_object():
    document = {"swagger": "2.0", "paths": {"/repos/{owner}": {"post": {
        "consumes": ["application/x-www-form-urlencoded"],
        "parameters": [
            {"name": "owner", "in": "path", "type": "string", "required": True},
            {"name": "name", "in": "formData", "type": "string", "required": True},
            {"name": "private", "in": "formData", "type": "boolean", "required": False},
        ],
    }}}}
    contract = api_operations(document)[0]["contract"]
    validator = Draft202012Validator(contract["input_schema"])
    body = {"media_type": "application/x-www-form-urlencoded", "value": {"name": "example"}}
    assert validator.is_valid({"path": {"owner": "alice"}, "body": body})
    assert not validator.is_valid({"path": {}, "body": body})
    assert not validator.is_valid({
        "path": {"owner": "alice"}, "body": {**body, "value": {"private": True}},
    })


@pytest.mark.asyncio
async def test_mcp_calls_documented_read_with_required_path_parameter():
    origin = "https://api.sample.test"
    document = {
        "openapi": "3.0.3",
        "servers": [{"url": origin + "/v1"}],
        "components": {"securitySchemes": {
            "Key": {"type": "apiKey", "in": "header", "name": "X-Key"},
        }},
        "security": [{"Key": []}],
        "paths": {"/folders/{folder}/lists": {
            "parameters": [{"name": "folder", "in": "path", "required": True, "schema": {"type": "string"}}],
            "get": {
                "operationId": "getFolderLists",
                "parameters": [{"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1}}],
                "responses": {"200": {"description": "OK", "content": {
                    "application/json": {"schema": {"type": "array", "items": {"type": "integer"}}},
                }}},
            },
        }},
    }
    operations = api_operations(document, origin + "/openapi.json")
    inventory = {"public_sources": {"specifications": [{"operations": operations}]}}
    requests = []

    class Store:
        @contextmanager
        def service_get(self, ref, url, *, auth_headers):
            requests.append((url, auth_headers))
            yield httpx.Response(200, json=[42])

    server = FastMCP("Folder listing")
    name = register_public_read(server, inventory, "getFolderLists", origin, Store(), None)
    async with create_connected_server_and_client_session(
        server, read_timeout_seconds=timedelta(seconds=5), raise_exceptions=True,
    ) as client:
        tool, = (await client.list_tools()).tools
        assert tool.inputSchema["required"] == ["path"]
        assert tool.inputSchema["properties"]["path"]["required"] == ["folder"]
        for args in ({}, {"path": {"folder": 12}}, {"path": {"folder": ".."}},
                     {"path": {"folder": "a/b"}}, {"path": {"folder": "%2f"}},
                     {"path": {"folder": "valid"}, "query": {"limit": 0}}):
            assert (await client.call_tool(name, args)).isError
        assert requests == []
        result = await client.call_tool(name, {"path": {"folder": "Café Q?"}, "query": {"limit": 1}})
        assert not result.isError
        assert result.structuredContent == {"data": [42]}
    assert requests == [(origin + "/v1/folders/Caf%C3%A9%20Q%3F/lists?limit=1", {"x-key"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("all_operations", [False, True])
async def test_mcp_publishes_brevo_operations(monkeypatch, tmp_path, all_operations):
    inventory_path = Path(__file__).resolve().parents[1] / "data/brevo.json"
    inventory = json.loads(inventory_path.read_bytes())
    origin = "https://api.brevo.com"
    database = f"sqlite:///{tmp_path / 'catalog.sqlite'}"
    engine = create_engine(database)
    Base.metadata.create_all(engine)
    engine.dispose()
    save_inventory(database, inventory)
    ref = CredentialRef(workspace="local", account="brevo", name="api")
    queries = {
        "/v3/categories": b"ids=first%2Cpart&ids=second%26part",
        "/v3/smtp/blockedContacts": b"senders=first%2Cpart,second%2Bpart",
    }
    visited = []
    vault_requests = []

    def handle(request):
        if request.url.host == "bao.sample.test":
            vault_requests.append(request.url.path)
            return httpx.Response(200, json={"data": {"data": {
                "origin": origin, "header": "api-key", "value": "synthetic-key",
            }}})
        assert request.url.host == "api.brevo.com"
        assert request.headers["api-key"] == "synthetic-key"
        path = request.url.path
        visited.append(path)
        if path == "/v3/contacts/folders/42":
            assert request.method == "DELETE" and request.read() == b""
            return httpx.Response(204)
        assert request.method == "GET"
        if path == "/v3/inbound/attachments/download":
            assert request.headers["accept"] == "application/octet-stream"
            return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b"\x00\xff")
        assert request.url.query == queries[path]
        assert request.headers["accept"] == "application/json"
        collection = "categories" if path == "/v3/categories" else "contacts"
        return httpx.Response(200, json={collection: [], "count": 0})

    client_class = httpx.Client
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(transport=transport, **kwargs))
    server = ContractMCP("Brevo API")
    with OpenBaoCredentials("https://bao.sample.test", "synthetic-token") as store:
        published = load_api_operations(server, database, inventory["start"], (), origin, store, ref,
                                        all_operations=all_operations)
        selectors = public_operation_selectors(inventory, origin, allow_writes=all_operations)
        names = dict(zip(selectors, published, strict=True))
        async with create_connected_server_and_client_session(
            server, read_timeout_seconds=timedelta(seconds=5), raise_exceptions=True,
        ) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert len(names) == len(tools) == (292 if all_operations else 116)
            assert sum(tool.annotations.readOnlyHint for tool in tools.values()) == 116
            assert visited == vault_requests == []
            if all_operations:
                delete = tools[names["DELETE /contacts/folders/{folderId}"]]
                assert delete.annotations.readOnlyHint is False and delete.annotations.destructiveHint is True
                invalid = await client.call_tool(delete.name, {"request": {"path": {}}})
                assert invalid.isError and visited == vault_requests == []
                result = await client.call_tool(delete.name, {"request": {"path": {"folderId": 42}}})
                assert not result.isError and result.structuredContent == {"data": None}
                assert visited.pop() == "/v3/contacts/folders/42"
            else:
                assert "api_deleteFolder" not in tools
            inputs = {
                "GET /categories": ({"query": {"ids": ["first,part", "second&part"]}}, {"categories": [], "count": 0}),
                "GET /smtp/blockedContacts": (
                    {"query": {"senders": ["first,part", "second+part"]}}, {"contacts": [], "count": 0},
                ),
                "GET /inbound/attachments/{downloadToken}": (
                    {"path": {"downloadToken": "download"}},
                    {"media_type": "application/octet-stream", "base64": "AP8="},
                ),
            }
            for selector, (arguments, expected) in inputs.items():
                result = await client.call_tool(names[selector], arguments)
                assert not result.isError and result.structuredContent == {"data": expected}
    assert visited == [*queries, "/v3/inbound/attachments/download"]


@pytest.mark.asyncio
async def test_mcp_creates_and_updates_via_documented_json_api(monkeypatch):
    origin = "https://api.sample.test"
    body_schema = {"required": True, "content": {"application/json": {
        "schema": {"$ref": "#/components/schemas/Folder"},
    }}}
    document = {
        "openapi": "3.0.3", "servers": [{"url": origin + "/v1"}], "security": [{"Key": []}],
        "components": {
            "securitySchemes": {"Key": {"type": "apiKey", "in": "header", "name": "X-Key"}},
            "schemas": {"Folder": {"type": "object", "required": ["name"], "properties": {
                "name": {"type": "string", "minLength": 1},
            }}},
        },
        "paths": {
            "/folders": {"post": {
                "operationId": "createFolder", "requestBody": body_schema,
                "responses": {"201": {"description": "Created", "content": {"application/json": {
                    "schema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}},
                }}}},
            }},
            "/folders/{identifier}": {"put": {
                "summary": "Rename a folder", "requestBody": body_schema,
                "parameters": [{"name": "identifier", "in": "path", "required": True,
                                "schema": {"oneOf": [{"type": "integer"}, {"type": "string"}]}}],
                "responses": {"204": {"description": "Updated"}},
            }},
        },
    }
    inventory = {"pages": [], "public_sources": {"specifications": [{
        "url": origin + "/openapi.json", "operations": api_operations(document, origin),
    }]}}
    selector = "PUT /folders/{identifier}"
    matches, count = CatalogGraph(inventory).search("api_operation", selector, 0, 10)
    assert count == 1 and matches[0].details["operation_selector"] == selector
    with pytest.raises(ValueError, match="found 0"):
        compile_operation(inventory, "PUT /v1/folders/{identifier}", origin, allow_writes=True)
    with pytest.raises(ValueError, match="found 0"):
        compile_operation(inventory, selector, "https://another.sample.test", allow_writes=True)
    assert compile_operation(inventory, "POST /folders", origin, allow_writes=True)[1] == "api_createFolder"
    ref = CredentialRef(workspace="local", account="sample", name="api")
    folders = {}
    writes = []

    def handle(request):
        if request.url.host == "bao.sample.test":
            assert request.url.path == f"/v1/{ref.path}"
            assert request.headers["X-Vault-Token"] == "test-token"
            return httpx.Response(200, json={"data": {"data": {
                "origin": origin, "header": "X-Key", "value": "test-key",
            }}})
        assert request.url.host == "api.sample.test"
        assert request.headers["X-Key"] == "test-key"
        assert request.headers["Content-Type"] == "application/json"
        assert "X-Vault-Token" not in request.headers
        writes.append((request.method, request.url.path))
        if request.method == "POST":
            folders[42] = request.read()
            return httpx.Response(201, json={"id": 42})
        assert request.method == "PUT" and 42 in folders
        folders[42] = request.read()
        return httpx.Response(204)

    client_class = httpx.Client
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(transport=transport, **kwargs))
    server = ContractMCP("Folders")
    with OpenBaoCredentials("https://bao.sample.test", "test-token") as store:
        create, update = [register_public_operation(server, inventory, op, origin, store, ref)
                          for op in ("createFolder", selector)]
        assert update.startswith("api-route_put_folders_identifier_") and len(update) <= 64
        async with create_connected_server_and_client_session(
            server, read_timeout_seconds=timedelta(seconds=5), raise_exceptions=True,
        ) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            created = {"request": {"body": {"media_type": "application/json", "value": {"name": "New"}}}}
            invalid = {"request": {"body": {"media_type": "application/json", "value": {"name": ""}}}}
            validator = Draft202012Validator(tools[create].inputSchema)
            assert validator.is_valid(created) and not validator.is_valid(invalid)
            assert tools[create].annotations.readOnlyHint is False
            assert (await client.call_tool(create, invalid)).isError
            assert writes == []
            result = await client.call_tool(create, created)
            assert not result.isError and result.structuredContent == {"data": {"id": 42}}
            result = await client.call_tool(update, {"request": {"path": {"identifier": 42},
                "body": {"media_type": "application/json", "value": {"name": "Renamed"}}}})
            assert not result.isError and result.structuredContent == {"data": None}
    assert writes == [("POST", "/v1/folders"), ("PUT", "/v1/folders/42")]
    assert folders == {42: b'{"name": "Renamed"}'}


@pytest.mark.asyncio
async def test_mcp_sends_the_documented_brevo_multipart_operations(monkeypatch):
    inventory_path = Path(__file__).resolve().parents[1] / "data/brevo.json"
    inventory = json.loads(inventory_path.read_text())
    origin = "https://api.brevo.com"
    options = {
        "/companies/import": {"mapping": {"link_entities": True}},
        "/crm/deals/import": {"mapping": {"link_entities": True}},
        "/crm/files": {"contactId": 42},
    }
    seen = []
    file_bytes = b"id,name\r\n42,Sample\r\n"
    ref = CredentialRef(workspace="local", account="sample", name="api")

    def handle(request):
        seen.append((request.method, request.url.path))
        if request.url.host == "bao.sample.test":
            assert request.url.path == f"/v1/{ref.path}"
            return httpx.Response(200, json={"data": {"data": {
                "origin": origin, "header": "api-key", "value": "test-key",
            }}})
        assert request.url.host == "api.brevo.com"
        assert request.headers["api-key"] == "test-key"
        assert "X-Vault-Token" not in request.headers
        message = BytesParser(policy=default).parsebytes(
            b"Content-Type: " + request.headers["content-type"].encode("ascii")
            + b"\r\nMIME-Version: 1.0\r\n\r\n" + request.read()
        )
        assert message.get_content_type() == "multipart/form-data"
        assert message.get_boundary()
        parts = {part.get_param("name", header="content-disposition"): part
                 for part in message.iter_parts()}
        file_part = parts.pop("file")
        assert file_part.get_filename() == "sample.csv"
        assert file_part.get_content_type() == "text/csv"
        assert file_part.get_payload(decode=True) == file_bytes
        path = request.url.path.removeprefix("/v3")
        assert parts.keys() == options[path].keys()
        if path == "/crm/files":
            assert parts["contactId"].get_filename() is None
            assert parts["contactId"].get_content_type() == "text/plain"
            assert parts["contactId"].get_payload(decode=True) == b"42"
            return httpx.Response(201, json={"id": "file-42"})
        assert parts["mapping"].get_filename() is None
        assert parts["mapping"].get_content_type() == "application/json"
        assert json.loads(parts["mapping"].get_payload(decode=True)) == options[path]["mapping"]
        return httpx.Response(200, json={"processId": 42})

    def arguments(file, other_parts=None):
        return {"request": {"body": {"media_type": "multipart/form-data",
                                     "value": {"file": file, **(other_parts or {})}}}}

    file = {"filename": "sample.csv", "base64": base64.b64encode(file_bytes).decode(), "content_type": "text/csv"}
    client_class = httpx.Client
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(transport=transport, **kwargs))
    server = ContractMCP("Brevo multipart")
    with OpenBaoCredentials("https://bao.sample.test", "test-token") as store:
        names = {path: register_public_operation(server, inventory, f"POST {path}", origin, store, ref)
                 for path in options}
        async with create_connected_server_and_client_session(
            server, read_timeout_seconds=timedelta(seconds=5), raise_exceptions=True,
        ) as client:
            schemas = {tool.name: Draft202012Validator(tool.inputSchema) for tool in (await client.list_tools()).tools}
            for invalid in ({"filename": "sample.csv\n"}, {"filename": "../sample.csv"},
                            {"filename": "path\\sample.csv"}, {"content_type": "text/csv\n"}, {"base64": "!"}):
                result = await client.call_tool(names["/crm/files"], arguments({**file, **invalid}))
                assert result.isError
            assert seen == []
            for path, name in names.items():
                args = arguments(file, options[path])
                assert schemas[name].is_valid(args)
                result = await client.call_tool(name, args)
                expected = {"id": "file-42"} if path == "/crm/files" else {"processId": 42}
                assert not result.isError and result.structuredContent == {"data": expected}
    assert [request for request in seen if request[0] == "POST"] == [
        ("POST", "/v3" + path) for path in options
    ]


@pytest.mark.asyncio
async def test_sitemap_expands_index_without_reopening_cycles_or_other_origins():
    responses = {
        "/root.xml": """<sitemapindex>
          <sitemap><loc>https://sample.test/child.xml</loc></sitemap>
          <sitemap><loc>https://sample.test/root.xml</loc></sitemap>
          <sitemap><loc>https://other.test/root.xml</loc></sitemap>
        </sitemapindex>""",
        "/child.xml": """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://sample.test/features</loc></url>
        </urlset>""",
    }

    def handle(request):
        assert request.url.host == "sample.test"
        return httpx.Response(200, text=responses[request.url.path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await sitemap_urls(client, ["https://sample.test/root.xml"], 3)
    assert result["urls"] == ["https://sample.test/features"]
    assert result["pending"] == []
    assert result["errors"] == []


@pytest.mark.asyncio
async def test_feature_crawl_resumes_without_reopening_previously_visited_pages():
    root = "https://sample.test/help"
    opened = []

    def snapshot(*links):
        return {"title": "Guide", "headings": ["Guide"], "links": [
            {"href": link, "label": "Guide", "in_content": True} for link in links
        ]}

    async def inspect(url):
        opened.append(url)
        if url.endswith("/error"):
            raise TimeoutError
        return url, snapshot(root + "/overview")

    documents = []
    partial = await crawl_features(
        [(root, snapshot(root + "/overview", root + "/error", root + "/second"))],
        inspect, documents, 2,
    )
    complete = await crawl_features([], inspect, documents, 1, resume=partial)

    assert opened == [root + "/overview", root + "/error", root + "/second"]
    assert complete["visited"] == sorted(opened)
    assert complete["errors"] == [{"url": root + "/error", "error": "TimeoutError"}]
    assert complete["pending"] == []
    assert [page["url"] for page in documents] == [root + "/overview", root + "/second"]

    async def recover(url):
        opened.append(url)
        return url, snapshot()

    complete["errors"].append({"url": root + "/outside", "error": "OutsideFeatureSection"})
    orphan = root + "/orphan"
    recovered = await crawl_features(
        [], recover, documents, 1, resume=complete, retry_failed=True,
        sitemap_pages=[orphan, orphan + "#heading", root + "/overview", root + "/sitemap.xml",
                       root + "-unrelated/guide", "https://other.test/help/guide"],
    )
    assert opened == [root + "/overview", root + "/error", root + "/second", root + "/error"]
    assert recovered["errors"] == [{"url": root + "/outside", "error": "OutsideFeatureSection"}]
    assert recovered["retry_history"] == [{"url": root + "/error", "error": "TimeoutError"}]
    assert recovered["sitemap_seeds"] == [orphan]
    assert recovered["pending"] == [orphan]
    sitemap = {"urls": [root + "/overview/", orphan, root + "/outside",
                        root + "/sitemap.xml", root + "-unrelated/guide", orphan]}
    audit = feature_sitemap_coverage({"documents": documents, "feature_crawl": recovered}, sitemap)
    assert audit["sections"] == [{
        "root": root, "sitemap_urls": 4, "archived_urls": 1, "unresolved_urls": [
            {"url": orphan, "status": "pending"},
            {"url": root + "/outside", "status": "failed", "last_error": recovered["errors"][0]},
            {"url": root + "/sitemap.xml", "status": "unseen"},
        ],
        "archived_with_error": [],
    }]
    assert audit["crawl_errors"] == {"OutsideFeatureSection": 1}
    prior = {**documents[0], "url": root + "/outside"}
    audit_with_prior = feature_sitemap_coverage(
        {"documents": [*documents, prior], "feature_crawl": recovered}, sitemap,
    )["sections"][0]
    assert audit_with_prior["archived_urls"] == 2
    assert audit_with_prior["archived_with_error"] == recovered["errors"]
    finished = await crawl_features([], recover, documents, 1, resume=recovered)
    assert opened[-1] == orphan
    assert finished["sitemap_seeds"] == [orphan]
    assert finished["pending"] == []

    async def missing(url):
        return url, {**snapshot(root + "/misleading-link"), "status": 404}

    gone = root + "/missing"
    checked = await crawl_features([], missing, documents, 1, resume=finished, sitemap_pages=[gone])
    assert checked["errors"][-1] == {"url": gone, "error": "DocumentHTTPError", "status": 404}
    assert checked["pending"] == []
    assert gone not in {page["url"] for page in documents}

    guide = root + "/how-to-delete-a-contact"
    action = root + "/delete"
    nested_action = root + "/delete/confirm"
    scoped = await crawl_features(
        [(root, snapshot(guide, action))], recover, documents, 0, resume=checked,
        sitemap_pages=[guide, action, nested_action, guide + "?token=value"],
    )
    assert scoped["pending"] == [guide]
    final = await crawl_features([], recover, documents, 1, resume=scoped)
    assert final["pending"] == []
    assert opened[-1] == guide
    assert documents[-1]["url"] == guide

    invalid = root + "/redirected-guide"

    async def redirected(url):
        return url + "?token=value", snapshot()

    failed = await crawl_features([], redirected, documents, 1, resume=final, sitemap_pages=[invalid])
    failure = {"url": invalid, "error": "InvalidDocumentLocation", "reason": "query"}
    assert failed["errors"][-1] == failure
    documents.append({**documents[-1], "url": invalid})
    scheduled = await crawl_features([], recover, documents, 0, resume=failed, retry_failed=True)
    assert scheduled["pending"] == [invalid]
    resolved = await crawl_features([], recover, documents, 1, resume=scheduled)
    assert resolved["errors"] == final["errors"]
    assert resolved["retry_history"][-1] == failure
    assert opened[-1] == invalid
    assert [page["url"] for page in documents].count(invalid) == 1

    async def moved(url):
        opened.append(url)
        if url == gone:
            return guide, snapshot()
        return "https://other.test/guide", snapshot()

    outside = root + "/outside"
    scheduled = await crawl_features(
        [], moved, documents, 1, resume=resolved, recheck=[gone, outside],
    )
    assert opened[-1] == gone
    assert scheduled["pending"] == [outside]
    assert scheduled["redirects"] == {gone: guide}
    assert scheduled["retry_history"][-1] == {"url": gone, "error": "DocumentHTTPError", "status": 404}
    completed = await crawl_features([], moved, documents, 1, resume=scheduled)
    assert opened[-1] == outside
    assert completed["errors"] == [{"url": outside, "error": "OutsideFeatureSection"}]
    assert completed["pending"] == []
    assert [page["url"] for page in documents].count(guide) == 1
    coverage = feature_sitemap_coverage(
        {"documents": documents, "feature_crawl": completed}, {"urls": [gone, outside]},
    )["sections"][0]
    assert coverage["archived_urls"] == 1
    assert coverage["archived_via_redirect"] == [{"url": gone, "destination": guide}]
    assert coverage["unresolved_urls"] == [
        {"url": outside, "status": "failed", "last_error": completed["errors"][0]},
    ]

    with pytest.raises(ValueError, match="failures recorded"):
        await crawl_features([], moved, documents, 1, resume=completed, recheck=[guide])
