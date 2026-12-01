"""Rank possible connections between the collected feature and action descriptions."""

import math
import re
import unicodedata
from collections import Counter, defaultdict
from urllib.parse import urlsplit

STOP_WORDS = frozenset(
    "a an and are at be by can first for from how in is it new of on or step the to use using with your".split()
)
CANDIDATE_LIMIT = 5
ROUTE_GENERIC = frozenset("""
    api backend client create delete edit get index internal list listing load public remove
    search service update view
""".split())
ROUTE_GENERIC_TAIL = frozenset({"config", "configuration", "setting"})


def singular(word):
    if len(word) > 4 and word.isascii():
        if word.endswith("ies"):
            return word[:-3] + "y"
        if word.endswith("s") and not word.endswith(("is", "ss", "us")):
            return word[:-1]
    return word


def words(value):
    separate = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", value or "")
    normalized = unicodedata.normalize("NFKD", separate.casefold())
    normalized = "".join(character for character in normalized if not unicodedata.combining(character))
    return frozenset(singular(word) for word in re.findall(r"[^\W_]+", normalized)
                     if len(word) > 1 and not word.isdecimal() and word not in STOP_WORDS)


def title_text(value):
    return re.split(r"\s+(?:[|–—])\s+", value, maxsplit=1)[0]


def sitemap_key(url):
    location = urlsplit(url)
    return location.scheme, location.netloc.lower(), location.path.rstrip("/"), location.query


class CandidateIndex:
    def __init__(self, entries):
        self.entries = entries
        self.labels = [tuple((label, words(label)) for label in labels if label)
                       for _, labels in entries]
        self.postings = defaultdict(set)
        for position, labels in enumerate(self.labels):
            for word in frozenset().union(*(terms for _, terms in labels)):
                self.postings[word].add(position)
        self.weights = {word: math.log1p(len(entries) / len(positions))
                        for word, positions in self.postings.items()}

    def match(self, title, headings, *, allow_single_title=False):
        scores = {}
        queries = [(True, *title), *((False, *heading) for heading in headings)]
        for is_title, query_text, query in queries:
            positions = set().union(*(self.postings.get(word, ()) for word in query))
            for position in positions:
                for label_text, label in self.labels[position]:
                    overlap = query & label
                    exact = label == query
                    if len(overlap) < 2 and not (exact and is_title and allow_single_title):
                        continue
                    if (3 * len(overlap) < 2 * min(len(label), len(query))
                            or 2 * len(overlap) < max(len(label), len(query))):
                        continue
                    matched = tuple(sorted(overlap))
                    weight = sum(self.weights[word] for word in matched)
                    score = (1 if is_title else 0.75) * weight * (2 * len(overlap) / (len(label) + len(query)))
                    evidence = (exact and is_title, score, exact, is_title, matched, query_text, label_text)
                    if position not in scores or evidence > scores[position]:
                        scores[position] = evidence
        ranked = sorted(scores, key=lambda position: (scores[position], -position), reverse=True)
        return [
            {**self.entries[position][0], "matched_terms": list(scores[position][4]),
             "document_field": "title" if scores[position][3] else "heading",
             "document_text": scores[position][5], "candidate_text": scores[position][6],
             "exact_terms": scores[position][2], "score": round(scores[position][1], 3)}
            for position in ranked[:CANDIDATE_LIMIT]
        ]


def resource_segments(path):
    return [
        segment for segment in path.strip("/").split("/")
        if segment and not segment.startswith("{") and not re.fullmatch(r"v\d+", segment, re.I)
        and segment.casefold() not in ROUTE_GENERIC
    ]


class ExchangeOperationIndex:
    def __init__(self, operations):
        by_method = defaultdict(list)
        for (source, method, path), operation in sorted(operations.items()):
            segments = resource_segments(path)
            route_labels = () if path.rstrip("/").endswith("}") else (" ".join(segments), *segments[-1:])
            by_method[method].append((
                {"source": source, "method": method, "path": path},
                (operation.get("summary"), operation.get("operation_id"), *route_labels),
            ))
        self.by_method = {method: CandidateIndex(entries) for method, entries in by_method.items()}

    def match(self, method, url):
        index = self.by_method.get(method)
        segments = resource_segments(urlsplit(url).path)
        if index is None or not segments:
            return []
        tail = segments[-1]
        tail_terms = words(tail)
        context = " ".join(segments)
        return index.match(
            (tail, tail_terms), [(context, words(context))],
            allow_single_title=len(tail) >= 5 and not tail_terms <= ROUTE_GENERIC_TAIL,
        )


def feature_evidence(documents, operation_sources, pages, sitemap_urls):
    control_pages = defaultdict(set)
    for page in pages:
        if page["status"] == "observed":
            for label in page["controls"]:
                control_pages[label].add(page["url"])
    controls = CandidateIndex([
        ({"label": label, "pages": sorted(urls)}, (label,))
        for label, urls in sorted(control_pages.items())
    ])
    operations = CandidateIndex([
        ({"source": source, "method": method, "path": path},
         (operation.get("operation_id"), operation.get("summary")))
        for (source, method, path), operation in sorted(operation_sources.items())
    ])
    sitemap = {sitemap_key(url) for url in sitemap_urls}
    features = {document["url"]: document for document in documents
                if document["kind"] == "features" and (document["title"] or document["headings"])}
    headings = {url: {words(heading): heading for heading in document["headings"]}
                for url, document in features.items()}
    heading_counts = Counter(heading for sections in headings.values() for heading in sections)
    repeated_limit = max(3, len(features) // 8)
    result = []
    for url, document in features.items():
        title = title_text(document["title"])
        title_terms = words(title)
        sections = [(text, terms) for terms, text in headings[url].items()
                    if terms != title_terms and heading_counts[terms] < repeated_limit]
        result.append({
            "url": url, "title": document["title"], "sitemap_listed": sitemap_key(url) in sitemap,
            "ui_candidates": controls.match((title, title_terms), sections, allow_single_title=True),
            "api_candidates": operations.match((title, title_terms), sections),
        })
    return result
