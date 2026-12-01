"""Deterministic, bounded inventory of a website's reachable interface."""
import argparse
import asyncio
import hashlib
import json
import re
from collections import Counter, deque
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit, urlunsplit

from stagehand import Stagehand, local_browser

from product_graph.coverage import compare
from product_graph.documentation import (
    FileChooser, OPEN_HELP_MENU, SNAPSHOT as DOC_SNAPSHOT, crawl_features, discover_documentation,
    link_priority, link_url,
)
from product_graph.interactions import probe_control, state_controls
from product_graph.network import attached_page, capture_tab, endpoint, temporary_tab
from product_graph.sources import public_sources
from product_graph.storage import DEFAULT_DATABASE, save_inventory, site_origin, write_atomic

SNAPSHOT = """() => {
  const anchors = Array.from(document.querySelectorAll('a[href]'));
  const formProperty = (form, name) =>
    Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, name).get.call(form);
  return {
    http_status: performance.getEntriesByType('navigation')[0]?.responseStatus || null,
    links: anchors.map(a => a.getAttribute('href')),
    visible_links: anchors.filter(a => a.checkVisibility({visibilityProperty: true}) &&
      !a.closest('[hidden], [inert], [aria-hidden=true]')).map(a => a.getAttribute('href')),
    controls: Array.from(document.querySelectorAll(
      'button, [role=button], input[type=submit], [role=menuitem], [role=tab], details > summary:first-of-type'), el => ({
        label: (el.getAttribute('aria-label') || el.value || el.innerText || '').trim().slice(0, 160),
        disabled: el.matches(':disabled,[aria-disabled=true]')
    })).filter(el => el.label),
    forms: Array.from(document.forms, form => ({
      label: (Element.prototype.getAttribute.call(form, 'aria-label') || '').trim().slice(0, 160),
      method: formProperty(form, 'method').toUpperCase(),
      action: formProperty(form, 'action'),
      fields: Array.from(formProperty(form, 'elements'))
        .filter(el => el.matches('input:not([type=hidden]),select,textarea'))
        .map(el => ({
          name: el.name,
          type: el.type,
          required: el.required,
          disabled: el.matches(':disabled,[aria-disabled=true]')
        }))
    })),
    resources: performance.getEntriesByType('resource')
      .filter(e => ['fetch', 'xmlhttprequest'].includes(e.initiatorType)).map(e => e.name)
  };
}"""
SIDE_EFFECT_ROUTE = re.compile(
    r"(?:^|[/_-])(?:logout|signout|sign-out|delete|disconnect|unsubscribe|authorize|checkout|download|export)(?:$|[/_-])",
    re.I,
)


def navigation_url(base, href, origin):
    try:
        url = urlsplit(urljoin(base, href))
    except ValueError:
        return None
    path = url.path or "/"
    if (url.scheme, url.netloc) != origin or not path.startswith("/"):
        return None
    if url.query or SIDE_EFFECT_ROUTE.search(path) or "%" in path:
        return None
    return urlunsplit((url.scheme, url.netloc, path, "", ""))


def resource_key(value):
    return endpoint(value)


LOGIN_TAB = """<!doctype html><html lang="en"><meta charset="utf-8">
<title>Start discovery</title>
<p>Sign in to the site in the other tab. Return here once the application opens.</p>
<button type="button">Start discovery</button>
<script>
document.querySelector('button').addEventListener('click', event => {
  if (event.isTrusted) document.documentElement.dataset.ready = 'true';
});
</script></html>"""


def application_location(url, origin):
    location = urlsplit(url)
    query = parse_qs(location.query)
    callback_pending = "state" in query and ("code" in query or "error" in query)
    if (location.scheme in {"http", "https"} and location.hostname and not location.username
            and not callback_pending and site_origin(url) == origin):
        return urlunsplit((location.scheme, location.netloc, location.path or "/", "", ""))
    return None


async def authenticated_start(context, url, ready_selector=None, reuse_authenticated=False):
    origin = site_origin(url)
    if reuse_authenticated:
        for page in await context.pages():
            if start := application_location(await page.url(), origin):
                return page, start
        raise RuntimeError("No open tab for the specified authenticated origin.")

    control = None
    if not ready_selector:
        control = await context.new_page("data:text/html;charset=utf-8," + quote(LOGIN_TAB, safe=""))
    try:
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded")
        if control:
            print("After signing in, click Start discovery in the Start discovery tab.", flush=True)
        while True:
            start = application_location(await page.url(), origin)
            if start:
                if control and await control.evaluate("document.documentElement.dataset.ready === 'true'"):
                    return page, start
                if ready_selector and await page.evaluate(
                    f"Boolean(document.querySelector({json.dumps(ready_selector)}))"
                ):
                    return page, start
            await asyncio.sleep(0.5)
    finally:
        if control:
            await control.close()


def merge_observations(previous, current):
    merged = {**previous, **current}
    for field in ("controls", "request_urls", "links", "forms", "network", "interactions"):
        if field in current and field in previous:
            historical = Counter(json.dumps(item, sort_keys=True) for item in previous[field])
            records = list(previous[field])
            for item in current[field]:
                key = json.dumps(item, sort_keys=True)
                if historical[key]:
                    historical[key] -= 1
                else:
                    records.append(item)
            merged[field] = records
    if "interaction_candidates_seen" in current:
        merged["interaction_candidates_seen"] = max(
            previous.get("interaction_candidates_seen", 0), current["interaction_candidates_seen"],
        )
    return merged


async def inventory(start, inspect_page, limit, choose=None, *, sitemap_pages=(), resume=None, reprobe=()):
    parsed = urlsplit(start)
    origin = parsed.scheme, parsed.netloc
    seed = navigation_url(start, start, origin)
    if not seed or parsed.scheme not in {"http", "https"} or parsed.username:
        raise ValueError("Expected an HTTP(S) start page without credentials or query")
    if resume is not None and resume["start"] != seed:
        raise ValueError("The starting URL in the saved inventory differs from the requested URL.")
    prior = resume if resume is not None else {}
    pages = {}
    retry = []
    probe_completed = dict(prior.get("probe_completed", {}))
    rate_limited = list(prior.get("rate_limited", ()))
    for page in prior.get("pages", ()):
        if page["status"] == "http_error" and page.get("http_status") == 429:
            retry.append(page["url"])
            rate_limited.append({"url": page["url"], "http_status": 429})
        else:
            pages[page["url"]] = page
    revisits = deque(dict.fromkeys((*prior.get("reprobe_pending", ()), *reprobe)))
    for url in revisits:
        if navigation_url(start, url, origin) != url or pages.get(url, {}).get("status") != "observed":
            raise ValueError(f"The URL to probe must already be in the inventory ({url}).")
    reprobes = list(prior.get("reprobes", ()))
    seen = set(pages)
    queue = [*retry, *prior.get("pending", ())] if resume is not None else [seed]
    pending = deque(dict.fromkeys(
        url for url in queue if url not in seen and navigation_url(start, url, origin) == url
    ))
    seen.update(pending)
    if resume is not None:
        sitemap_pages = prior.get("sitemap_pending", ())
    sitemap = deque(dict.fromkeys(
        candidate for url in sitemap_pages
        if (candidate := navigation_url(start, url, origin)) is not None
    ))
    stop = None
    attempts = 0
    while (revisits or pending or sitemap) and attempts < limit:
        is_revisit = bool(revisits)
        if is_revisit:
            target = revisits.popleft()
        elif pending:
            target = pending.popleft()
        else:
            target = sitemap.popleft()
            if target in seen:
                continue
            seen.add(target)
        attempts += 1
        failure = None
        try:
            location, snapshot = await inspect_page(target)
        except Exception as exc:
            failure = {"status": "error", "error": type(exc).__name__}
        else:
            status = snapshot.get("http_status") or 0
            if navigation_url(location, location, origin) is None:
                failure = {"status": "redirect_outside_scope"}
            elif status >= 400:
                failure = {"status": "http_error", "http_status": status}
        if failure:
            record = {"url": target, **failure}
            if is_revisit:
                reprobes.append(record)
            if failure.get("http_status") == 429:
                (revisits if is_revisit else pending).appendleft(target)
                stop = {"url": target, "http_status": 429}
                rate_limited.append(stop)
                break
            if not is_revisit:
                pages[target] = record
            probe_completed.pop(target, None)
            continue
        links = {
            candidate
            for href in snapshot["links"]
            if (candidate := navigation_url(location, href, origin)) is not None
        }
        controls = sorted({item["label"] for item in snapshot["controls"] if not item["disabled"]})
        resources = sorted({key for url in snapshot["resources"] if (key := resource_key(url))})
        observed = {"url": target, "status": "observed",
                    "controls": controls, "request_urls": resources}
        if "interactions" in snapshot:
            interactions = []
            for probe in snapshot["interactions"]:
                revealed = {
                    candidate for href in probe.get("links", ())
                    if (candidate := navigation_url(location, href, origin)) is not None
                }
                interactions.append({**probe, "links": sorted(revealed)})
            observed["interactions"] = interactions
            observed["interaction_candidates_seen"] = snapshot.get("interaction_candidates_seen", len(interactions))
            links.update(link for probe in interactions for link in probe["links"])
        observed["links"] = sorted(links)
        if "forms" in snapshot:
            observed["forms"] = [
                {**form, "action": endpoint(form["action"])}
                for form in snapshot["forms"]
            ]
        if "network" in snapshot:
            observed["network"] = snapshot["network"]
        if is_revisit:
            reprobes.append({
                "url": target, "status": "observed",
                "interaction_candidates_seen": observed.get("interaction_candidates_seen", 0),
                "interactions_probed": len(observed.get("interactions", ())),
            })
            pages[target] = merge_observations(pages[target], observed)
        else:
            pages[target] = observed
        pending.extend(link for link in observed["links"] if link not in seen)
        seen.update(links)
        if "probe_completed" in snapshot:
            probe_completed[target] = snapshot["probe_completed"]
            revisits.appendleft(target)
            if interrupted := snapshot.get("interrupted_probe"):
                stop = {"url": target, "http_status": 429, "stage": "probe", "control": interrupted}
                rate_limited.append(stop)
            break
        probe_completed.pop(target, None)
        if choose and pending:
            # The decision layer may select a queued URL. Navigation and extraction stay in code.
            chosen = await choose(tuple(pending))
            if chosen in pending:
                pending.remove(chosen)
                pending.appendleft(chosen)
    result = {"start": seed, "pages": list(pages.values()), "pending": list(pending)}
    if revisits:
        result["reprobe_pending"] = list(revisits)
    if probe_completed:
        result["probe_completed"] = probe_completed
    if reprobes:
        result["reprobes"] = reprobes
    if "feature_decisions" in prior:
        result["feature_decisions"] = prior["feature_decisions"]
    if sitemap_pages:
        result["sitemap_pending"] = [url for url in sitemap if url not in seen]
    if stop:
        result["stopped"] = stop
    if rate_limited:
        result["rate_limited"] = rate_limited
    return result


def write_source_report(output, start, documentation, public, specs):
    report = output.with_suffix(".sources.json")
    operation_counts = {spec["url"]: len(spec.get("operations", ())) for spec in public["specifications"]}
    artifacts = {}
    for index, (url, raw) in enumerate(specs.items(), 1):
        contents = raw.encode("utf-8")
        extension = ".json" if raw.lstrip().startswith("{") else ".yaml"
        path = output.with_suffix(f".openapi-{index}{extension}")
        write_atomic(path, contents)
        artifacts[url] = {"file": path.name, "sha256": hashlib.sha256(contents).hexdigest(),
                          "operations": operation_counts[url]}
    payload = {"start": start, "documentation": documentation,
               "public_sources": public, "api_spec_files": artifacts}
    write_atomic(report, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    print(f"Source report saved to {report}.", flush=True)
    for kind, label in (("api", "API reference"), ("features", "Feature documentation")):
        documents = [item["url"] for item in documentation["documents"] if item["kind"] == kind]
        print(f"{label}: {', '.join(documents) if documents else 'not found'}.", flush=True)
    sitemap = public["sitemap"]
    print(f"OpenAPI: {len(specs)} specification(s) downloaded. "
          f"Sitemap: {len(sitemap['sitemaps'])} XML file(s) read, {len(sitemap['urls'])} URL(s), "
          f"{len(sitemap['pending'])} XML file(s) pending, {len(sitemap['errors'])} failure(s). "
          f"robots.txt: {len(sitemap.get('robots_errors', ()))} failure(s).",
          flush=True)


async def run(args):
    if args.cdp:
        try:
            browser = await local_browser.connect(cdp_url=args.cdp)
        except RuntimeError as error:
            if not getattr(args, "reuse_authenticated", False) or "A Stagehand client is already connected" not in str(error):
                raise
            origin = site_origin(args.url)
            print("Stagehand already opened Chromium. Reusing the authenticated tab over CDP.", flush=True)
            async with attached_page(args.cdp, lambda url: application_location(url, origin)) as (page, start):
                async with temporary_tab(args.cdp) as documents:
                    await collect(args, page, start, args.cdp, documents=documents)
            return
    else:
        browser = await local_browser.launch(
            executable_path=args.chromium, headless=not args.login,
            user_data_dir=args.profile, preserve_user_data_dir=args.profile is not None,
        )
    try:
        stagehand = await Stagehand.create(browser=browser)
        try:
            if args.login:
                page, start = await authenticated_start(
                    browser.context, args.url, getattr(args, "ready_selector", None),
                    getattr(args, "reuse_authenticated", False),
                )
            else:
                page, start = await browser.context.new_page(), args.url

            async with stagehand_tab(browser.context) as documents:
                await collect(args, page, start, browser.cdp_url, documents=documents)
        finally:
            await stagehand.close()
    finally:
        await (browser.disconnect() if args.cdp else browser.close())


@asynccontextmanager
async def stagehand_tab(context):
    page = await context.new_page()
    try:
        yield page
    finally:
        await page.close()


async def documentation_snapshot(page):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3
    while True:
        snapshot = await page.evaluate(f"({DOC_SNAPSHOT})()")
        if ((snapshot.get("status") or 0) >= 400 or snapshot["headings"]
                or any(item.get("in_content") for item in snapshot["links"]) or loop.time() >= deadline):
            return snapshot
        await asyncio.sleep(0.25)


async def collect(args, page, start, cdp_url, *, documents):
    async def inspect_document_tab(url):
        response = await asyncio.wait_for(documents.goto(url, wait_until="domcontentloaded"), timeout=25)
        if response is not None and response.status >= 400:
            return response.url, {"status": response.status}
        await asyncio.sleep(args.settle)
        snapshot = await documentation_snapshot(documents)
        return await documents.url(), snapshot

    if feature_report := getattr(args, "resume_feature_docs", None):
        report = json.loads(feature_report.read_bytes())
        documentation = report.get("documentation", report)
        prior = documentation["feature_crawl"]
        if not prior["roots"]:
            raise ValueError("The report contains no approved feature documentation sections.")
        sitemap_pages = ()
        sitemap_report = getattr(args, "feature_sitemap_report", None)
        if sitemap_report:
            sources = json.loads(sitemap_report.read_bytes())
            sitemap_pages = sources["public_sources"]["sitemap"]["urls"]

        def save_feature_progress(state):
            documentation["feature_crawl"] = state
            write_atomic(args.output, (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode())
            print(f"Feature documentation: {len(state['visited'])} URLs visited, "
                  f"{len(state['pending'])} pending, {len(state['errors'])} failures. {args.output}", flush=True)

        state = await crawl_features([], inspect_document_tab, documentation["documents"],
                                     args.feature_limit, resume=prior, checkpoint=save_feature_progress,
                                     retry_failed=getattr(args, "retry_feature_failures", False),
                                     sitemap_pages=sitemap_pages,
                                     recheck=getattr(args, "recheck_feature_page", ()))
        save_feature_progress(state)
        return

    inventory_start = application_location(args.url, site_origin(start)) or start
    documentation = None
    public = None
    resume_path = getattr(args, "resume_inventory", None)
    previous_inventory = json.loads(resume_path.read_bytes()) if resume_path else None
    inventory_only = getattr(args, "inventory_only", False) or resume_path is not None
    if previous_inventory is not None:
        documentation = previous_inventory.get("documentation")
        public = previous_inventory.get("public_sources")
    elif source_report := getattr(args, "source_report", None):
        report = json.loads(source_report.read_bytes())
        if site_origin(report["start"]) != site_origin(inventory_start):
            raise ValueError("The source report origin differs from the discovery origin.")
        documentation, public = report["documentation"], report["public_sources"]
    elif (decision_root := getattr(args, "decisions_dir", None)) and not inventory_only:
        first_page = True

        async def inspect_document(url):
            nonlocal first_page
            if first_page:
                first_page = False
                snapshot = await documentation_snapshot(page)
                if not any(
                    link_priority({"url": candidate, "label": item["label"]})
                    for item in snapshot["links"] if (candidate := link_url(start, item["href"]))
                ) and await page.evaluate(f"({OPEN_HELP_MENU})()"):
                    await asyncio.sleep(args.settle)
                    snapshot = await page.evaluate(f"({DOC_SNAPSHOT})()")
                return await page.url(), snapshot
            return await inspect_document_tab(url)

        async def read_spec(url):
            await asyncio.wait_for(documents.goto(url, wait_until="domcontentloaded"), timeout=25)
            return await documents.evaluate("document.body.innerText.slice(0, 5000000)")

        decision_root.mkdir(parents=True, exist_ok=True)
        choose = FileChooser(decision_root)
        documentation = await discover_documentation(
            start, inspect_document, choose, args.doc_limit, feature_limit=args.feature_limit,
        )
        roots = {args.url, start, *(document["url"] for document in documentation["documents"])}
        origins = {urljoin(url, "/") for url in roots}
        specs = {}
        public = await public_sources(
            args.openapi, [*args.sitemap, *documentation["sitemap_urls"]], args.sitemap_limit,
            roots=sorted(origins), spec_urls=documentation["spec_urls"], read_spec=read_spec,
            archive_specs=specs,
        )
        write_source_report(args.output, start, documentation, public, specs)
    if args.sources_only:
        return

    probe_budget = getattr(args, "probe_controls", 0)
    if previous_inventory and previous_inventory.get("reprobe_pending") and not probe_budget:
        raise ValueError("The inventory has pending probes. Resume with --probe-controls N.")
    probe_enabled = probe_budget > 0
    prior_probes = previous_inventory.get("probe_completed", {}) if previous_inventory else {}
    origin = urlsplit(inventory_start)

    def valid_location(url):
        return navigation_url(url, url, (origin.scheme, origin.netloc))

    async with AsyncExitStack() as stack:
        if inventory_only:
            page = documents
        network = await stack.enter_async_context(capture_tab(cdp_url, page.page_id))
        if probe_enabled:
            probe_page = await stack.enter_async_context(temporary_tab(cdp_url))
            probe_network = await stack.enter_async_context(capture_tab(cdp_url, probe_page.page_id))

        async def collect_snapshot(tab):
            return await tab.evaluate(f"({SNAPSHOT})()")

        async def inspect_page(url):
            nonlocal probe_budget
            network.begin()
            response = await asyncio.wait_for(page.goto(url, wait_until="domcontentloaded"), timeout=25)
            if response is not None and response.status >= 400:
                return response.url, {"http_status": response.status}
            requests = await network.collect(quiet=args.settle)
            snapshot = await collect_snapshot(page)
            location = await page.url()
            snapshot["network"] = requests
            if probe_enabled and (snapshot.get("http_status") or 0) < 400 and (source := valid_location(location)):
                controls = await state_controls(page)
                snapshot["interactions"] = []
                completed = list(prior_probes.get(url, ()))
                remaining = [control for control in controls
                             if {key: control[key] for key in ("index", "label", "kind")} not in completed]
                for control in remaining[:probe_budget]:
                    probe_budget -= 1
                    probe = await probe_control(
                        probe_page, probe_network, source, control, quiet=max(0.2, args.settle),
                        valid_location=valid_location, snapshot=collect_snapshot,
                    )
                    snapshot["interactions"].append(probe)
                    if probe.get("http_status") == 429:
                        snapshot.update(interrupted_probe=probe["control"], probe_completed=completed)
                        break
                    completed.append(probe["control"])
                else:
                    if url in prior_probes and len(snapshot["interactions"]) < len(remaining):
                        snapshot["probe_completed"] = completed
                snapshot["interaction_candidates_seen"] = len(controls)
            return location, snapshot

        sitemap_pages = public.get("sitemap", {}).get("urls", ()) if public else ()
        result = await inventory(
            inventory_start, inspect_page, args.limit, sitemap_pages=sitemap_pages, resume=previous_inventory,
            reprobe=getattr(args, "reprobe_page", ()),
        )
    if public is not None:
        result["public_sources"] = public
    if documentation is not None:
        result.update(documentation=documentation, coverage=compare(documentation, public, result))
    elif args.openapi or args.sitemap:
        result["public_sources"] = await public_sources(args.openapi, args.sitemap, args.sitemap_limit)
    write_atomic(args.output, (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    print(f"Saved the inventory of {len(result['pages'])} processed pages to {args.output}.")
    issues = Counter(
        f"HTTP {item['http_status']}" if item["status"] == "http_error" else item.get("error", item["status"])
        for item in (*result["pages"], *result.get("reprobes", ())) if item["status"] != "observed"
    )
    if issues:
        print("Inventory issues: " + ", ".join(f"{count} × {reason}" for reason, count in issues.items()))
    probe_issues = Counter(
        f"HTTP {probe['http_status']}" if probe["status"] == "http_error" else probe.get("error", probe["status"])
        for page in result["pages"] for probe in page.get("interactions", ())
        if probe["status"] in {"http_error", "error"}
    )
    if probe_issues:
        print("Probe failures: " + ", ".join(f"{count} × {reason}" for reason, count in probe_issues.items()))
    if result.get("stopped"):
        print("Discovery stopped after HTTP 429. The report preserves the URL and the remaining queue.")
    if pending := len(result["pending"]) + len(result.get("sitemap_pending", ())):
        print(f"{pending} pages pending in the application and sitemap queues.")
    if pending_reprobes := len(result.get("reprobe_pending", ())):
        print(f"{pending_reprobes} probes pending on previously observed pages.")
    if database := getattr(args, "database", None):
        run_id = await asyncio.to_thread(save_inventory, database, result)
        print(f"Saved the discovery run in the catalog with ID {run_id}.")
    if documentation and documentation["missing"]:
        print(f"Sources still missing: {', '.join(documentation['missing'])}. "
              "See documentation.errors in the inventory.")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--output", type=Path, default=Path("inventory.json"))
    parser.add_argument("--database", default=DEFAULT_DATABASE, help="Catalog database URL")
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--settle", type=float, default=0.5)
    parser.add_argument("--probe-controls", type=int, default=0, metavar="N",
                        help="Probe up to N recognized tabs, expanders, and filters in a separate browser tab")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--openapi", help="Public OpenAPI specification URL")
    parser.add_argument("--sitemap", action="append", default=[], help="Public sitemap URL")
    parser.add_argument("--sitemap-limit", type=int, default=50)
    parser.add_argument("--decisions-dir", type=Path, default=Path("data/decisions"),
                        help="Directory for supervising agent decision requests and replies")
    parser.add_argument("--doc-limit", type=int, default=35)
    parser.add_argument("--feature-limit", type=int, default=120,
                        help="Maximum pages to crawl automatically in approved feature documentation sections")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume-feature-docs", type=Path, metavar="REPORT",
                      help="Resume the approved documentation queue from the report and save to --output")
    parser.add_argument("--retry-feature-failures", action="store_true",
                        help="Retry browser failures and rejected destinations at the front of the resumed queue")
    parser.add_argument("--recheck-feature-page", action="append", default=[], metavar="URL",
                        help="Prioritize a URL with a recorded failure in the resumed queue")
    parser.add_argument("--feature-sitemap-report", type=Path, metavar="REPORT",
                        help="Include sitemap URLs within the approved documentation sections")
    mode.add_argument("--sources-only", action="store_true",
                      help="Collect documentation, OpenAPI, and sitemaps only")
    mode.add_argument("--inventory-only", action="store_true",
                      help="Inventory the application in a separate tab in the authenticated session")
    mode.add_argument("--resume-inventory", type=Path, metavar="INVENTORY",
                      help="Resume the queue from a saved inventory")
    parser.add_argument("--reprobe-page", action="append", default=[], metavar="URL",
                        help="Probe a previously observed URL and retain existing captures")
    parser.add_argument("--source-report", type=Path, metavar="REPORT",
                        help="Reuse documentation, OpenAPI, and sitemaps with --inventory-only")
    parser.add_argument("--login", action="store_true", default=True,
                        help="Open the required sign-in step")
    parser.add_argument("--cdp", help="Debugging endpoint of an existing local Chromium instance")
    readiness = parser.add_mutually_exclusive_group()
    readiness.add_argument("--ready-selector", help="Selector present in the application after sign-in")
    readiness.add_argument("--reuse-authenticated", action="store_true",
                           help="Reuse an authenticated tab for the specified origin")
    args = parser.parse_args()
    if min(args.limit, args.sitemap_limit, args.doc_limit, args.feature_limit) < 1:
        parser.error("page and source limits must be positive")
    if args.settle < 0 or args.probe_controls < 0:
        parser.error("--settle and --probe-controls must be nonnegative")
    if args.reuse_authenticated and not args.cdp:
        parser.error("--reuse-authenticated requires --cdp")
    if args.retry_feature_failures and not args.resume_feature_docs:
        parser.error("--retry-feature-failures requires --resume-feature-docs")
    if args.recheck_feature_page and not args.resume_feature_docs:
        parser.error("--recheck-feature-page requires --resume-feature-docs")
    if args.feature_sitemap_report and not args.resume_feature_docs:
        parser.error("--feature-sitemap-report requires --resume-feature-docs")
    if args.source_report and (not args.inventory_only or args.openapi or args.sitemap):
        parser.error("--source-report requires --inventory-only and replaces --openapi and --sitemap")
    if args.resume_inventory and (args.openapi or args.sitemap):
        parser.error("--resume-inventory reuses sources from the saved inventory")
    if args.reprobe_page and (not args.resume_inventory or not args.probe_controls):
        parser.error("--reprobe-page requires --resume-inventory and --probe-controls N")
    location = urlsplit(args.url)
    if location.scheme not in {"http", "https"} or not location.hostname or location.username:
        parser.error("provide an HTTP(S) URL without credentials")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
