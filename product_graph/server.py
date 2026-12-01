"""Serve discovery evidence and verified actions to MCP clients over stdio."""

import argparse
import asyncio
import json
import sys
from functools import lru_cache
from typing import Annotated
from urllib.parse import urlsplit

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from stagehand import Stagehand, local_browser

from product_graph.actions import observed_reads, register_reads
from product_graph.catalog import CatalogGraph, EvidenceLink, Node, NodeKind
from product_graph.credentials import CredentialError, CredentialRef, OpenBaoCredentials, hidden, read_token_file
from product_graph.discover import application_location
from product_graph.local_vault import ADDRESS, VAULT_DIR
from product_graph.network import attached_page
from product_graph.public_api import ContractMCP, public_operation_selectors, register_public_operation
from product_graph.storage import DEFAULT_DATABASE, DiscoveryRun, latest_run, latest_run_id, site_origin

PageSize = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0)]
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


class SearchResult(BaseModel):
    run_id: str | None
    matches: list[Node]
    total: int


class EvidenceResult(BaseModel):
    run_id: str | None
    node: Node | None
    evidence: list[EvidenceLink]


def make_server(database, service_origins=()):
    engine = create_engine(database)
    server = ContractMCP("Product Graph")
    service_origins = tuple(service_origins)

    @lru_cache(maxsize=2)
    def load_graph(run_id):
        # Discovery runs are immutable and keyed by a hash of the inventory.
        with Session(engine) as session:
            return CatalogGraph(session.get(DiscoveryRun, run_id).inventory, service_origins)

    @server.tool(annotations=READ_ONLY)
    def catalog_sites(offset: Offset = 0, limit: PageSize = 25) -> list[str]:
        """List origins that have discovery evidence."""
        with Session(engine) as session:
            return list(session.scalars(
                select(DiscoveryRun.site).distinct().order_by(DiscoveryRun.site).offset(offset).limit(limit)
            ))

    @server.tool(annotations=READ_ONLY)
    def catalog_search(
        site: str, query: str = "", kind: NodeKind | None = None, offset: Offset = 0, limit: PageSize = 25,
    ) -> SearchResult:
        """Find action candidates and sources in the latest discovery snapshot for a site."""
        with Session(engine) as session:
            run_id = latest_run_id(session, site)
        if run_id is None:
            return SearchResult(run_id=None, matches=[], total=0)
        matches, total = load_graph(run_id).search(kind, query, offset, limit)
        return SearchResult(run_id=run_id, matches=matches, total=total)

    @server.tool(annotations=READ_ONLY)
    def catalog_evidence(site: str, id: str, run_id: str | None = None) -> EvidenceResult:
        """Fetch a graph node and its source evidence from the latest or named snapshot."""
        with Session(engine) as session:
            if run_id is None:
                run_id = latest_run_id(session, site)
            else:
                run_id = session.scalar(select(DiscoveryRun.id).where(
                    DiscoveryRun.id == run_id, DiscoveryRun.site == site_origin(site),
                ))
        if run_id is None:
            return EvidenceResult(run_id=None, node=None, evidence=[])
        node, sources = load_graph(run_id).evidence(id)
        return EvidenceResult(run_id=run_id, node=node, evidence=sources)

    return server


async def serve_actions(server, database, site, cdp, service_origins=()):
    origin = site_origin(site)
    engine = create_engine(database)
    try:
        with Session(engine) as session:
            run = latest_run(session, origin)
            actions = observed_reads(run.inventory, service_origins) if run else []
    finally:
        engine.dispose()
    if not actions:
        print(f"No eligible HTTP actions in the latest discovery for {origin}.", file=sys.stderr)
        await server.run_stdio_async()
        return

    async def serve_page(page):
        published = await register_reads(server, page, actions)
        on_call = sum(bool(action.query_keys) for action in actions)
        print(f"Published {len(published)} of {len(actions)} HTTP action candidates for {origin}. "
              f"Verified {len(published) - on_call} at startup. "
              f"{on_call} parameterized actions require verification on call.", file=sys.stderr)
        await server.run_stdio_async()

    try:
        browser = await local_browser.connect(cdp_url=cdp)
    except RuntimeError as error:
        if "A Stagehand client is already connected" not in str(error):
            raise
        async with attached_page(cdp, lambda url: application_location(url, origin)) as (page, _):
            await serve_page(page)
        return
    try:
        stagehand = await Stagehand.create(browser=browser)
        try:
            for page in await browser.context.pages():
                if application_location(await page.url(), origin):
                    await serve_page(page)
                    break
            else:
                raise SystemExit(f"Open an authenticated Chromium tab for {origin} before starting MCP.")
        finally:
            await stagehand.close()
    finally:
        await browser.disconnect()


def load_api_operations(server, database, site, selectors, origin, store, ref, *, all_operations=False):
    engine = create_engine(database)
    try:
        with Session(engine) as session:
            run = latest_run(session, site)
            if run is None:
                raise ValueError(f"No discovery run is available for {site}.")
            if selectors:
                return [register_public_operation(server, run.inventory, selector, origin, store, ref)
                        for selector in selectors]
            candidates = public_operation_selectors(run.inventory, origin, allow_writes=all_operations)
            label = "operations" if all_operations else "reads"
            published = []
            for selector in candidates:
                try:
                    published.append(register_public_operation(
                        server, run.inventory, selector, origin, store, ref, allow_writes=all_operations,
                    ))
                except ValueError as error:
                    print(f"{selector}: {error}", file=sys.stderr)
            if not published:
                raise ValueError(f"No eligible {label} for {origin} ({len(candidates)} candidates).")
            print(f"Published {len(published)} of {len(candidates)} official {label} for {origin}.",
                  file=sys.stderr)
            return published
    finally:
        engine.dispose()


async def verify_public_operation(server, name, arguments):
    async with create_connected_server_and_client_session(server) as client:
        tools = await client.list_tools()
        if name not in {tool.name for tool in tools.tools}:
            raise ValueError(f"Tool {name} is unavailable.")
        result = await client.call_tool(name, arguments)
        if result.isError:
            errors = [item.text for item in result.content if item.type == "text"]
            raise ValueError(" ".join(errors) or "The MCP call failed.")
        print(f"{name}: MCP call succeeded and the response passed contract validation.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default=DEFAULT_DATABASE)
    parser.add_argument("--site", help="Origin whose discovery snapshot provides actions")
    parser.add_argument("--cdp", help="Debugging endpoint of a local authenticated Chromium")
    parser.add_argument("--service-origin", action="append", default=[],
                        help="Allow observed GETs to this additional application backend origin")
    api_selection = parser.add_mutually_exclusive_group()
    api_selection.add_argument("--api-operation", action="append", default=[], metavar="SELECTOR",
                        help="Publish an API operation by operationId or 'METHOD /path' from the specification")
    api_selection.add_argument("--api-all-reads", action="store_true",
                               help="Publish all supported reads from the specification for the selected API origin")
    api_selection.add_argument("--api-all-operations", action="store_true",
                               help="Publish all supported reads and writes for the selected API origin")
    parser.add_argument("--api-origin", help="HTTPS origin declared for the selected API operations")
    parser.add_argument("--api-credential", nargs=3, metavar=("WORKSPACE", "ACCOUNT", "NAME"),
                        help="OpenBao credential reference for the selected API operations")
    parser.add_argument("--bao-address", default=ADDRESS, help="HTTPS origin of the OpenBao server")
    parser.add_argument("--bao-ca", help="CA certificate for the OpenBao server")
    parser.add_argument("--bao-token-file", help="Read an OpenBao workload token from a local file (0400 or 0600)")
    parser.add_argument("--verify-api", metavar="JSON_ARGUMENTS",
                        help="Execute a single selected API operation with a local MCP client and exit")
    args = parser.parse_args()
    publishes_api = bool(args.api_operation or args.api_all_reads or args.api_all_operations)
    if bool(args.site) != bool(args.cdp or publishes_api):
        parser.error("--site requires --cdp or an API publication option, and vice versa")
    api_options = [bool(value) for value in (publishes_api, args.api_origin, args.api_credential)]
    if any(api_options) and not all(api_options):
        parser.error("API publication requires --api-origin and --api-credential")
    if args.bao_token_file is not None and not publishes_api:
        parser.error("--bao-token-file requires an API publication option")
    if args.verify_api is not None and (args.cdp or len(args.api_operation) != 1):
        parser.error("--verify-api requires a single --api-operation and no --cdp")
    try:
        for origin in args.service_origin:
            if origin.rstrip("/") != site_origin(origin):
                parser.error("--service-origin must be an origin without a path, query, or fragment")
    except ValueError as exc:
        parser.error(str(exc))
    if args.cdp:
        try:
            debugger = urlsplit(args.cdp)
            loopback = (debugger.scheme in {"http", "ws"} and debugger.hostname in {"127.0.0.1", "::1"}
                        and debugger.port is not None and debugger.username is None)
            site_origin(args.site)
        except ValueError as exc:
            parser.error(str(exc))
        if not loopback:
            parser.error("--cdp must use an explicit loopback IP and port")
    server = make_server(args.database, args.service_origin)

    def serve():
        if args.cdp:
            asyncio.run(serve_actions(server, args.database, args.site, args.cdp, args.service_origin))
        else:
            server.run()

    if not publishes_api:
        serve()
        return
    try:
        if args.verify_api is not None:
            arguments = json.loads(args.verify_api)
            if not isinstance(arguments, dict):
                raise ValueError("--verify-api requires a JSON object.")
        ref = CredentialRef(**dict(zip(CredentialRef.model_fields, args.api_credential, strict=True)))
        ca_file = args.bao_ca or (VAULT_DIR / "tls.pem" if args.bao_address.rstrip("/") == ADDRESS else None)
        token = read_token_file(args.bao_token_file) if args.bao_token_file else hidden("OpenBao token: ")
        with OpenBaoCredentials(args.bao_address, token, ca_file=ca_file) as store:
            names = load_api_operations(server, args.database, args.site, dict.fromkeys(args.api_operation),
                                        args.api_origin, store, ref, all_operations=args.api_all_operations)
            if args.verify_api is not None:
                asyncio.run(verify_public_operation(server, names[0], arguments))
            else:
                serve()
    except (CredentialError, ValueError, OSError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
