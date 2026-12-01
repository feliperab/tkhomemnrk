# Product Graph FAQ

## What did you prioritize for the take-home?

I started with the handoff the brief asks a fresh agent to perform. Given its own authorized account, the agent should find a documented operation and an action missing from the public API, inspect their contracts, and execute them after discovery. The first end-to-end check paired a public contact-folder read with private campaign statistics. That exercised discovery, coverage analysis, contract compilation, and runtime authentication before I expanded the catalog. [Reviewer walkthrough](REVIEW.md)

## Why combine application inventory, feature documentation, sitemaps, and OpenAPI?

Each answers a different question. The inventory shows which controls and requests the signed-in account can reach. Feature documentation explains what a user can accomplish. Sitemaps supply additional URLs and a way to measure how much of a documentation section was collected. OpenAPI describes the published operations and their contracts. Combining them helps surface behavior that neither an API-only review nor a crawl of page links would find. The source report preserves failures and pending URLs alongside the collected sources. [Source report](data/brevo.sources.json) · [Coverage checklist](CHECKLIST.md)

## How do you tell whether a feature is missing from the public API?

I compare behavior and inputs. A route mismatch alone is insufficient because the UI can use a different backend for the same feature. The contact-folder tools are an example of a documented equivalent with public and internal routes. Campaign statistics is a different case. The help center describes the date-range filter, changing it produced a corresponding request for aggregate marketing campaign totals, and the archived OpenAPI had no documented operation for that aggregate. The catalog records the decision and its supporting evidence. Ambiguous cases stay unresolved. [Contact-folder comparison](evidence/brevo-contact-list-coverage.json) · [Filter evidence](evidence/brevo-statistics-filter.json) · [Coverage decisions](data/brevo.feature-decisions.json)

## Where did AI help, and what runs in code?

GPT-6 in Codex helped implement the collector, classify documentation pages, select links from a bounded queue, and review potential API gaps. During discovery, the script presents page evidence and numbered links. Codex returns a classification and a link index. The script handles browser navigation, downloads, parsing, request correlation, and contract generation. Tool execution uses validated contracts and makes no model calls. The current discovery workflow exchanges decision files with Codex. A bundled unattended model runner is outside this delivery. [Decision format](README.md#discovery) · [Use of AI](REVIEW.md#approach-and-use-of-ai)

## Why use Stagehand and Chromium?

Stagehand drives the authenticated browser, including pages whose controls and requests appear only after JavaScript runs. The collector uses Chromium DevTools Protocol events to correlate browser requests with page loads and probes. A baseline and a second observation after a control changes help distinguish a request caused by a filter from traffic that was already present. The archived catalog stores request metadata and schema shapes. [Discovery and probes](README.md#discovery)

## How does a fresh agent execute a private action after discovery?

It can find a candidate with `catalog_search`, inspect its contract and source observations with `catalog_evidence`, and find the published tool through MCP. For a supported observed read, the executor sends a direct HTTP request from the authorized Chromium session with validated arguments. The session supplies the applicable cookies. The private statistics tool sent a single request and left the UI filter untouched. The separate-account run used a catalog rebuilt from the ZIP, that account's browser session, and its own public API key. The tested statistics interval returned aggregate fields and zero campaign rows. [Private replay](evidence/brevo-statistics-mcp.json) · [Separate-account run](evidence/brevo-review-account-mcp.json)

## Why MCP, rustworkx, Pydantic, and JSON Schema?

MCP gives a client one interface for evidence lookup and typed tool invocation. rustworkx represents relationships among features, controls, HTTP observations, and operations, so a contract can be traced back to the evidence that supports it. It provides a Rust-backed graph implementation through a Python API. Pydantic models the internal records and dynamically generated tool arguments. JSON Schema represents the published contracts and validates runtime data against those contracts. [MCP catalog](README.md#mcp-catalog)

## Why SQLite, and how would you deploy it for multiple accounts?

SQLite makes the take-home reproducible from the archived inventory and Alembic migration. SQLAlchemy provides the storage layer, and the migration defines JSONB for the inventory on PostgreSQL. I would use PostgreSQL for a shared deployment and add tenant-scoped storage, access controls, isolated browser profiles, and independent workers for discovery and verification. Those are production design steps. The reviewer workflow was verified on SQLite. [Rebuild instructions](REVIEW.md#rebuild-and-inspect-the-catalog) · [Migration](migrations/versions/0001_discovery_run.py)

## Why OpenBao for public API credentials?

The catalog is designed to grow across products and accounts. OpenBao KV v2 lets the same server resolve credentials at runtime by workspace, account, and credential name. Onboarding another account uses the same storage scheme and requires no new environment-variable convention in the application. OpenBao policies let an operator grant the MCP server read access to a specific credential path. The application binds each API key to its registered HTTPS origin.

The take-home runs OpenBao on loopback over TLS, with encrypted Raft storage under the checkout's `.vault/` directory. That keeps the local setup self-contained. A deployment can point the same client at a shared OpenBao instance. The local operator must initialize and unseal the vault, and an unavailable or sealed vault blocks credential retrieval. Reviewers supply their own API key and scoped vault token at runtime. [Credential vault](README.md#credential-vault) · [Reviewer setup](REVIEW.md#execute-with-your-brevo-account)

## How are private actions authenticated?

The account signs in through the site's regular flow, including OAuth when the site offers it. The dedicated Chromium profile retains session state and supplies applicable cookies to direct requests. The catalog stores the authentication requirement and request shape. The browser profile stays outside the delivery. [Reviewer setup](REVIEW.md#execute-with-your-brevo-account)

## What does the coverage number actually mean?

The archived Brevo run observed 43 application pages and 138 method-and-route pairs. The public specification yielded 292 contracts. With four service origins enabled, 15 observed read candidates across 14 routes were published in the assessment account. Seven were verified at startup, and eight parameterized reads validate responses when invoked. These counts track distinct stages. A route can support several business actions or serve page initialization. Public write examples were exercised using simulated responses. Private writes, multi-step workflows, and broad feature-to-control mapping remain incomplete. [Route audit](data/brevo-mcp-route-audit-current.json) · [Publication audit](evidence/brevo-mcp-capability-tools.json) · [Checklist](CHECKLIST.md)

## How portable is the approach, and what would you improve next?

The same collector ran on an authenticated local Gitea instance with a supplied login-ready selector and sitemap seed. It collected application pages and API specifications, and a fresh MCP client inspected the resulting catalog. That run also left work in the application and documentation queues. For another product, reach depends on account permissions, discoverable navigation, observable requests, and supported control patterns. I would next validate additional action contracts against fresh records, test documented writes in a disposable account with cleanup, and add targeted rediscovery when a published contract fails validation. [Gitea evidence](evidence/gitea-discovery.json) · [Remaining work](CHECKLIST.md)
