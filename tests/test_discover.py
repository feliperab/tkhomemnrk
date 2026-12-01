import pytest

from product_graph.discover import inventory


@pytest.mark.asyncio
async def test_crawl_preserves_frontier_and_excludes_unrelated_routes():
    async def inspect(url):
        if url.endswith("/b"):
            return url, {"http_status": 429}
        if url.endswith("/a"):
            return url, {"http_status": 404, "links": ["/error-page-link"]}
        return url, {
            "links": ["/b", "/a#menu", "/a", "/logout", "/token?secret=1", "https://other.test/"],
            "controls": [{"label": "Save", "disabled": False}, {"label": "Publish", "disabled": True}],
            "resources": ["https://sample.test/api/items?token=secret"],
        }

    result = await inventory("https://sample.test/", inspect, 3)
    assert [page["url"] for page in result["pages"]] == [
        "https://sample.test/", "https://sample.test/a"
    ]
    assert result["pending"] == ["https://sample.test/b"]
    assert result["stopped"] == {"url": "https://sample.test/b", "http_status": 429}
    assert result["pages"][1]["status"] == "http_error"
    assert result["pages"][1]["http_status"] == 404
    assert result["pages"][0]["controls"] == ["Save"]
    assert result["pages"][0]["request_urls"] == ["https://sample.test/api/items"]

    async def inspect_after_limit(url):
        assert url == "https://sample.test/b"
        return url, {"links": ["/", "/a", "/c"], "controls": [], "resources": []}

    resumed = await inventory("https://sample.test/", inspect_after_limit, 1, resume=result)
    assert resumed["pages"][:2] == result["pages"]
    assert resumed["pages"][2]["url"] == "https://sample.test/b"
    assert resumed["pages"][2]["status"] == "observed"
    assert resumed["pending"] == ["https://sample.test/c"]
    assert resumed["rate_limited"] == [result["stopped"]]
    assert "stopped" not in resumed


@pytest.mark.asyncio
async def test_decision_layer_can_only_prioritize_existing_links():
    async def inspect(url):
        return url, {"links": ["/a", "/b"], "controls": [], "resources": []}

    async def choose(queue):
        return queue[-1]

    result = await inventory("https://sample.test/", inspect, 2, choose)
    assert result["pages"][1]["url"] == "https://sample.test/b"


@pytest.mark.asyncio
async def test_reprobe_preserves_evidence_across_rate_limit():
    url = "https://sample.test/"
    previous = {
        "start": url, "pending": [], "feature_decisions": [{"id": "reviewed"}],
        "pages": [{
            "url": url, "status": "observed", "controls": ["Original"],
            "request_urls": [], "links": [], "network": [{"url": "/old"}, {"url": "/old"}],
        }],
    }

    async def rate_limited(target):
        return target, {"http_status": 429}

    paused = await inventory(url, rate_limited, 1, resume=previous, reprobe=[url])
    assert paused["pages"] == previous["pages"]
    assert paused["pending"] == []
    assert paused["reprobe_pending"] == [url]
    assert paused["reprobes"] == [{"url": url, "status": "http_error", "http_status": 429}]

    async def inspect(target):
        return target, {
            "links": ["/new"], "controls": [{"label": "New", "disabled": False}],
            "resources": [], "network": [{"url": "/old"}, {"url": "/new"}],
            "interactions": [{"links": ["/also-new"]}],
        }

    resumed = await inventory(url, inspect, 1, resume=paused)
    assert resumed["feature_decisions"] == previous["feature_decisions"]
    assert resumed["pages"][0]["network"] == [{"url": "/old"}, {"url": "/old"}, {"url": "/new"}]
    assert resumed["pages"][0]["controls"] == ["Original", "New"]
    assert set(resumed["pending"]) == {url + "new", url + "also-new"}
    assert "reprobe_pending" not in resumed
    assert resumed["reprobes"][-1]["interactions_probed"] == 1
