# Monarch Product Graph take-home

The catalog is an MCP server backed by a discovery snapshot. The Brevo snapshot includes 43 observed application pages, 292 documented API operations, and 15 tool candidates derived from observed reads across 14 routes with four service origins enabled. [Public contact folders and lists](evidence/brevo-contact-list-coverage.json) · [Private campaign statistics](evidence/brevo-statistics-mcp.json) · [Private sign-up forms](evidence/brevo-signup-forms-mcp.json).

## Approach and use of AI

Discovery starts after browser sign-in. Stagehand drives Chromium. The Python collector inventories navigation, controls, forms, and HTTP exchanges, then compares that evidence with OpenAPI, the help center, and sitemaps. rustworkx links each compiled read to the supporting HTTP exchanges and, where observed, the interaction that caused them. Pydantic and JSON Schema describe and validate tool arguments and responses.

GPT-6 in Codex classified documentation candidates and chose links from the script's queue. Codex also helped implement the collector and investigate gaps. The script handled navigation, extraction, request correlation, contract generation, validation, and execution. The first priority was proving that a fresh agent could replay a private action with a separate account. Verification included checking the archived OpenAPI for an equivalent, confirming that changing the date filter produced the observed request, and repeating the action with a separate MCP client. The replay sent one HTTP request and left the visible filter unchanged. The tested interval returned aggregate fields with zero campaign rows. [Filter interaction](evidence/brevo-statistics-filter.json) · [Private replay](evidence/brevo-statistics-mcp.json).

## Rebuild and inspect the catalog

Use Python 3.12. Chromium is required for browser discovery and executing private actions. Install the Python dependencies into the extracted directory and rebuild the database from the archived inventory.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/alembic -x database=sqlite:///data/review.sqlite upgrade head
.venv/bin/python -m product_graph.coverage data/brevo.json \
  --output data/review.inventory.json --database sqlite:///data/review.sqlite
```

For offline inspection, configure your MCP client's stdio command as follows, with the extracted directory as its working directory.

```bash
.venv/bin/python -m product_graph.server --database sqlite:///data/review.sqlite \
  --service-origin https://contacts-api-v2.brevo.com \
  --service-origin https://crm-backend-api.brevo.com \
  --service-origin https://forms-api.brevo.com \
  --service-origin https://marketing-report-statistics.brevo.com
```

Call `catalog_sites`, then `catalog_search` with `{"site":"https://app.brevo.com","kind":"observed_action","query":"get_campaigns_statistics_d439f8a80867"}`. Pass the match's `id` and the same `site` to `catalog_evidence` to inspect the contract and the supporting exchanges. To inspect the public action, search for `getFolders` with `kind` set to `api_operation`.

To inspect reviewed functional coverage, search with `kind` set to `capability` and pass the match's ID to `catalog_evidence`. Follow `equivalent_api_operation` to a reviewed public equivalent and `compiled_read_candidate` to the contract of an observed read backed by the same exchanges. Use `tools/list` to check which candidates the running server publishes. Fourteen decisions are available. Seven identify a documented equivalent, two record gaps in the compared OpenAPI specification, and five remain unresolved. The 848 archived feature articles provide evidence for the broader review. [Decisions](data/brevo.feature-decisions.json) · [MCP audit](evidence/brevo-mcp-capability-tools.json).

## Execute with your Brevo account

Use your own free Brevo account. Initialize and unlock an OpenBao instance using [the vault setup steps](README.md#credential-vault). Register your own Brevo API key with the following command. It prompts privately for the key and a vault token authorized to write the credential.

```bash
.venv/bin/python -m product_graph.credentials put local brevo product-graph https://api.brevo.com api-key
```

For the MCP server, create a separate OpenBao token with read access to `product-graph/data/local/brevo/product-graph`. Store it in `.vault/mcp-token`, owned by your user with file mode `0400` or `0600`. Alternatively, omit `--bao-token-file` when launching the server from a terminal and enter the token at its prompt.

If Brevo blocks the public call because of its source IP, authorize the MCP server's outbound IP for your Brevo account under **Settings → Security → Authorized IPs**. [Brevo's IP authorization guide](https://help.brevo.com/hc/en-us/articles/5740111683858-Authorize-and-block-IP-addresses-for-API-and-SMTP-security).

Start Chromium with the [local debugging command in the README](README.md#inspect-evidence-and-publish-tools). Sign in to Brevo through its normal login flow and leave an authenticated application tab open. Use this command for the agent's MCP server.

```bash
.venv/bin/python -m product_graph.server --database sqlite:///data/review.sqlite \
  --site https://app.brevo.com --cdp http://127.0.0.1:9222 \
  --service-origin https://marketing-report-statistics.brevo.com \
  --service-origin https://forms-api.brevo.com \
  --api-operation getFolders --api-origin https://api.brevo.com \
  --api-credential local brevo product-graph --bao-token-file .vault/mcp-token
```

Use `tools/list` to discover the published names and schemas. Call `api_getFolders` with `{"query":{"limit":1}}`. For the private action, call `get_campaigns_statistics_d439f8a80867` with the `query` object in the evidence, changing the dates if needed. A successful response is validated against the action's schema and reflects your account. [Recorded private arguments and result](evidence/brevo-statistics-mcp.json).

Call `get_forms_api_forms_2c78391fb911` to list sign-up forms, the second gap in the compared OpenAPI specification. The direct GET through MCP stdio returned HTTP 200 with `forms` and `totalRecords` in the evaluator session. The call used the open browser session and required no navigation. [Recorded arguments and result](evidence/brevo-signup-forms-mcp.json).

Replace `--api-operation getFolders` with `--api-all-reads` to publish all 116 documented GET operations in the archived Brevo specification, or use `--api-all-operations` to publish all 292 documented operations, including 38 DELETEs. MCP lists contract schemas without making API calls. Tests use simulated HTTP responses to verify repeated query keys, comma-delimited query values, attachment decoding and a DELETE with an empty HTTP 204 response.

## Discover another site

Pass the application's entry URL to `python -m product_graph.discover` and attach your dedicated Chromium profile with `--cdp`. Sign in through the application's normal flow. Use `--ready-selector` with a selector that exists only after sign-in, or use `--reuse-authenticated` with a tab you have already signed in to. In the interactive flow without either option, confirm sign-in in the **Start discovery** tab. Supply documentation decisions in the directory passed to `--decisions-dir`. The script writes each request and displays the path where Codex should write the response. You can provide a known sitemap with `--sitemap`.

If the site requires a key for public operations, create it in your account and store it using `product_graph.credentials put` with your own workspace, account, credential name, API origin, and header name. Give the MCP server an OpenBao token with read access to that credential.

## Coverage and limitations

- The public contact folders and private campaign statistics tools both passed response validation through MCP stdio with a separate Brevo account, using an extracted archive and a fresh SQLite database. The public API accepted the account's own key after the source IP was authorized. It returned one folder. The private statistics response contained 26 aggregate fields and zero campaign rows. A second private MCP tool listed one contact folder using the same account. The CRM organization-info response contained a session token field and was excluded from tool publication. The latest audit recorded 15 published candidates, seven verified at startup and eight parameterized reads checked on invocation. [Separate account run](evidence/brevo-review-account-mcp.json) · [Latest publication audit](evidence/brevo-mcp-capability-tools.json).
- All 829 help-center sitemap URLs in the English section selected for collection were archived. The broader queue processed 1,185 URLs and finished with none pending. It recorded 20 HTTP 404s, nine redirects outside the selected section, and three RPC failures. The catalog preserves 848 feature articles and the evidence used to compare them against the API and application inventory. [Help-center report](data/brevo.feature-docs.json) · [MCP recheck](evidence/brevo-feature-doc-recheck.json).
- The same collector ran on a disposable Gitea 28.4.0 instance. Discovery waited for login, visited 10 application URLs, archived four specifications containing 537 distinct operations, and expanded two XML files into 6,844 sitemap URLs. A fix to Swagger 2.0 required parameters made it possible to generate contracts for all 537 operations in each specification. MCP stdio verified an application page, the local Swagger contract for `repoGet`, and a documentation page. The run supplied a known authenticated selector and an official sitemap seed. It left 35 application URLs and three documentation URLs pending. Two API reference pages entered the feature sample. The evidence records each source failure and the form parsing error corrected before the successful run. [Second product run](evidence/gitea-discovery.json).
- The automatic probes cover selected tabs, expanders, and filters. All 176 documented write operations can be published. Selected JSON writes, all three multipart operations and a folder deletion were exercised through MCP with simulated HTTP responses. I'd next test live writes in a disposable account with cleanup, capture multi-step flows with representative records, and verify that private actions with dynamic path parameters can replay against fresh records.
- The route audit counts observed HTTP methods and paths. A route can serve several business actions, support page setup, or have a documented functional equivalent under another URL. The audit and checklist track these cases and document collection failures. [Route audit](data/brevo-mcp-route-audit-current.json) · [Checklist](CHECKLIST.md).
- The package contains HTTP metadata and observed schema shapes. Browser state, vault data, and local credentials stay on the machine that ran discovery. The release replaces the test workspace label, signed help-center URL segments, and the API-key example in Brevo's OpenAPI file with placeholders. The source report records the checksum of the original download.
