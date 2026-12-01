import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from stagehand import local_browser

from product_graph.actions import audit_read_routes, observed_reads, register_reads
from product_graph.catalog import CatalogGraph
from product_graph.discover import collect, run
from product_graph.network import NetworkCapture, temporary_tab


@pytest.mark.asyncio
async def test_stagehand_inventory_captures_json_exchange_without_values(tmp_path):
    chromium = shutil.which("chromium")
    if not chromium:
        pytest.fail("Chromium integration requires the chromium executable on PATH")
    posted_paths = []
    probe_requests = []
    limit_probe = True

    class App(BaseHTTPRequestHandler):
        def do_GET(self):
            request = urlsplit(self.path)
            if request.path == "/redirect-limited":
                self.send_response(302)
                self.send_header("Location", "/limited")
                self.end_headers()
                return
            if request.path == "/limited":
                self.send(429, "text/html", b"<p>Rate limited</p>")
                return
            if request.path == "/with-subframe":
                self.send(200, "text/html", b'<iframe src="/missing"></iframe>')
                return
            if request.path == "/probe-limits":
                self.send(200, "text/html", b"""
                    <details><summary>First</summary><p>First panel</p></details>
                    <details><summary>Second</summary><p>Second panel</p></details>
                    <details><summary>Third</summary><p>Third panel</p></details>
                    <script>
                      document.querySelectorAll('details').forEach(details => {
                        details.addEventListener('toggle', () => {
                          if (details.open) fetch('/api/probe-' + details.firstElementChild.textContent);
                        });
                      });
                    </script>
                """)
                return
            if request.path.startswith("/api/probe-"):
                probe_requests.append(request.path)
                status = 429 if limit_probe and request.path == "/api/probe-Second" else 200
                self.send(status, "application/json", b'{"count":1}')
                return
            if request.path in {"/api/filtered", "/api/records", "/api/calendar", "/api/range"}:
                count = len(parse_qsl(request.query))
                self.send(200, "application/json", json.dumps({"count": count}).encode())
                return
            if self.path in {"/api/summary", "/api/insights", "/api/activity", "/api/preferences",
                             "/api/details-panel", "/api/hidden-panel"}:
                self.send(200, "application/json", b'{"count":2}')
                return
            if self.path != "/":
                self.send_error(404)
                return
            html = b'''<details>
                <summary>Insights</summary><a href="/reports">Reports</a>
            </details>
            <button type="button" aria-expanded="false" aria-controls="details-panel">More details</button>
            <div id="details-panel" hidden><p>Details</p></div>
            <button type="button" aria-expanded="false" aria-controls="hidden-panel">Hidden details</button>
            <div id="hidden-panel" hidden><p>Hidden details</p></div>
            <div role="tablist">
                <button role="tab" aria-selected="true" aria-controls="overview">Overview</button>
                <button role="tab" aria-selected="false" aria-controls="activity">Activity</button>
                <button role="tab" aria-selected="false" aria-controls="preferences">Preferences</button>
            </div>
            <div id="overview" role="tabpanel">Overview panel</div>
            <form aria-label="Issue filter" method="post" action="/issues">
                <textarea name="action"></textarea><textarea name="method"></textarea>
                <textarea name="elements"></textarea><textarea name="getAttribute"></textarea>
            </form>
            <search>
                <label>Status <select>
                    <option value="secret-open">Open</option>
                    <option value="secret-closed">Closed</option>
                </select></label>
                <label>Start <input type="date" value="2026-11-17" min="2026-11-16"></label>
            </search>
            <div>
                <input placeholder="dd/mm/yyyy" value="10/11/2026">
                <input placeholder="dd/mm/yyyy" value="15/11/2026">
                <button type="button" aria-haspopup="dialog" aria-expanded="false">Date range</button>
                <div role="grid" hidden>
                    <div role="gridcell" data-date="2026-11-11"><button>11</button></div>
                    <div role="gridcell" data-date="2026-11-12"><button>12</button></div>
                    <div role="gridcell" data-date="2026-11-13"><button>13</button></div>
                    <div role="gridcell" data-date="2026-11-14"><button>14</button></div>
                </div>
            </div><script>
                fetch('/api/summary');
                fetch('/api/filtered?tag=filter-secret&status=open&tag=other-secret');
                document.querySelectorAll('button[aria-expanded][aria-controls]').forEach(button => {
                    button.onclick = () => {
                        const id = button.getAttribute('aria-controls');
                        button.setAttribute('aria-expanded', 'true');
                        if (id === 'details-panel') document.getElementById(id).hidden = false;
                        fetch('/api/' + id);
                    };
                });
                const status = document.querySelector('select');
                const date = document.querySelector('input');
                const records = () => fetch('/api/records?status=' + status.value + '&limit=10');
                const calendar = () => fetch('/api/calendar?start=' + date.value);
                records();
                calendar();
                status.addEventListener('change', () => {
                    records();
                    fetch('/api/summary');
                    fetch('/api/write-attempt', {method:'POST'}).catch(() => {});
                });
                date.addEventListener('change', calendar);
                const tabs = document.querySelector('[role=tablist]');
                tabs.addEventListener('click', event => {
                    const tab = event.target;
                    const id = tab.getAttribute('aria-controls');
                    tabs.querySelector('[aria-selected=true]').setAttribute('aria-selected', 'false');
                    tab.setAttribute('aria-selected', 'true');
                    document.getElementById('overview').remove();
                    const panel = document.createElement('div');
                    panel.id = id;
                    panel.setAttribute('role', 'tabpanel');
                    panel.hidden = id === 'preferences';
                    if (!panel.hidden) panel.innerHTML = '<details><summary>More activity</summary></details>';
                    tabs.before(panel);
                    fetch('/api/' + id);
                });
                const rangeTrigger = document.querySelector('[aria-haspopup]');
                const rangeGrid = document.querySelector('[role=grid]');
                const sendRange = (start, end) => fetch('/api/range?start=' + start + '&end=' + end);
                sendRange('2026-11-10', '2026-11-15');
                rangeTrigger.onclick = () => {
                    rangeGrid.hidden = false;
                    rangeTrigger.setAttribute('aria-expanded', 'true');
                };
                const picks = [];
                rangeGrid.onclick = event => {
                    picks.push(event.target.parentElement.dataset.date);
                    if (picks.length === 2) {
                        rangeTrigger.parentElement.querySelectorAll('input').forEach((input, index) => {
                            input.value = picks[index].split('-').reverse().join('/');
                        });
                        rangeGrid.hidden = true;
                        rangeTrigger.setAttribute('aria-expanded', 'false');
                        history.replaceState(null, '', '#range-selected');
                        sendRange(...picks);
                    }
                };
                const details = document.querySelector('details');
                details.addEventListener('toggle', () => {
                    if (details.open) {
                        fetch('/api/insights');
                        fetch('/api/summary');
                        fetch('/api/write-attempt', {method: 'POST'}).catch(() => {});
                    }
                });
                fetch('/api/settings/123?probe=probe-secret', {
                    method: 'POST', headers: {'Content-Type':'application/json', 'X-Probe':'header-secret'},
                    body: JSON.stringify({label:'body-secret', enabled:true})
                });
            </script>'''
            self.send(200, "text/html", html)

        def do_POST(self):
            posted_paths.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send(201, "application/json", b'{"id":123,"label":"response-secret"}')

        def send(self, status, content_type, data):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    output = tmp_path / "inventory.json"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), App)
    except PermissionError as exc:
        raise RuntimeError(
            "Chromium integration requires TCP loopback. The environment blocked opening "
            "the HTTP fixture on 127.0.0.1 with an ephemeral port. Run the suite in an "
            "environment that allows local TCP sockets."
        ) from exc

    with server:
        origin = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            await run(SimpleNamespace(url=origin, output=output, chromium=chromium,
                                      cdp=None, login=False, profile=None, limit=1,
                                      settle=0.1, openapi=None, sitemap=[], probe_controls=8,
                                      sources_only=False, inventory_only=True))
            browser = await local_browser.launch(executable_path=chromium, headless=True)
            try:
                async with temporary_tab(browser.cdp_url) as page:
                    limited = await page.goto(f"{origin}/redirect-limited", wait_until="domcontentloaded")
                    assert (limited.status, limited.url) == (429, f"{origin}/limited")
                    main = await page.goto(f"{origin}/with-subframe", wait_until="domcontentloaded")
                    assert (main.status, main.url) == (200, f"{origin}/with-subframe")
                    assert await page.goto(f"{origin}/with-subframe#section", wait_until="domcontentloaded") is None
                    start = f"{origin}/redirect-limited"
                    checkpoint = tmp_path / "limited.json"
                    await collect(SimpleNamespace(url=start, output=checkpoint, limit=2, settle=0,
                                                  openapi=None, sitemap=[], sources_only=False, inventory_only=True),
                                  page, start, browser.cdp_url, documents=page)
                    stopped = json.loads(checkpoint.read_text())
                    assert stopped["pages"] == []
                    assert stopped["stopped"] == {"url": start, "http_status": 429}
                    assert stopped["pending"] == [start]

                    start = f"{origin}/probe-limits"
                    args = SimpleNamespace(url=start, output=tmp_path / "probe-limited.json", limit=2,
                                           settle=0.1, openapi=None, sitemap=[], probe_controls=3,
                                           sources_only=False, inventory_only=True)
                    await collect(args, page, start, browser.cdp_url, documents=page)
                    stopped = json.loads(args.output.read_text())
                    assert stopped["stopped"]["stage"] == "probe"
                    assert stopped["stopped"]["control"]["label"] == "Second"
                    assert stopped["reprobe_pending"] == [start]
                    first, second = stopped["pages"][0]["interactions"]
                    assert first["status"] == "opened"
                    assert second["status"] == "http_error"
                    assert second["network"][0]["status"] == 429
                    assert probe_requests == ["/api/probe-First", "/api/probe-Second"]
                    CatalogGraph(stopped)

                    limit_probe = False
                    args.resume_inventory = args.output
                    args.probe_controls = 1
                    args.output = tmp_path / "probe-budget.json"
                    await collect(args, page, start, browser.cdp_url, documents=page)
                    budget_paused = json.loads(args.output.read_text())
                    assert "stopped" not in budget_paused
                    assert budget_paused["reprobe_pending"] == [start]
                    assert probe_requests == ["/api/probe-First", "/api/probe-Second", "/api/probe-Second"]

                    args.resume_inventory = args.output
                    args.output = tmp_path / "probe-resumed.json"
                    await collect(args, page, start, browser.cdp_url, documents=page)
                    resumed = json.loads(args.output.read_text())
                    assert "stopped" not in resumed
                    assert "reprobe_pending" not in resumed
                    assert "probe_completed" not in resumed
                    observations = resumed["pages"][0]["interactions"]
                    assert [(item["control"]["label"], item["status"]) for item in observations] == [
                        ("First", "opened"), ("Second", "http_error"), ("Second", "opened"), ("Third", "opened"),
                    ]
                    assert probe_requests == [
                        "/api/probe-First", "/api/probe-Second", "/api/probe-Second", "/api/probe-Third",
                    ]
            finally:
                await browser.close()
        finally:
            server.shutdown()
            thread.join()

    result = output.read_text()
    assert "secret" not in result
    document = json.loads(result)
    form, = document["pages"][0]["forms"]
    assert form["label"] == "Issue filter"
    assert form["method"] == "POST"
    assert form["action"] == f"{origin}/issues"
    assert [field["name"] for field in form["fields"]] == ["action", "method", "elements", "getAttribute"]
    requests = document["pages"][0]["network"]
    assert any(record["resource_type"] == "Document" and record["status"] == 200 for record in requests)
    post = next(record for record in requests if record["method"] == "POST")
    assert post["url"] == f"{origin}/api/settings/{{value}}"
    assert post["query_fields"] == ["probe"]
    assert post["query_keys"] == ["probe"]
    assert "x-probe" in post["request_headers"]
    assert post["status"] == 201
    assert post["request_body"]["properties"] == {"enabled": {"type": "boolean"}, "label": {"type": "string"}}
    assert post["response_body"]["properties"] == {"id": {"type": "integer"}, "label": {"type": "string"}}
    assert all(record["url"] != f"{origin}/api/insights" for record in requests)
    assert "/api/write-attempt" not in posted_paths
    probes = document["pages"][0]["interactions"]
    interaction, activity, preferences, status_filter, date_filter, date_range, details, hidden_details = probes
    assert interaction["status"] == "opened"
    assert interaction["blocked_requests"] == 2
    assert interaction["links"] == [f"{origin}/reports"]
    assert {record["url"]: record["also_seen_before"] for record in interaction["network"]} == {
        f"{origin}/api/summary": True, f"{origin}/api/insights": False,
        f"{origin}/api/write-attempt": False,
    }
    graph = CatalogGraph(document)
    nodes, total = graph.search("interaction", "Insights", 0, 10)
    assert total == 1
    _, evidence = graph.evidence(nodes[0].id)
    assert {(item.relation, item.evidence.label) for item in evidence if item.evidence.kind == "http_exchange"} == {
        ("observed_after_probe", f"GET {origin}/api/insights"),
        ("also_seen_before_probe", f"GET {origin}/api/summary"),
        ("observed_after_probe", f"POST {origin}/api/write-attempt"),
    }
    for item in evidence:
        if item.evidence.kind != "http_exchange":
            continue
        _, links = graph.evidence(item.evidence.id)
        expected = ("observed_during_probe" if item.relation == "also_seen_before_probe"
                    else "first_seen_after_open")
        assert [(link.relation, link.evidence.id) for link in links if link.evidence.kind == "interaction"] == [
            (expected, nodes[0].id),
        ]
    assert any(item.relation == "probes_control" and item.evidence.label == "Insights" for item in evidence)
    assert activity["status"] == "opened"
    assert preferences["status"] == "state_unconfirmed"
    nodes, total = graph.search("http_exchange", "/api/preferences", 0, 10)
    assert total == 1
    _, evidence = graph.evidence(nodes[0].id)
    assert [item.relation for item in evidence if item.evidence.kind == "interaction"] == [
        "observed_during_probe",
    ]
    assert status_filter["status"] == date_filter["status"] == date_range["status"] == "changed"
    assert status_filter["blocked_requests"] == 2
    assert date_filter["blocked_requests"] == 1
    assert {urlsplit(record["url"]).path: record["query_changed"] for record in status_filter["network"]} == {
        "/api/records": True, "/api/summary": False, "/api/write-attempt": False,
    }
    assert date_filter["network"][0]["query_changed"] is True
    assert date_range["network"][0]["query_changed"] is True
    assert all("_query_shape" not in record
               for probe in (status_filter, date_filter, date_range) for record in probe["network"])
    actions = {action.path: action for action in observed_reads(document)}
    assert actions["/api/insights"].control_label == "Insights"
    assert actions["/api/activity"].control_label == "Activity"
    assert "/api/preferences" not in actions
    assert actions["/api/summary"].control_label is None
    assert actions["/api/filtered"].query_keys == ("tag", "status", "tag")
    assert actions["/api/records"].control_label == "Status"
    assert actions["/api/calendar"].control_label == "Start"
    assert actions["/api/range"].control_label == "Date range"
    assert details["status"] == "opened"
    assert hidden_details["status"] == "state_unconfirmed"
    assert actions["/api/details-panel"].control_label == "More details"
    assert "/api/hidden-panel" not in actions


@pytest.mark.asyncio
async def test_mcp_calls_filtered_read_with_exact_query_shape():
    origin = "https://example.com"
    capture = NetworkCapture(None)
    capture.begin()
    capture.event("Network.requestWillBeSent", {
        "requestId": "1", "type": "Fetch",
        "request": {"url": f"{origin}/api/list?tag=sample&%70age.limit=&tag=other",
                    "method": "GET", "headers": {}},
    })
    capture.event("Network.loadingFinished", {"requestId": "1"})
    captured, = await capture.collect(quiet=0)
    assert captured["url"] == f"{origin}/api/list"
    assert captured["query_keys"] == ["tag", "page.limit", "tag"]
    assert "sample" not in json.dumps(captured)
    request = {
        **captured, "status": 200,
        "response_body": {"type": "object", "properties": {"count": {"type": "integer"}}},
    }
    legacy_record = {key: value for key, value in request.items() if key != "query_keys"}
    legacy_record["url"] = f"{origin}/api/legacy"
    settings = {**request, "url": f"{origin}/api/settings"}
    settings_with_credentials = {
        **settings,
        "response_body": {"type": "array", "items": {"anyOf": [
            {"type": "object", "properties": {"count": {"type": "integer"}}},
            {"type": "object", "properties": {"auth_token": {"type": "string"}}},
        ]}},
    }
    inventory = {"start": origin, "pages": [{
        "status": "observed", "url": origin, "controls": [],
        "network": [request, legacy_record, settings, settings_with_credentials],
    }]}
    inventory["coverage"] = {"functional_coverage": {"capabilities": [
        {"label": label, "page": origin, "method": "GET", "route": route, "document": None,
         "equivalent_operations": [], "related_operations": []}
        for label, route in [("List records", request["url"]), ("Read settings", settings["url"])]
    ]}}
    action, = observed_reads(inventory)
    legacy_route, eligible_route, settings_route = audit_read_routes(inventory)
    assert legacy_route["observations"] == {"incomplete_query_shape": 1}
    assert legacy_route["candidate_tools"] == []
    assert eligible_route["observations"] == {"eligible": 1}
    assert eligible_route["candidate_tools"] == [action.name]
    assert settings_route["observations"] == {"credential_field_in_observed_response": 2}
    assert settings_route["candidate_tools"] == []
    calls = []
    response = {"count": 2}

    async def evaluate(expression):
        calls.append(json.loads(expression.split("})(", 1)[1][:-1]))
        return {"data": response}

    server = FastMCP("test")
    assert await register_reads(server, SimpleNamespace(evaluate=evaluate), [action]) == [action.name]
    tool, = await server.list_tools()
    graph = CatalogGraph(inventory)
    [candidate], count = graph.search("observed_action", tool.name, 0, 10)
    assert count == 1 and candidate.details["contract_available"]
    node, [source] = graph.evidence(candidate.id)
    assert source.relation == "derived_from" and source.evidence.label == f"GET {origin}/api/list"
    [capability], _ = graph.search("capability", "List records", 0, 10)
    _, links = graph.evidence(capability.id)
    assert [link.evidence.id for link in links if link.relation == "compiled_read_candidate"] == [candidate.id]
    [restricted], _ = graph.search("capability", "Read settings", 0, 10)
    _, links = graph.evidence(restricted.id)
    assert {link.relation for link in links} == {"observed_exchange"}
    contract = node.details["contract"]
    assert contract["request"]["query_keys"] == ["tag", "page.limit", "tag"]
    assert contract["response"]["status"] == 200
    assert contract["preconditions"]["authenticated_browser_origin"] == origin
    assert {key: value for key, value in contract["input_schema"].items() if key != "title"} == {
        key: value for key, value in tool.inputSchema.items() if key != "title"
    }
    query_schema, = tool.inputSchema["$defs"].values()
    assert set(query_schema["required"]) == {"tag", "page.limit"}
    assert not calls
    with pytest.raises(ToolError):
        await server.call_tool(tool.name, {"query": {"tag": ["one"], "page.limit": "10"}})
    assert not calls
    _, result = await server.call_tool(tool.name, {"query": {"tag": ["a&b", "c+d"], "page.limit": "10"}})
    assert result == {"data": {"count": 2}}
    assert len(calls) == 1
    assert calls[0]["path"] == "/api/list"
    assert calls[0]["query"] == [["tag", "a&b"], ["page.limit", "10"], ["tag", "c+d"]]
    response["meta"] = [{"sessionToken": "mock-credential"}]
    with pytest.raises(ToolError, match="The response included a credential-like field") as error:
        await server.call_tool(tool.name, {"query": {"tag": ["a", "b"], "page.limit": "10"}})
    assert "mock-credential" not in str(error.value)
