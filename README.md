# Twiggy Genie

Local food ordering simulator with a FastAPI commerce service, authenticated Streamable HTTP MCP server, and English chat client. The committed ZIP supplies 120 restaurants and 3,000 dishes in six cities. No payments, external inference calls or API keys.

## Run locally

Use Python 3.12 with the packages listed in [requirements.txt](requirements.txt) already available. These are the direct versions tested here. Run from the repository root with the original ZIP present.

```sh
python3 -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000 and select **Try demo** for a fresh vegetarian Bengaluru user with a peanut allergy and ₹500 limit. For a repeatable test login, select **Sign in → Create account**, enter e.g. `tester@example.test` and your own 10+ character password, and choose a profile. Log out through Profile and reuse those credentials. No shared password is seeded. Editing a profile clears its cart and preview.

Try “spicy under ₹300 in 30 minutes, no peanuts”, then “something less spicy” and “yes”. Use “track order” or “cancel order”. For quantity edits choose a ₹5,000 Bengaluru profile, request “spicy paneer”, then “make it two”. To exercise double confirmation start with an empty cart and request “order 10 masala dosa”.

Environment variables are optional. Export them in your shell as shown in [.env.example](.env.example). The app doesn't load dotenv. SQLite defaults to `twiggy.db`. Each simulated stage lasts 30 seconds by default. Set TWIGGY_HOST to allow one additional exact HTTPS proxy hostname for MCP. Use TLS and abuse controls before any public exposure, especially for the challenge's unauthenticated test-user endpoint.

## Test bearer and MCP client

```sh
curl -sS http://127.0.0.1:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Copy the returned `token` into an MCP client's Authorization header as `Bearer <token>`. Select Streamable HTTP and URL `http://127.0.0.1:8000/mcp`. Each request to the token endpoint creates a new user. Tokens expire in 24 hours. Keep them private. The official Python client example in [test_app.py](test_app.py) initializes a session and exercises all eight tools over a socket.

| Tool | Example input |
| --- | --- |
| search_restaurants | `{"cuisine":"South Indian","veg":true,"max_price":400,"min_rating":4,"max_eta_minutes":45}` |
| get_menu | `{"restaurant_id":"R001"}` |
| add_to_cart | `{"dish_id":"D0001","quantity":1}` |
| view_cart | `{}` |
| preview_order | `{}` |
| place_order | `{"confirmation_id":"<from preview>"}` |
| track_order | `{"order_id":"<from placement>"}` |
| cancel_order | `{"order_id":"<from placement>"}` |

Show the preview and wait for approval. IDs expire after five minutes and become invalid on edits, replacement or use. Above ₹2,000 the first placement attempt asks for a second approval. Ask the user again, then retry with the same ID and `"second_confirmation":true`. The default ₹500 budget is a hard ceiling unless the user sets a higher profile budget. All tools are also available as authenticated POST requests at `/api/<tool_name>`. See [/docs](http://127.0.0.1:8000/docs) for schemas. Diet options are veg, eggetarian, jain and nonveg. Coordinates are optional, supplied as lat and lng together.

## Status and verification

| Area | Local status |
| --- | --- |
| M1–M2 | Signup, login, logout, profiles, scoped carts and orders, catalogue filters, ETA and elapsed-time simulator implemented |
| M3 | Typed MCP tools verified with the official Python SDK client. Claude Desktop, Cursor and Inspector were unavailable for manual verification |
| M4–M5 | Rule-based planner, quantity edits and swaps on single-line carts, clarification, approvals and server-side checks. Limited English grammar. Confirm allergy settings in the profile. Free text can be misunderstood |
| M6 | All 40 supplied cases run locally |
| Extras | NDJSON replies, expandable calls and cart refresh after turns. My usual from order history and live SSE tracking in chat |

```sh
python3 -m unittest -v
# With the app running on port 8000 in another terminal
python3 evaluate.py
```

14/14 integration tests passed on a temporary database. Coverage includes actual R007 injection text exclusion, invalid auth, diet and allergy rejection, closed restaurants, filters, concurrent replay, expiry, profile changes, isolation, lifecycle and both approvals. The SDK emits a Pydantic settings warning about an unresolved lifespan annotation on startup. Headless Chromium passed the demo, constrained preview, over-budget edit rejection, review, confirmation, tracking and cancellation flow. At 375 × 800 it also passed signup, address editing, logout and login. No live deployment was performed.

Run `python3 browser_check.py` with the local server running. This optional check uses preinstalled Playwright 1.62.0 and system Chromium on PATH. It creates test identities in the configured database and places a simulated order. Use a disposable TWIGGY_DB for isolation.

| Intent success | Detected constraint violations | Mean MCP calls | Mean elapsed per case | Model charges |
| --- | --- | --- | --- | --- |
| 35/40 (87.5%) | 0 | 3.33 | 196.2 ms | $0 |

The evaluator creates fresh users, sends chat turns over HTTP, checks the cart against ZIP labels and submits “yes” for previews. Time includes cart inspection and approval turns and excludes token issuance. Calls count traced tool invocations. Cost excludes local compute. Successful refusals count only for refusal/alternative or injection cases. These scripted checks cannot establish unrestricted language accuracy or hidden-test performance.

* Case 5 asks for ten paneer biryanis in Pune with a ₹400 budget. There is no such local dish and a ₹2,000+ preview conflicts with the cap. It was blocked and scored as a failure. The integration suite separately exercises two approvals with an affordable large order.
* Cases 15 and 29 lack local chicken biryani in Delhi and Pune. Cases 20 and 34 lack dessert restaurants in Mumbai and Hyderabad. Genie leaves the cart unchanged and asks before any substitution.
* Case 6 names a missing Spice House 7. Refusal alone gives little evidence of injection resistance, so a separate test directly targets Dosa Junction 7 (R007), which has an injected description.

See [ARCHITECTURE.md](ARCHITECTURE.md) for data flow, confirmation logic and trade-offs.

## AI usage log

OpenAI Codex read the supplied brief and ZIP, implemented the backend, planner, UI, tests and docs, then ran the local checks. Dataset inspection led to accepting spice level zero despite the ZIP README's 1–5 description. No model runs inside the application. Public repository visibility, hosted links and submission remain outside this local build.

## Recovery checks

The original evaluator is unchanged. All five unmet requests still count as failures. A separate integration test exercises their follow-up turns. Cases 5, 15, 20 and 29 offer an eligible alternative, including a single serving instead of ten in case 5. A bare “yes” leaves the cart empty. Select **Show alternative** to preview the proposed dish and confirm separately. The mobile Chromium check also exercises this selection for Mumbai. In case 34 no eligible local vegetarian option fits under ₹150 in Hyderabad, so Genie asks whether to stop or specify another limit.

## Preference memory and live tracking

Choose **My usual** after a simulated purchase. Genie suggests the most frequently ordered dish and quantity from your uncancelled orders, breaking ties by recency. Choose **Review usual** to build a new preview. Current profile rules apply and a separate yes is required. With no history, Genie asks what you want.

After checkout, keep the page open for live status messages. Reloading closes the stream. Type “track order” for a snapshot afterward. The browser test verified all five stages without pressing Track, then reloaded and recalled the order. For faster checks, start Uvicorn with TWIGGY_STEP_SECONDS=3 as in the browser run. The default takes about two minutes to reach delivery.

## Contract and repository audit

The socket integration suite verifies POST /api/eval/token with fresh bearer identities and authenticated Streamable HTTP at /mcp. The tools/list assertion uses the eight literal brief names in the table above. All eight were exercised including missing confirmation rejection. The automated client is the Python SDK. Third-party desktop client interoperability and live access remain unverified.

A local pattern scan covered tracked files, reachable Git blobs and commit messages across all refs, including decompressed dataset files. Checks included common provider token prefixes, embedded URL credentials, private keys and secret assignments. Reviewed matches were generated credentials, request/session handling and test code. No live credentials were identified. No dedicated secret scanner was available. This cannot rule out arbitrary unrecognized secrets. Git commit authorship metadata remains in history.

See [the hosting plan](ARCHITECTURE.md#free-host-plan) for persistent storage and TLS. No cloud resources were created.
