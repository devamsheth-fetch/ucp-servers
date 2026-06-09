# UCP demo merchant server

A small, self-contained reference store that speaks the slice of the **Universal
Commerce Protocol** (REST binding) that [`ucp-restaurant-agent`](../agents/ucp-restaurant-agent)
drives. Use it to run the agent end-to-end locally without any real merchant.

> This directory is **local-only** (git-ignored). It is the demo counterpart to
> the agent — not a deployed service.

## What it implements

| Method & path | Purpose |
|---|---|
| `GET /.well-known/ucp` | Discovery manifest (REST transport, capabilities, payment handlers) |
| `GET /catalog` | Menu / items (`id`, `name`, `price` in cents, `category`, `available`) |
| `POST /checkout-sessions` | Create a cart/session (honors `idempotency-key`) |
| `GET /checkout-sessions/{id}` | Read a session |
| `PUT /checkout-sessions/{id}` | Update line items and/or discount codes |
| `POST /checkout-sessions/{id}/payment` | Open an embedded Stripe modal (real Stripe only) |
| `POST /checkout-sessions/{id}/complete` | Pay + fulfill (`stripe` or `mock_payment_handler`) |
| `GET /reservations/availability` | Open table slots for a date / party size |
| `POST /reservations` | Book a table (`409 slot_unavailable` when taken) |

State is in-memory per process — restart to reset.

## Run

The agent's [`merchants.json`](../agents/ucp-restaurant-agent/merchants.json)
points at three local merchants:

| Menu | Port |
|---|---|
| `trattoria-north-beach` | 8090 |
| `sakura-izakaya` | 8091 |
| `casa-verde-mex` | 8092 |

Start all three:

```bash
# from this directory
uv sync
./run-all.sh          # macOS/Linux
# or
pwsh ./run-all.ps1    # Windows
```

Or one at a time:

```bash
UCP_MENU=trattoria-north-beach UCP_SERVER_PORT=8090 uv run python server.py
```

Quick check:

```bash
curl http://localhost:8090/.well-known/ucp
curl http://localhost:8090/catalog
```

## Payment

- **`mock_payment_handler`** works with zero config — `complete` with token
  `success_token` settles the order. This is the default the agent uses when its
  `DEFAULT_PAYMENT_HANDLER=mock_payment_handler`.
- **`stripe`** is real only when both `STRIPE_SECRET_KEY` and
  `STRIPE_PUBLISHABLE_KEY` are set (test keys). Then `/payment` creates an
  embedded Checkout Session and `/complete` verifies it was actually paid.
  Without those keys, the stripe paths return `503` so the agent falls back to
  the mock handler.

Install the optional Stripe dependency with `uv sync --extra stripe`.

## Add a merchant

Drop a new `menus/<name>.json` (copy an existing one) and start a process with
`UCP_MENU=<name>` on a free port, then add it to the agent's `merchants.json`.

## Config (`.env.example`)

| Var | Default | Meaning |
|---|---|---|
| `UCP_MENU` | `trattoria-north-beach` | Which `menus/*.json` to serve |
| `UCP_SERVER_PORT` | `8090` | Listen port |
| `UCP_PUBLIC_BASE_URL` | _(host header)_ | External base URL to advertise (e.g. ngrok) |
| `STRIPE_SECRET_KEY` / `STRIPE_PUBLISHABLE_KEY` | _(unset)_ | Enable real embedded Stripe |
