"""Read public OpenAPI operations and recursively expand public XML sitemaps."""
import asyncio
import re
from collections import deque
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import httpx
import yaml
from jsonschema.exceptions import SchemaError

from product_graph.contracts import UnsupportedContract, operation_contract
from product_graph.storage import site_origin

METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
SERVER_VARIABLE = re.compile(r"\{([^{}]+)\}")


def server_bases(document, definition, operation, source):
    if document.get("swagger") == "2.0":
        location = urlsplit(source)
        host = document.get("host", location.netloc)
        base = document.get("basePath", "/")
        schemes = operation.get("schemes", document.get("schemes", [location.scheme]))
        return [f"{scheme}://{host}{base}" for scheme in schemes]

    servers = operation.get("servers", definition.get("servers", document.get("servers")))
    bases = []
    for server in servers or [{"url": "/"}]:
        variables = server.get("variables", {})
        url = SERVER_VARIABLE.sub(lambda match: variables.get(match[1], {}).get("default", match[0]), server["url"])
        if not SERVER_VARIABLE.search(url):
            bases.append(urljoin(source, url))
    return bases


def api_operations(document, source=None):
    operations = []
    for path, definitions in sorted(document["paths"].items()):
        for method, operation in sorted(definitions.items()):
            if method not in METHODS:
                continue
            item = {"method": method.upper(), "path": path,
                    "operation_id": operation.get("operationId"), "summary": operation.get("summary")}
            if str(document.get("openapi", "")).startswith(("3.0.", "3.1.")) or document.get("swagger") == "2.0":
                try:
                    item["contract"] = operation_contract(document, definitions, operation)
                except UnsupportedContract as exc:
                    item["contract_error"] = str(exc)
                except (AttributeError, KeyError, SchemaError, TypeError, ValueError, RecursionError) as exc:
                    item["contract_error"] = type(exc).__name__
            if source and (document.get("openapi") or document.get("swagger") == "2.0"):
                endpoints = set()
                for base in server_bases(document, definitions, operation, source):
                    try:
                        location = urlsplit(base)
                        origin = site_origin(base)
                    except ValueError:
                        continue
                    if not (location.query or location.fragment):
                        endpoints.add(f"{origin}{location.path.rstrip('/')}{path}")
                item["endpoints"] = sorted(endpoints)
            operations.append(item)
    return operations


async def sitemap_urls(client, seeds, limit):
    queue = deque(seeds)
    seen = set()
    parsed = set()
    pages = set()
    errors = []
    while queue and len(seen) < limit:
        source = queue.popleft()
        if source in seen:
            continue
        seen.add(source)
        try:
            response = await client.get(source)
            response.raise_for_status()
            root = ElementTree.fromstring(response.content)
        except (httpx.HTTPError, ElementTree.ParseError) as exc:
            error = {"url": source, "error": type(exc).__name__}
            if isinstance(exc, httpx.HTTPStatusError):
                error["status"] = exc.response.status_code
            errors.append(error)
            continue
        if root.tag.rsplit("}", 1)[-1] == "sitemapindex":
            parsed.add(source)
            for entry in root.findall("./{*}sitemap/{*}loc"):
                url = (entry.text or "").strip()
                if same_origin(source, url) and url not in seen:
                    queue.append(url)
        elif root.tag.rsplit("}", 1)[-1] == "urlset":
            parsed.add(source)
            pages.update((entry.text or "").strip() for entry in root.findall("./{*}url/{*}loc") if entry.text)
        else:
            errors.append({"url": source, "error": "UnsupportedSitemapRoot"})
    return {"attempted": sorted(seen), "sitemaps": sorted(parsed), "urls": sorted(pages), "errors": errors,
            "pending": sorted(set(queue) - seen)}


def same_origin(source, destination):
    base = urlsplit(source)
    try:
        target = urlsplit(destination)
    except ValueError:
        return False
    return (base.scheme, base.netloc) == (target.scheme, target.netloc)


async def public_sources(openapi, sitemaps, limit, *, roots=(), spec_urls=(), read_spec=None,
                         archive_specs=None):
    async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as client:
        async def root_maps(root):
            location = urljoin(root, "/robots.txt")
            urls = {urljoin(root, "/sitemap.xml")}
            try:
                response = await client.get(location)
                response.raise_for_status()
                for line in response.text.splitlines():
                    key, _, value = line.partition(":")
                    candidate = value.strip()
                    if key.lower() == "sitemap" and same_origin(location, candidate):
                        urls.add(candidate)
            except httpx.HTTPError as exc:
                error = {"url": location, "error": type(exc).__name__}
                if isinstance(exc, httpx.HTTPStatusError):
                    error["status"] = exc.response.status_code
                return urls, error
            return urls, None

        async def load_api():
            sources = []
            for url in dict.fromkeys(([openapi] if openapi else []) + list(spec_urls)):
                try:
                    response = await client.get(url)
                    response.raise_for_status()
                    contents = response.text
                    operations = api_operations(yaml.safe_load(contents), str(response.url))
                except (httpx.HTTPError, yaml.YAMLError, TypeError, AttributeError, KeyError) as exc:
                    if read_spec:
                        try:
                            contents = await read_spec(url)
                            operations = api_operations(yaml.safe_load(contents), url)
                        except Exception as browser_error:
                            sources.append({"url": url, "error": type(browser_error).__name__})
                            continue
                    else:
                        sources.append({"url": url, "error": type(exc).__name__})
                        continue
                if archive_specs is not None:
                    archive_specs[url] = contents
                sources.append({"url": url, "operations": operations})
            return sources

        async def load_maps():
            root_results = await asyncio.gather(*(root_maps(root) for root in roots))
            fallback_urls = set().union(*(urls for urls, _ in root_results))
            seeds = dict.fromkeys([*sitemaps, *sorted(fallback_urls)])
            result = await sitemap_urls(client, seeds, limit)
            result["robots_errors"] = [error for _, error in root_results if error is not None]
            return result

        specs, sitemap = await asyncio.gather(load_api(), load_maps())
        api = next((spec for spec in specs if "operations" in spec), specs[0] if specs else None)
        return {"openapi": api, "specifications": specs, "sitemap": sitemap}
