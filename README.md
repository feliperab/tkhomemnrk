# Product Graph

Product Graph discovers actions in signed-in web applications and exposes them to AI agents through MCP. Agents invoke supported actions through direct HTTP requests using the saved contracts.

[Reviewer walkthrough](REVIEW.md) · [Project checklist](CHECKLIST.md) · [Design FAQ](FAQ.md)

## Verified in Brevo

| Action | Execution path | Evidence |
| --- | --- | --- |
| List contact folders | Public API | [Recorded call](evidence/brevo-contact-list-coverage.json) |
| Read campaign totals for a date range | Signed-in application request | [Recorded call](evidence/brevo-statistics-mcp.json) |
| List sign-up forms | Signed-in application request | [Recorded call](evidence/brevo-signup-forms-mcp.json) |

All three returned HTTP 200 through MCP. The last two had no equivalent in the archived OpenAPI specification. [Coverage decisions](data/brevo.feature-decisions.json)

## How it works

1. **Discover.** After sign-in, Stagehand drives Chromium. Python inventories pages, controls, and HTTP request shapes, and collects product documentation, OpenAPI, and sitemaps.
2. **Compare.** Codex classifies candidate documentation and selects links from a bounded queue. The script compares the sources and links coverage decisions to their evidence in a rustworkx graph.
3. **Publish.** The MCP server reads the SQLite snapshot, exposes evidence lookup, and validates tool arguments and responses against generated schemas. Execution makes no model calls.

## Reproduce the archived Brevo discovery

Build a local catalog from the included snapshot with Python 3.12. Once dependencies are installed, inspection requires no browser or credentials.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/alembic -x database=sqlite:///data/review.sqlite upgrade head
.venv/bin/python -m product_graph.coverage data/brevo.json \
  --output data/review.inventory.json --database sqlite:///data/review.sqlite
```

### MCP catalog

Configure your MCP client to launch this command over stdio from the repository root.

```bash
.venv/bin/python -m product_graph.server --database sqlite:///data/review.sqlite
```

1. Call `catalog_search` with `{"site":"https://app.brevo.com","kind":"api_operation","query":"getFolders"}`.
2. Pass the match's `id` and the same `site` to `catalog_evidence` to inspect its contract and source.

[Inspect observed requests](REVIEW.md#rebuild-and-inspect-the-catalog) · [Execute tools with your account](REVIEW.md#execute-with-your-brevo-account)

## Current coverage

The Brevo snapshot contains **43 observed application pages**, **292 documented operations**, and **15 tool candidates** derived from observed reads with four service origins enabled.

Replay of actions outside the public API covers supported reads. Generalized discovery of multi-step flows and replay of actions that modify data through the signed-in application remain open. [Coverage and limitations](REVIEW.md#coverage-and-limitations)

## Discovery

<details>
<summary>Browser setup, documentation decisions, and crawl recovery</summary>

Run discovery from the repository with Python 3.12, Chromium, and Codex directing the documentation search. Pass the application's entry URL to the CLI.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/alembic upgrade head
.venv/bin/python -m product_graph.discover '<application-url>' \
  --output data/inventory.json
```

Use `--chromium` to specify the Chromium executable.

1. Stagehand opens the website in Chromium. Sign in through the normal flow and click **Start discovery** in the tab of the same name. Use `--ready-selector` to start automatically when a known post-login selector appears. To reuse an authenticated tab, pass `--cdp`, `--reuse-authenticated`, and a URL on that tab's origin.
2. In the authenticated session, the script extracts titles, sections, and links for the documentation search. It writes each request to `data/decisions/run-*/NNNN.request.json`. Codex classifies the page and chooses one of the offered indices, writing the reply atomically to `NNNN.reply.json`. The reply contains `kind` (`api`, `features`, or `other`) and `next` (an index or `null`). With `crawl: true` on a `features` page, the script follows content links within the same section up to `--feature-limit`. The optional `done` field ends source selection and preserves the pending queue in the report.
3. The script collects sitemaps and any OpenAPI specifications it finds, inventories pages and forms in the authenticated application, and records observed HTTP request shapes. Same-origin sitemap pages supplement the links found through the application. The inventory stores the comparison in `coverage`.

The CLI uses a temporary profile by default. Pass `--profile .browser-profile` to reuse the session across runs. Enter credentials directly on the website in the browser.

Before inventorying the application, the CLI reports which sources it found and writes a report alongside the output. For `data/inventory.json`, the report is `data/inventory.sources.json`. It records the documentation pages consulted, the names and hashes of downloaded OpenAPI files, and the sitemap expansion results, including failures and pending URLs. Use `--sources-only` to collect these sources alone.

### Resume application inventory

Pass `--inventory-only --source-report data/inventory.sources.json` to inventory the application in a separate tab of the authenticated session while reusing sources from a previous run on the same origin. The inventory records HTTP error statuses and skips links from error pages. The first HTTP 429 stops the crawl and leaves the URL queued. After the rate limit expires, use `--resume-inventory data/inventory.json` with the same starting URL and an authenticated session. Resuming preserves processed pages, HTTP 429 history, and sources, and applies `--limit` to new pages.

To repeat probes, add `--reprobe-page URL --probe-controls N` when resuming. Provide an exact URL already in the inventory and use the same account as the original run. Repeat `--reprobe-page` to prioritize multiple pages. Each visit counts toward `--limit`, and `--probe-controls` sets the total control budget. The report appends new observations, records attempts in `reprobes`, and lists queued attempts in `reprobe_pending`. An HTTP 429 on the document or a Fetch/XHR probe request saves the page observations and stops the queue. After the rate limit expires, resume the new report with `--probe-controls N`. The resumed run skips controls already processed in that sequence and keeps the rest queued if the budget runs out.

### Resume feature documentation collection

Use `--resume-feature-docs REPORT` to continue the queue for feature documentation sections already approved by Codex. Sign in first. `--feature-limit` caps new URL attempts in the current run. The script updates `--output` after every ten attempts and again at the end. Point it at the same report to resume from the latest saved progress on subsequent runs.

Add `--retry-feature-failures` when resuming to retry timeouts, RPC and browser protocol errors, and rejected destinations. A rejection includes a reason, such as query parameters or the link filter. The report keeps the requested URL and omits the rejected destination. It stores past failures in `feature_crawl.retry_history` and unresolved failures in `feature_crawl.errors`. It records HTTP error statuses and skips links from error pages. Redirects outside approved sections stay in the report and require review of the section before another navigation attempt.

Use `--recheck-feature-page URL` with `--resume-feature-docs` to prioritize a URL with a recorded failure, including HTTP 404. Repeat the option to prioritize multiple URLs. The rules for approved sections still apply. If a page redirects to an archived document within its section, the report records both URLs and counts the requested URL as archived in the sitemap audit.

Use `--feature-sitemap-report data/inventory.sources.json` when resuming to add sitemap URLs from approved feature documentation sections. A title containing an action verb, such as `how-to-delete-a-contact`, passes the filter only if the exact URL appears in a sitemap. Direct action segments such as `/delete` remain blocked. The crawler records added URLs in `feature_crawl.sitemap_seeds`.

### Compare coverage

For observed requests, `route_match` indicates a match on origin, method, and path. `path_match` records evidence for method and path. `unmatched` indicates that the compared references contain no match. `unknown` indicates that there were no comparable operations. At the exploration limits, the CLI records pending pages and missing sources.

`coverage.feature_evidence` compares each feature documentation page with the sitemap, observed controls, and official API operations. The text search records the terms, the excerpt used, and up to five candidates from each source. Each candidate requires confirmation against the feature or its associated request. An empty list means the text search found no candidates.

`coverage.functional_coverage` records Codex decisions about specific features. With `--feature-decisions`, the script validates references to the document, observed HTTP traffic, and cited public operations. It records whether the document appears in the sitemap and saves the decisions in the inventory for later recalculation. The statuses are `documented`, `gap_in_compared_api`, and `unresolved`. See the [Brevo decisions file](data/brevo.feature-decisions.json).

For each section approved by Codex, `coverage.feature_sitemap_coverage` records the URLs from collected sitemaps and how many appear in the archive. The remaining URLs have a status and, where available, a recorded crawl error. `archived_with_error` lists archived URLs that still have an error record. Error totals also include links found during navigation outside the collected sitemaps.

To recompute coverage from a saved inventory and publish it to the catalog, run the following command.

```bash
.venv/bin/python -m product_graph.coverage data/brevo.json \
  --feature-docs data/brevo.feature-docs.json \
  --feature-decisions data/brevo.feature-decisions.json \
  --output data/brevo.json --database sqlite:///data/catalog.sqlite
```

### Probe application controls

Use `--probe-controls N` to test up to N controls per run. The crawler probes HTML expanders, buttons with `aria-expanded` and `aria-controls`, and ARIA tabs. An expander opens successfully when `aria-expanded` becomes `true` and the associated panel becomes visible. The crawler can detect tabs that render their panel after a click when the selected tab in the same group already points to a visible panel. It confirms a tab transition when the tested tab becomes selected and its panel appears.

For native selects and date inputs, the crawler chooses another valid value when the control is in a search region or has a label that indicates a filter. For custom calendars, it looks for two date fields near an opener and tries to select two available dates from an accessible grid with ISO dates. Each probe reloads the page in a separate tab and compares requests before and after the interaction. The probe tab allows GET, HEAD, and OPTIONS and records how many other requests it blocked. To link a filter to a request, each old and new value must occupy the same query position, with the other parameters unchanged. The probe holds comparison values in memory. Query probe results through MCP with `kind: interaction`.

</details>

## Inspect evidence and publish tools

<details>
<summary>MCP publication commands and examples</summary>

To review a feature, search for the title with `kind: feature` in `catalog_search`, then pass its ID to `catalog_evidence`. The graph returns the source document, candidate controls, and possible official API matches.

To review a coverage decision, search with `kind: capability`. The evidence gives the status, rationale, HTTP observations, and links to equivalent or related operations. Follow `compiled_read_candidate` to a read contract supported by those HTTP observations. Check `tools/list` for availability on the active server.

To review an observed request, search for its path with `kind: http_exchange` and look up the evidence by ID. The catalog uses `possible_api_match` to suggest public operations with the same HTTP method and shared terms. Confirm equivalence against the operation's contract and behavior. An empty list means the text search found no candidates.

For requests captured during a probe, the evidence links the interaction and reports the tested control and probe status. `linked_to_filter_change` means the query contained the values changed by the filter. `first_seen_after_open` marks a request that appeared after the control opened successfully. `observed_during_probe` records other observations, including requests already seen in the baseline. The request status and blocked-request count are available separately.

To inspect a discovered read contract, search with `kind: observed_action` by path or tool name. Pass its ID to `catalog_evidence` for the input schema, query parameter order, observed response schema and status, and authenticated session origin. The `derived_from` links point to the observed requests that support the contract. These queries use the local inventory and accept `--service-origin` with Chromium closed. To reproduce the Brevo example, add `--service-origin https://marketing-report-statistics.brevo.com` to the server command and search for `get_campaigns_statistics_d439f8a80867`. To publish the executable tool, include `--cdp` and provide an authenticated session.

### Publish documented operations

For public API operations, search with `kind: api_operation`. When the result shows `contract_available`, pass its ID to `catalog_evidence` for the input JSON Schema, response schemas by status and content type, serialization rules, and authentication requirements. The compiler uses the discovered OpenAPI 3.0, OpenAPI 3.1, or Swagger 2.0 specification. Operations that rely on external references or an unsupported schema dialect carry a `contract_error`.

To publish a documented operation, pass its `operationId` or its catalog `operation_selector`. A selector uses the method and path from the specification, such as `'POST /companies'`, excluding the configured server URL prefix. This also selects operations without an ID. Pass the HTTPS origin declared in the specification and the OpenBao credential reference. The server accepts GET, POST, PUT, PATCH, and DELETE. For writes, it accepts JSON or multipart bodies with named parts and standard serialization and validates JSON or empty success responses against the contract. Each path parameter must occupy a full segment. The server sends the key only to the registered origin and validates both arguments and responses against the operation contract. The following command verifies a read with a local MCP client.

```bash
.venv/bin/python -m product_graph.server --site https://app.brevo.com \
  --api-operation getFolders --api-origin https://api.brevo.com \
  --api-credential local brevo product-graph --verify-api '{"query":{"limit":1}}'
```

Enter an OpenBao token with permission to read the credential at the hidden prompt. `--verify-api` executes the selected operation and prints the validation result without showing the response body. Selecting a write can change service data. To serve tools over stdio, omit `--verify-api` and its argument. If the client launches the server without a terminal, pass `--bao-token-file .vault/mcp-token`. The file must belong to the process user, have mode `0400` or `0600`, and contain an OpenBao token scoped to read only that credential path. The service key remains in the vault. Repeat `--api-operation` to publish additional operations for the same origin and credential. For a shared vault, configure `--bao-address` and use `--bao-ca` for a private CA.

Use `--api-all-reads` to publish the 116 GET operations from the archived Brevo specification. Use `--api-all-operations` to publish all 292 documented operations, including the 38 deletions. The server reports the number published and the reason for each rejection on stderr. MCP tool listing makes no requests to the vault or API. Calling a write tool can change account data. Array parameters use the serialization declared in the contract. Attachment downloads return `data.media_type` and `data.base64` for binary responses up to 10 MB.

To list the contact lists in a folder, publish `getFolderLists` and pass the folder ID in `path`. Example arguments for a fictitious folder ID of 42 are `{"path":{"folderId":42},"query":{"limit":10,"sort":"asc"}}`.

For writes, pass `path`, `query`, and `body` inside `request`, following the published MCP schema. Example arguments for `updateFolder` with a fictitious ID are `{"request":{"path":{"folderId":42},"body":{"media_type":"application/json","value":{"name":"Example folder"}}}}`. A documented HTTP 204 response returns `{"data":null}`.

The Brevo selectors `POST /companies/import`, `POST /crm/deals/import`, and `POST /crm/files` publish multipart tools. The client sends file bytes as base64. The filename is upload metadata, and the server limits the total parts to 10 MB. The company import accepts the following argument structure.

```json
{"request":{"body":{"media_type":"multipart/form-data","value":{"file":{"filename":"companies.csv","base64":"bmFtZQpBY21lCg==","content_type":"text/csv"},"mapping":{"link_entities":true}}}}}
```

### Publish observed reads

To publish direct reads, open a dedicated local Chromium profile with debugging enabled and sign into the application.

```bash
chromium --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 \
  --remote-allow-origins=chrome-extension://pinijfcndpbjmiffoggbahpmdaonmblf \
  --user-data-dir="$PWD/.browser-profile/mcp"
```

Configure the MCP client with the discovery database, the application origin, and the browser address.

```bash
.venv/bin/python -m product_graph.server --site https://app.example.com --cdp http://127.0.0.1:9222
```

The server publishes tools for application GET requests with an exact path, no request body, and an observed JSON response. This includes new requests seen after a confirmed control opening and requests linked to a filter change. The application origin is enabled by default. If the application uses backends on other origins, pass `--service-origin` once for each observed backend you want to enable. Chromium enforces CORS and sends session cookies according to the site's rules. Each tool returns JSON from a new direct HTTP request. At startup, the server verifies reads without arguments and reports any failures on stderr.

For filtered GET requests, the inventory keeps query parameter names in the original order, including repeated keys. The client passes values in `query` as strings or, for repeated keys, arrays of strings of the observed length. The server validates the response contract on each call. To generate tools with filters from older inventories that kept only distinct parameter names, repeat discovery.

To check why an observed route did or did not produce a candidate, compile the inventory offline with the same origins used by the MCP server.

```bash
.venv/bin/python -m product_graph.actions data/brevo.json \
  --service-origin https://contacts-api-v2.brevo.com \
  --service-origin https://crm-backend-api.brevo.com \
  --service-origin https://forms-api.brevo.com \
  --service-origin https://marketing-report-statistics.brevo.com \
  --output data/brevo-mcp-route-audit.json
```

The report lists the source pages, controls linked by confirmed probes, public API comparisons, and tool candidates for each route. It also counts the first exclusion reason per observation. Different observations of the same route may have different reasons. The MCP audit records what the authenticated server published and the candidates for each reviewed feature. [Brevo publication audit](evidence/brevo-mcp-capability-tools.json).

When an observed schema contains a field name associated with a credential, the compiler excludes the entire route and records `credential_field_in_observed_response` in the audit. Published tools also inspect response fields at runtime and stop before returning data to the MCP client if they find such a field.

With the Brevo inventory loaded and an authenticated tab at `https://app.brevo.com`, configure the MCP client with the command below. The tool `get_campaigns_statistics_d439f8a80867` accepts the `query` object in the recorded execution. The demonstration used a targeted script to select a date range in Brevo's custom calendar. [Interaction capture](evidence/brevo-statistics-filter.json) · [MCP parameters and result](evidence/brevo-statistics-mcp.json).

```bash
.venv/bin/python -m product_graph.server --site https://app.brevo.com \
  --cdp http://127.0.0.1:9222 --service-origin https://marketing-report-statistics.brevo.com
```

To use a different database, pass the same URL to `alembic -x database=<url> upgrade head` and to `--database` in the discovery and server commands. The PostgreSQL migration uses JSONB for the inventory.

</details>

## Credential vault

<details>
<summary>OpenBao setup and API key registration</summary>

The local OpenBao server runs over HTTPS at `127.0.0.1:8200` and stores encrypted data in Raft. The installer verifies the SHA-256 checksum of the pinned release. Git ignores `.vault/`, which holds the executable, certificate, and data. The client validates the local certificate directly.

```bash
.venv/bin/python -m product_graph.local_vault install
.venv/bin/python -m product_graph.local_vault serve
```

Initialize the vault once in a private terminal. Keep the unseal key and initial token under operator control. Unseal the vault after each restart.

```bash
.vault/bao operator init -address=https://127.0.0.1:8200 -ca-cert=.vault/tls.pem -key-shares=1 -key-threshold=1
.vault/bao operator unseal -address=https://127.0.0.1:8200 -ca-cert=.vault/tls.pem
.venv/bin/python -m product_graph.credentials setup
```

`setup` uses the initial token to enable KV v2. Subsequent commands use tokens with policies scoped to each integration's path, `product-graph/data/<workspace>/<account>/<credential>`. Writes require `create` and `update`, and validation requires `read`. The CLI uses hidden prompts for sensitive values. For Brevo, run the following commands.

```bash
.venv/bin/python -m product_graph.credentials put local brevo product-graph https://api.brevo.com api-key
.venv/bin/python -m product_graph.credentials check local brevo product-graph 'https://api.brevo.com/v3/contacts/folders?limit=1'
```

`check` uses only the registered HTTPS origin. It disables redirects and prints only the HTTP status. For shared OpenBao, pass `--address` before the subcommand, adding `--ca` for a private CA. `OpenBaoCredentials` receives the token in memory and accepts a workload identity token issued by OpenBao.

</details>

## Verification

<details>
<summary>Test suite and browser integration requirements</summary>

Run `.venv/bin/python -m pytest -ra` for the full suite. The integration test starts an HTTP server on an ephemeral port at `127.0.0.1` and uses Stagehand to control Chromium through CDP. It requires the `chromium` executable on `PATH` and permission to open local TCP sockets. If the test cannot start the server, it reports the cause and the suite exits with a nonzero status.

</details>
