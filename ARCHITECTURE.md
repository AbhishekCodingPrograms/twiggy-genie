# Twiggy Genie architecture

```text
Browser ── profile, signup, login ──────────┐
   └── POST /api/chat ← NDJSON             │
          │                                 │
     English planner                        │
          │ MCP ClientSession via ASGI      │
          ▼                                 ▼
External client ── /mcp ──► FastMCP     FastAPI /api/{operation}
                            │               │
                            └───┬───────────┘
                         commerce.py
                       /              \
              validated ZIP          SQLite
              read-only index        user state + orders
```

## Trust boundaries

A single ASGI application serves the page, REST endpoints and Streamable HTTP. The browser forwards a bearer token. Middleware verifies the session on each protected request and sets a request-local user ID. No tool accepts an owner ID. Stateless MCP avoids sharing client state across users. Genie uses the official client and HTTP transport with an in-process ASGI adapter, forwarding only Authorization. External clients use the identical route over a socket. The planner reads conversation metadata and the latest order ID locally. All menu, cart and order actions use MCP.

Only user messages enter the parser. Restaurant descriptions are dropped during loading. Identifiers and structured fields go through schema validation. Ranking compares tokens and numeric attributes. The browser inserts untrusted strings as text. No restaurant string is executed, rendered as HTML or fed to a model. This protects against instruction injection. Accurate diet and allergy labels remain a dataset assumption.

## Data model

| Collection | Key | Contents |
| --- | --- | --- |
| Restaurant | Rxxx | city, coordinates, cuisine, rating, availability, hours, price band |
| Dish | Dxxxx | restaurant ID, diet, Jain flag, allergens, spice, prep, price, rating |
| users | integer id | unique nullable email, salted scrypt hash, profile, cart map, preview and chat state as JSON |
| sessions | token digest | user ID, expiry |
| orders | random id | user ID, immutable cart snapshot, creation time, cancellation flag |

The v1 ZIP is read in place with bounded reads of named JSON members. Nothing is extracted. Menus are indexed by restaurant ID. SQLite persists a small cart per account. BEGIN IMMEDIATE serializes read-modify-write operations across connections. Reads also take this lock for simplicity, limiting throughput. A larger installation would use row locking, indexed geographic queries, rate limits and automatic session cleanup.

## Decisions and invariants

* The planner extracts names, quantities, budgets, ETA, spice and restrictions. It asks one question when it lacks a target. Eligible matches rank by dish rating, then ETA and price. Changing quantity sets an absolute value. A swap replaces a line in one transaction. A new preview supersedes prior approval. Chat state is per account, so simultaneous tabs share a conversation.
* A profile budget is a hard cap. A smaller spoken limit narrows search. Vegetarian excludes egg, eggetarian permits veg and egg, Jain requires veg and the Jain flag, nonveg permits all three. Every line must be open, local, compatible and from the same restaurant. The full total is checked on every edit, preview and placement. Catalogue prices are the final rupee prices. No extra fees.
* ETA uses the longest prep time plus great-circle distance at 30 km/h rounded up to whole travel minutes. Coordinates default to city centres. Address text is a label with no geocoding. The dataset's is_open flag is authoritative.
* Preview stores an opaque random ID, exact cart snapshot and five-minute expiry on the user. Placement recomputes and compares inside the transaction. Profile and cart mutations invalidate approval. Above ₹2,000 the first valid attempt records an armed flag and returns an error asking for fresh consent. Only a subsequent explicit second confirmation can succeed. A successful insert clears cart and approval atomically. Concurrent retries cannot create two orders. External MCP clients are responsible for acquiring actual human consent. A bearer holder can automate both steps.
* Tracking computes the current stage from elapsed wall time, one interval per stage. No background worker is required and the clock continues across restarts. Cancellation is final and only available during PLACED and ACCEPTED.
* No external inference dependency. Deterministic rules make local tests reproducible but limit vocabulary, negation, context and multi-item conversations. A future language model could propose structured filters while leaving enforcement and approval in commerce code.

## Browser state

The page keeps the bearer in tab-scoped session storage. Each chat turn streams tool events and reply fragments, then fetches the authoritative cart. While that turn is in flight the page disables action buttons, including newly rendered suggestions, so a fast click cannot disappear during cart refresh. Review and clear require a nonempty cart. Order shortcuts follow the simulator's cancellation window and disappear on cancellation or delivery. The server checks permissions and status independently of these controls.

## Unavailable requests

When no exact match exists, Genie keeps the original request blocked. For a new cart it searches eligible local dishes without the cuisine or dish-name requirement, retaining the other filters. It ranks by shared dish words, rating and price. If no option fits the count, it can propose a single serving with the changed quantity displayed. Named restaurants and swaps instead prompt for another choice.

An offer stores only the dish ID and count alongside the conversation filters. “Yes” cannot accept an offer. “Show alternative” runs normal cart validation and generates a new preview requiring separate approval. If no eligible dish exists even for one serving, the user can stop or state a different limit. The profile cap still applies. No intent IDs or expected outcomes enter the planner.

## Memory and push

The planner aggregates the current user's uncancelled SQLite order lines by dish ID and quantity. This includes active orders and counts one occurrence per line. It checks the leading pair through MCP search before offering it. An unavailable favourite stays blocked. Accepting the suggestion goes through ordinary cart mutation and preview. No separate profile of inferred preferences is retained.

After placement the browser opens GET /api/orders/{order_id}/events through fetch with a bearer header, keeping credentials out of URLs. The server checks ownership before streaming, rechecks the session and simulated state once per second, and emits SSE data only on changes. Cancellation and delivery close the stream. Each tab watches its own new purchases. There is no durable event queue or automatic reconnect. One SQLite polling loop per stream suits a small demo.

## Free-host plan

Candidate design for a future deployment, subject to checking current [Oracle Cloud Free Tier](https://www.oracle.com/cloud/free/) terms, regional capacity and account eligibility. No account, capacity, domain or free entitlement was verified.

1. Reserve one Always Free eligible VM with a persistent boot or attached block volume, within free compute, storage, network and public IP allowances. Confirm zero estimated cost before provisioning. Use a free DNS hostname from a provider such as DuckDNS pointing to the public IP. Keep DNS credentials outside Git.
2. Run one unprivileged systemd service with Uvicorn on 127.0.0.1:8000. Set TWIGGY_DB=/var/lib/twiggy/twiggy.db on the persistent volume and TWIGGY_HOST to the exact public hostname. Keep the database directory private to the service. Use SQLite online backups to separate encrypted storage within quota, and test restoration and reboot persistence.
3. Expose only ports 80 and 443 publicly, restrict SSH to the operator, and use Caddy with persistent certificate storage for automatic ACME TLS, renewal and HTTP redirect. Preserve Host, Origin and Authorization, disable proxy buffering for streaming and avoid logging credentials. Example future Caddyfile with a placeholder host:

```
food.example.org {
    reverse_proxy 127.0.0.1:8000 {
        flush_interval -1
    }
}
```

4. Add request and stream limits, especially for signup and test tokens. Verify HTTPS renewal, SSE delivery, MCP initialization, isolation and a full checkout from outside the VM. Monitor uptime and quotas through the challenge deadline. Free VMs may be reclaimed or unavailable. This plan offers no uptime guarantee and requires an approved alternative if free capacity cannot be secured.
