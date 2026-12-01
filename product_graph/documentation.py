"""Find API and product documentation by letting a model select observed links."""

import asyncio
import json
import re
from collections import deque
from pathlib import Path
from tempfile import mkdtemp
from typing import Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError


SNAPSHOT = """() => {
  const main = document.querySelector('main, [role=main], article') || document.body;
  const clean = text => (text || '').trim().replace(/\\s+/g, ' ');
  return {
    status: performance.getEntriesByType('navigation')[0]?.responseStatus || null,
    title: clean(document.title).slice(0, 200),
    headings: Array.from(main.querySelectorAll('h1, h2, h3'), el => clean(el.innerText).slice(0, 200))
      .filter(Boolean).slice(0, 80),
    text: (main.innerText || '').slice(0, 24000),
    resource_urls: performance.getEntriesByType('resource')
      .filter(entry => /openapi|swagger|api-docs|sitemap/i.test(new URL(entry.name).pathname))
      .map(entry => entry.name),
    links: Array.from(document.querySelectorAll('a[href]'), el => ({
      href: el.getAttribute('href'), label: clean(el.innerText || el.getAttribute('aria-label')).slice(0, 150),
      in_content: main.contains(el) && !el.closest('footer, [role=contentinfo]')
    })).slice(0, 1800)
  };
}"""
OPEN_HELP_MENU = r"""() => {
  const names = /^(?:(?:open|show)\s+)?(?:help|support|documentation|resources)(?:\s+(?:menu|center|centre))?$/i;
  const controls = Array.from(document.querySelectorAll(
    'button, [role=button], summary'
  )).filter(el => {
    const name = el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || '';
    return names.test(name.trim()) && el.getClientRects().length > 0 &&
      !el.closest('a,form') && !el.matches(':disabled,[aria-disabled=true],[aria-expanded=true]');
  });
  if (controls.length !== 1) return false;
  controls[0].click();
  return true;
}"""
API_HINT = re.compile(r"\b(api|developer[s]?|openapi|swagger|endpoint[s]?)\b", re.I)
DOC_HINT = re.compile(r"\b(doc[s]?|documentation|help|support|handbook|guide[s]?|feature[s]?|resources|learn|knowledge|tutorial[s]?|product[s]?)\b", re.I)
UNSAFE_LINK = re.compile(r"\b(log[-_ ]?out|sign[-_ ]?out|unsubscribe|delete|checkout|disconnect|authorize)\b", re.I)
SPEC_HINT = re.compile(r"(?:openapi|swagger)[^/]*\.(?:ya?ml|json)$|/(?:api-docs|openapi\.json)/?$", re.I)
SITEMAP_HINT = re.compile(r"/[^/]*sitemap[^/]*\.xml(?:\.gz)?$", re.I)
TEXT_URL = re.compile(r"https?://[^\s<>\x22\x27)]+", re.I)
OPERATION = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[a-zA-Z0-9_./{}:-]+)\b")
RETRYABLE_FEATURE_ERRORS = frozenset({
    "TimeoutError", "RPCError", "ProtocolError", "InvalidDocumentLocation",
})


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["api", "features", "other"]
    next: int | None = Field(ge=0)
    done: bool = False
    crawl: bool = False


class FileChooser:
    """Wait for the supervising agent to choose from the crawler's frontier."""

    def __init__(self, directory):
        self.directory = Path(mkdtemp(prefix="run-", dir=directory))
        self.sequence = 0

    async def __call__(self, current, candidates, found):
        self.sequence += 1
        request = self.directory / f"{self.sequence:04d}.request.json"
        reply = self.directory / f"{self.sequence:04d}.reply.json"
        context = {"current": current, "found": sorted(found), "links": [
            {"index": index, **link} for index, link in enumerate(candidates)
        ]}
        temporary = request.with_suffix(".tmp")
        temporary.write_text(json.dumps(context, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(request)
        print(f"Documentation decision requested in {request}. Write the reply to {reply}.", flush=True)
        while True:
            try:
                return Decision.model_validate_json(reply.read_bytes())
            except FileNotFoundError:
                await asyncio.sleep(0.25)


def link_url(base, href, *, sitemap_documents=()):
    if not href:
        return None
    try:
        candidate = urlsplit(urljoin(base, href.strip()))
    except ValueError:
        return None
    if (candidate.scheme not in {"http", "https"} or not candidate.hostname
            or candidate.username or candidate.query):
        return None
    url = urlunsplit((candidate.scheme, candidate.netloc, candidate.path or "/", "", ""))
    if UNSAFE_LINK.search(candidate.path):
        parent, _, slug = candidate.path.rstrip("/").rpartition("/")
        if url not in sitemap_documents or UNSAFE_LINK.search(parent) or UNSAFE_LINK.fullmatch(slug):
            return None
    return url


def document_location(location, *, sitemap_documents=()):
    if not location or not location.strip():
        return None, "missing"
    try:
        parsed = urlsplit(location)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None, "not_http"
    except ValueError:
        return None, "malformed"
    if parsed.username is not None or parsed.password is not None:
        return None, "credentials"
    if parsed.query:
        return None, "query"
    url = link_url(location, location, sitemap_documents=sitemap_documents)
    return (url, None) if url else (None, "link_filter")


def link_priority(link):
    url = urlsplit(link["url"])
    label = link["label"]
    return (
        5 * bool(API_HINT.search(label) or DOC_HINT.search(label))
        + 3 * bool(API_HINT.search(url.path) or DOC_HINT.search(url.path))
        + 1 * bool(API_HINT.search(url.hostname) or DOC_HINT.search(url.hostname))
    )


def link_candidates(pending, current, limit=20):
    origin = urlsplit(current).netloc
    ranked = sorted(pending.values(), key=lambda link: -link_priority(link))
    # Give a linked documentation site a slot even if the current site has a large menu.
    other_origins = {}
    for link in ranked:
        host = urlsplit(link["url"]).netloc
        if host != origin and link_priority(link):
            other_origins.setdefault(host, link)
    return list({link["url"]: link for link in [*list(other_origins.values())[:5], *ranked]}.values())[:limit]


def same_feature_section(root, url):
    section, candidate = urlsplit(root), urlsplit(url)
    prefix = section.path.rstrip("/") + "/"
    return (candidate.scheme, candidate.netloc) == (section.scheme, section.netloc) and (
        candidate.path.rstrip("/") == section.path.rstrip("/") or candidate.path.startswith(prefix)
    )


def feature_links(root, location, snapshot):
    urls = []
    for item in snapshot["links"]:
        if not item.get("in_content") or not item["label"]:
            continue
        url = link_url(location, item["href"])
        if not url or url == location or not same_feature_section(root, url):
            continue
        path = urlsplit(url).path
        if not (SPEC_HINT.search(path) or SITEMAP_HINT.search(path)):
            urls.append(url)
    return urls


async def crawl_features(sections, inspect, documents, limit, *, resume=None, checkpoint=None,
                         retry_failed=False, sitemap_pages=(), recheck=()):
    roots = list(dict.fromkeys([*(resume or {}).get("roots", ()), *(root for root, _ in sections)]))
    queue = deque((root, url) for root, snapshot in sections for url in feature_links(root, root, snapshot))
    sitemap_pages = set(sitemap_pages)
    sitemap_seeds = set((resume or {}).get("sitemap_seeds", ()))
    sitemap_documents = sitemap_pages | sitemap_seeds
    errors = list((resume or {}).get("errors", ()))
    redirects = dict((resume or {}).get("redirects", {}))
    saved_pending = set((resume or {}).get("pending", ()))
    recheck = dict.fromkeys(recheck)
    if recheck.keys() - {error["url"] for error in errors}:
        raise ValueError("Rechecks require URLs with failures recorded in the report.")
    retry = {
        error["url"] for error in errors
        if error["url"] in saved_pending or error["url"] in recheck
        or (retry_failed and error["error"] in RETRYABLE_FEATURE_ERRORS)
    }
    pending = dict.fromkeys([*recheck, *sorted(retry), *sorted(saved_pending)])
    for url in pending:
        clean = link_url(url, url, sitemap_documents=sitemap_documents)
        if clean != url:
            raise ValueError(f"Invalid URL in feature frontier: {url}")
        candidates = [root for root in roots if same_feature_section(root, url)]
        if not candidates:
            raise ValueError(f"Feature URL outside the selected sections: {url}")
        queue.append((max(candidates, key=lambda root: len(urlsplit(root).path)), url))
    known = {page["url"] for page in documents}
    visited = set((resume or {}).get("visited", ())) - retry
    retry_history = list((resume or {}).get("retry_history", ()))
    queued = {url for _, url in queue}
    for url in sorted(sitemap_pages):
        clean = link_url(url, url, sitemap_documents=sitemap_documents)
        if not clean or clean in known or clean in visited or clean in queued:
            continue
        path = urlsplit(clean).path
        if SPEC_HINT.search(path) or SITEMAP_HINT.search(path):
            continue
        candidates = [root for root in roots if same_feature_section(root, clean)]
        if candidates:
            root = max(candidates, key=lambda root: len(urlsplit(root).path))
            queue.append((root, clean))
            queued.add(clean)
            sitemap_seeds.add(clean)
    count = 0

    def state():
        result = {"roots": roots, "visited": sorted(visited), "errors": errors,
                  "pending": sorted({url for _, url in queue} - visited - (known - retry))}
        if retry_history:
            result["retry_history"] = retry_history
        if sitemap_seeds:
            result["sitemap_seeds"] = sorted(sitemap_seeds)
        if redirects:
            result["redirects"] = dict(sorted(redirects.items()))
        return result

    while queue and count < limit:
        root, target = queue.popleft()
        if target in visited or (target in known and target not in retry):
            continue
        visited.add(target)
        count += 1
        redirects.pop(target, None)
        if target in retry:
            retry_history.extend(error for error in errors if error["url"] == target)
            errors[:] = [error for error in errors if error["url"] != target]
        try:
            location, snapshot = await inspect(target)
        except Exception as exc:
            errors.append({"url": target, "error": type(exc).__name__})
        else:
            location, issue = document_location(location, sitemap_documents=sitemap_documents)
            status = snapshot.get("status") or 0
            if status >= 400:
                errors.append({"url": target, "error": "DocumentHTTPError", "status": status})
            elif not location:
                errors.append({"url": target, "error": "InvalidDocumentLocation", "reason": issue})
            elif not same_feature_section(root, location):
                errors.append({"url": target, "error": "OutsideFeatureSection"})
            else:
                if location != target:
                    redirects[target] = location
                if location not in known:
                    known.add(location)
                    document = {"url": location, "title": snapshot["title"], "kind": "features",
                                "headings": snapshot["headings"], "operations": [], "section": root}
                    if status:
                        document["status"] = status
                    documents.append(document)
                queue.extend((root, url) for url in feature_links(root, location, snapshot)
                             if url not in visited and url not in known)
        if checkpoint and count % 10 == 0:
            checkpoint(state())
    return state()


async def discover_documentation(start, inspect, choose, limit, *, feature_limit=0):
    """Explore an authenticated browser through a bounded frontier of actual page links."""
    current = {"url": start, "label": ""}
    pending = {}
    visited = set()
    found = set()
    documents = []
    errors = []
    spec_urls = set()
    sitemap_urls = set()
    calls = 0
    sections = []
    while current and len(visited) < limit:
        target = current["url"]
        visited.add(target)
        try:
            location, snapshot = await inspect(target)
        except Exception as exc:
            errors.append({"url": target, "stage": "browser", "error": type(exc).__name__})
            current = pending.pop(next(iter(pending))) if pending else None
            continue
        location, issue = document_location(location)
        status = snapshot.get("status") or 0
        if status >= 400 or not location:
            error = {"url": target, "stage": "browser", "error": "InvalidDocumentLocation"}
            if status >= 400:
                error.update(error="DocumentHTTPError", status=status)
            else:
                error["reason"] = issue
            errors.append(error)
            current = pending.pop(next(iter(pending))) if pending else None
            continue
        pending.pop(location, None)
        visited.add(location)
        items = [*snapshot["links"], *(
            {"href": href.rstrip(".,;"), "label": "", "asset_only": True}
            for href in TEXT_URL.findall(snapshot["text"])
        ), *(
            {"href": href, "asset_only": True}
            for href in snapshot.get("resource_urls", ())
        )]
        for item in items:
            url = link_url(location, item["href"])
            if not url or url in visited or url == location:
                continue
            path = urlsplit(url).path
            if SPEC_HINT.search(path):
                spec_urls.add(url)
                continue
            if SITEMAP_HINT.search(path):
                sitemap_urls.add(url)
                continue
            if item.get("asset_only"):
                continue
            link = {"url": url, "label": item["label"]}
            if link_priority(link) or urlsplit(url).netloc == urlsplit(location).netloc:
                pending.setdefault(url, link)
        candidates = link_candidates(pending, location)
        summary = {"url": location, "title": snapshot["title"], "headings": snapshot["headings"][:12],
                   "incoming_link": current["label"]}
        calls += 1
        try:
            decision = await choose(summary, candidates, found)
        except (OSError, ValidationError, ValueError, KeyError, TypeError, IndexError) as exc:
            errors.append({"url": location, "stage": "llm", "error": type(exc).__name__})
            break
        page_metadata = " ".join((location, snapshot["title"], *snapshot["headings"]))
        operations = sorted(set(OPERATION.findall(snapshot["text"])))
        kind = decision.kind
        if kind != "other" and (target != start or DOC_HINT.search(page_metadata) or operations):
            found.add(kind)
            documents.append({"url": location, "title": snapshot["title"], "kind": kind,
                              "headings": snapshot["headings"], "operations": [
                                  {"method": method, "path": path}
                                  for method, path in operations if kind == "api"
                              ]})
            if kind == "features" and decision.crawl:
                sections.append((location, snapshot))
        if decision.done:
            current = None
        elif decision.next is None:
            current = pending.pop(candidates[0]["url"]) if candidates and link_priority(candidates[0]) else None
        elif decision.next >= len(candidates):
            errors.append({"url": location, "stage": "llm", "error": "LinkIndexOutOfRange"})
            current = None
        else:
            current = pending.pop(candidates[decision.next]["url"])
    if current:
        pending[current["url"]] = current
    features = await crawl_features(sections, inspect, documents, feature_limit)
    return {"documents": documents, "feature_crawl": features, "missing": sorted({"api", "features"} - found),
            "spec_urls": sorted(spec_urls), "sitemap_urls": sorted(sitemap_urls),
            "visited": sorted(visited), "pending": sorted(pending), "errors": errors, "llm_calls": calls}
