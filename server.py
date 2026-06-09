"""Demo UCP merchant server (REST binding).

A small, self-contained reference store that speaks the slice of the Universal
Commerce Protocol that ``ucp-restaurant-agent`` drives over its REST transport:

- ``GET  /.well-known/ucp``                      -> discovery manifest
- ``GET  /catalog``                              -> menu / items
- ``POST /checkout-sessions``                    -> create a cart/session
- ``GET  /checkout-sessions/{id}``               -> read a session
- ``PUT  /checkout-sessions/{id}``               -> update line items / discounts
- ``POST /checkout-sessions/{id}/payment``       -> open an embedded Stripe modal
- ``POST /checkout-sessions/{id}/complete``      -> pay + fulfill (stripe | mock)
- ``GET  /reservations/availability``            -> open table slots
- ``POST /reservations``                         -> book a table

State is in-memory (per process) — this is a demo, not production. Run one
process per merchant on its own port:

    UCP_MENU=trattoria-north-beach UCP_SERVER_PORT=8090 python server.py
    UCP_MENU=sakura-izakaya        UCP_SERVER_PORT=8091 python server.py
    UCP_MENU=casa-verde-mex        UCP_SERVER_PORT=8092 python server.py

Payment:
- ``mock_payment_handler`` always works (token ``success_token`` settles the
  order) so the demo runs with zero external config.
- ``stripe`` is real only when ``STRIPE_SECRET_KEY`` is set: ``/payment`` then
  creates an embedded Checkout Session and ``/complete`` verifies it was paid.
  Without the key, ``/payment`` and stripe ``/complete`` return ``503`` so the
  agent can fall back to the mock handler.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web

logger = logging.getLogger("ucp-demo-server")

UCP_VERSION = "2026-04-08"
MENUS_DIR = Path(__file__).parent / "menus"

# Optional real Stripe (test mode). Loaded lazily so the demo runs without it.
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY") or os.getenv("STRIPE_API_KEY") or ""
STRIPE_PUBLISHABLE_KEY = os.getenv("STRIPE_PUBLISHABLE_KEY") or ""


# ---------------------------------------------------------------------------
# Menu loading
# ---------------------------------------------------------------------------


def load_menu(name: str) -> dict[str, Any]:
    path = MENUS_DIR / f"{name}.json"
    if not path.exists():
        available = ", ".join(sorted(p.stem for p in MENUS_DIR.glob("*.json"))) or "(none)"
        raise SystemExit(f"Unknown UCP_MENU '{name}'. Available menus: {available}")
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Pricing helpers
# ---------------------------------------------------------------------------


def _items_by_id(menu: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(it["id"]): it for it in menu.get("items", [])}


def _price_line_items(menu: dict[str, Any], raw_line_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn ``[{item:{id}, quantity}]`` into priced line items from the catalog."""
    catalog = _items_by_id(menu)
    priced: list[dict[str, Any]] = []
    for li in raw_line_items or []:
        item = li.get("item") or {}
        iid = str(item.get("id") or li.get("item_id") or "")
        if iid not in catalog:
            raise _Problem(400, "unknown_item", f"No catalog item '{iid}'.")
        cat_item = catalog[iid]
        if not cat_item.get("available", True):
            raise _Problem(409, "item_unavailable", f"'{cat_item['name']}' is unavailable.")
        qty = max(1, int(li.get("quantity") or 1))
        priced.append(
            {
                "item": {"id": iid, "title": cat_item["name"], "price": int(cat_item["price"])},
                "quantity": qty,
            }
        )
    return priced


def _apply_discounts(
    menu: dict[str, Any], subtotal: int, codes: list[str]
) -> tuple[list[dict[str, Any]], int]:
    """Return (applied_discounts, discount_amount_cents) for the given codes."""
    available = {str(k).upper(): v for k, v in (menu.get("discounts") or {}).items()}
    applied: list[dict[str, Any]] = []
    discount_total = 0
    for raw in codes or []:
        code = str(raw).strip().upper()
        rule = available.get(code)
        if not rule:
            continue
        if rule.get("type") == "percent":
            amount = round(subtotal * float(rule.get("value", 0)) / 100.0)
        else:
            amount = int(rule.get("value", 0))
        amount = min(amount, subtotal - discount_total)
        if amount <= 0:
            continue
        discount_total += amount
        applied.append({"code": code, "label": rule.get("label", code), "amount": amount})
    return applied, discount_total


def _totals(subtotal: int, discount: int) -> list[dict[str, Any]]:
    rows = [{"type": "subtotal", "amount": subtotal}]
    if discount:
        rows.append({"type": "discount", "amount": -discount})
    rows.append({"type": "total", "amount": max(0, subtotal - discount)})
    return rows


def _session_total(session: dict[str, Any]) -> int:
    for row in session.get("totals", []):
        if row.get("type") == "total":
            return int(row.get("amount") or 0)
    return 0


def _recompute(menu: dict[str, Any], session: dict[str, Any]) -> None:
    subtotal = sum(int(li["item"]["price"]) * int(li["quantity"]) for li in session["line_items"])
    codes = session.get("discount_codes") or []
    applied, discount = _apply_discounts(menu, subtotal, codes)
    session["totals"] = _totals(subtotal, discount)
    session["discounts"] = {"codes": codes, "applied": applied}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class _Problem(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def response(self) -> web.Response:
        return web.json_response({"error": {"code": self.code, "message": self.message}}, status=self.status)


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _base_url(request: web.Request) -> str:
    cfg = request.app["public_base_url"]
    if cfg:
        return cfg.rstrip("/")
    host = request.headers.get("Host") or f"localhost:{request.app['port']}"
    return f"http://{host}"


async def manifest(request: web.Request) -> web.Response:
    menu = request.app["menu"]
    base = _base_url(request)
    handlers = [{"id": "mock_payment_handler", "kind": "mock"}]
    if request.app["stripe_enabled"]:
        handlers.insert(0, {"id": "stripe", "kind": "stripe"})
    body = {
        "merchant": {"name": menu["merchant"]["name"], "id": menu["merchant"].get("id")},
        "ucp": {
            "version": UCP_VERSION,
            "services": {
                "dev.ucp.shopping": {
                    "version": UCP_VERSION,
                    "rest": {"schema": "https://ucp.dev/openapi.json", "endpoint": base + "/"},
                }
            },
            "capabilities": [
                {"name": "dev.ucp.shopping.catalog"},
                {"name": "dev.ucp.shopping.checkout"},
                {"name": "dev.ucp.shopping.discount"},
                {"name": "dev.ucp.shopping.fulfillment"},
                {"name": "dev.ucp.reservation"},
            ],
        },
        "payment": {"handlers": handlers},
    }
    return web.json_response(body)


async def catalog(request: web.Request) -> web.Response:
    menu = request.app["menu"]
    items = [
        {
            "id": it["id"],
            "name": it["name"],
            "price": int(it["price"]),
            "currency": menu["merchant"].get("currency", "USD"),
            "category": it.get("category"),
            "available": bool(it.get("available", True)),
        }
        for it in menu.get("items", [])
    ]
    return web.json_response({"merchant": {"name": menu["merchant"]["name"]}, "items": items})


def _public_session(session: dict[str, Any]) -> dict[str, Any]:
    """The session view returned to the agent (drops server-only fields)."""
    return {
        "id": session["id"],
        "status": session["status"],
        "currency": session["currency"],
        "line_items": session["line_items"],
        "totals": session["totals"],
        "discounts": session.get("discounts", {"codes": [], "applied": []}),
        "links": session.get("links", []),
    }


async def create_session(request: web.Request) -> web.Response:
    menu = request.app["menu"]
    sessions = request.app["sessions"]
    idem = request.headers.get("idempotency-key")
    if idem and idem in request.app["idempotency"]:
        return web.json_response(_public_session(sessions[request.app["idempotency"][idem]]))
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    try:
        line_items = _price_line_items(menu, payload.get("line_items") or [])
    except _Problem as exc:
        return exc.response()
    sid = "cs_" + uuid.uuid4().hex
    session = {
        "id": sid,
        "status": "ready",
        "currency": (payload.get("currency") or menu["merchant"].get("currency") or "USD").upper(),
        "line_items": line_items,
        "discount_codes": list((payload.get("discounts") or {}).get("codes") or []),
        "buyer": payload.get("buyer") or {},
        "links": [],
        "created_at": time.time(),
    }
    _recompute(menu, session)
    sessions[sid] = session
    if idem:
        request.app["idempotency"][idem] = sid
    logger.info("created session %s (%d items)", sid, len(line_items))
    return web.json_response(_public_session(session))


def _get_session(request: web.Request) -> dict[str, Any]:
    sid = request.match_info["sid"]
    session = request.app["sessions"].get(sid)
    if not session:
        raise _Problem(404, "session_not_found", f"No checkout session '{sid}'.")
    return session


async def get_session(request: web.Request) -> web.Response:
    try:
        session = _get_session(request)
    except _Problem as exc:
        return exc.response()
    return web.json_response(_public_session(session))


async def update_session(request: web.Request) -> web.Response:
    menu = request.app["menu"]
    try:
        session = _get_session(request)
        payload = await request.json()
        if "line_items" in payload:
            session["line_items"] = _price_line_items(menu, payload.get("line_items") or [])
        if "discounts" in payload:
            session["discount_codes"] = list((payload.get("discounts") or {}).get("codes") or [])
        _recompute(menu, session)
    except _Problem as exc:
        return exc.response()
    except Exception:
        return _Problem(400, "bad_request", "Invalid update payload.").response()
    return web.json_response(_public_session(session))


async def create_payment(request: web.Request) -> web.Response:
    """Open an embedded Stripe Checkout Session for the cart."""
    if not request.app["stripe_enabled"]:
        return _Problem(503, "stripe_unavailable", "Stripe is not configured on this merchant.").response()
    try:
        session = _get_session(request)
    except _Problem as exc:
        return exc.response()

    import stripe  # type: ignore

    stripe.api_key = STRIPE_SECRET_KEY
    amount = _session_total(session)
    base = _base_url(request)
    try:
        checkout = stripe.checkout.Session.create(
            ui_mode="embedded",
            mode="payment",
            line_items=[
                {
                    "price_data": {
                        "currency": session["currency"].lower(),
                        "product_data": {"name": li["item"]["title"]},
                        "unit_amount": int(li["item"]["price"]),
                    },
                    "quantity": int(li["quantity"]),
                }
                for li in session["line_items"]
            ],
            return_url=base + "/pay/return?session_id={CHECKOUT_SESSION_ID}",
        )
    except Exception as exc:  # pragma: no cover - network/stripe errors
        logger.warning("stripe session create failed: %s", exc)
        return _Problem(502, "stripe_error", "Could not start Stripe checkout.").response()

    session["status"] = "requires_payment"
    session["stripe_checkout_id"] = checkout["id"]
    return web.json_response(
        {
            "checkout_session_id": session["id"],
            "status": "requires_payment",
            "stripe": {
                "ui_mode": "embedded",
                "publishable_key": STRIPE_PUBLISHABLE_KEY,
                "client_secret": checkout["client_secret"],
                "checkout_session_id": checkout["id"],
                "amount_cents": amount,
                "currency": session["currency"],
            },
        }
    )


def _settle(session: dict[str, Any]) -> dict[str, Any]:
    session["status"] = "completed"
    order_id = "ord_" + uuid.uuid4().hex[:12]
    session["order"] = {"order_id": order_id, "pos_order_id": order_id, "status": "confirmed"}
    return session["order"]


async def complete_session(request: web.Request) -> web.Response:
    try:
        session = _get_session(request)
        payload = await request.json()
    except _Problem as exc:
        return exc.response()
    except Exception:
        payload = {}

    payment = payload.get("payment") or {}
    handler = str(payment.get("handler_id") or "stripe")
    token = payment.get("token")

    if session.get("status") == "completed" and session.get("order"):
        return web.json_response({"status": "completed", "order": session["order"], **_public_session(session)})

    if handler == "mock_payment_handler":
        if token != "success_token":
            return web.json_response(
                {"status": "requires_payment", "error": {"code": "payment_failed", "message": "Bad mock token."}},
                status=402,
            )
        order = _settle(session)
        return web.json_response({"status": "completed", "order": order, **_public_session(session)})

    if handler == "stripe":
        if not request.app["stripe_enabled"]:
            return _Problem(503, "stripe_unavailable", "Stripe is not configured.").response()
        checkout_id = session.get("stripe_checkout_id")
        if not checkout_id:
            return web.json_response(
                {"status": "requires_payment", "error": {"code": "payment_pending", "message": "No payment started."}},
                status=402,
            )
        import stripe  # type: ignore

        stripe.api_key = STRIPE_SECRET_KEY
        try:
            checkout = stripe.checkout.Session.retrieve(checkout_id)
        except Exception:  # pragma: no cover
            return web.json_response(
                {"status": "requires_payment", "error": {"code": "payment_pending", "message": "Could not verify."}},
                status=402,
            )
        if checkout.get("payment_status") == "paid" or checkout.get("status") == "complete":
            order = _settle(session)
            return web.json_response({"status": "completed", "order": order, **_public_session(session)})
        return web.json_response(
            {"status": "requires_payment", "error": {"code": "payment_pending", "message": "Payment not received."}},
            status=402,
        )

    return _Problem(400, "unknown_handler", f"Unsupported payment handler '{handler}'.").response()


# ---------------------------------------------------------------------------
# Reservations
# ---------------------------------------------------------------------------

_SLOT_TIMES = ["17:00", "17:30", "18:00", "18:30", "19:00", "19:30", "20:00", "20:30", "21:00"]


async def reservation_availability(request: web.Request) -> web.Response:
    date = request.query.get("date", "")
    party_size = int(request.query.get("party_size") or 2)
    booked = request.app["reservations_booked"].get(date, set())
    slots = [
        {"time": t, "available": t not in booked and not (party_size > 6 and t in {"19:00", "19:30", "20:00"})}
        for t in _SLOT_TIMES
    ]
    return web.json_response({"date": date, "party_size": party_size, "slots": slots})


async def create_reservation(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    date = str(payload.get("date") or "")
    rtime = str(payload.get("time") or "")
    party_size = int(payload.get("party_size") or 2)
    booked = request.app["reservations_booked"].setdefault(date, set())
    if rtime in booked or (party_size > 6 and rtime in {"19:00", "19:30", "20:00"}):
        alts = [t for t in _SLOT_TIMES if t not in booked][:3]
        return web.json_response(
            {"error": {"code": "slot_unavailable", "message": f"{rtime} on {date} is taken."}, "alternatives": alts},
            status=409,
        )
    booked.add(rtime)
    rid = "res_" + uuid.uuid4().hex[:10]
    return web.json_response(
        {
            "id": rid,
            "reservation_id": rid,
            "status": "confirmed",
            "date": date,
            "time": rtime,
            "party_size": party_size,
            "guest_name": payload.get("guest_name"),
            "special_requests": payload.get("special_requests"),
        }
    )


async def index(request: web.Request) -> web.Response:
    menu = request.app["menu"]
    return web.json_response(
        {
            "name": menu["merchant"]["name"],
            "ucp": "/.well-known/ucp",
            "catalog": "/catalog",
            "stripe_enabled": request.app["stripe_enabled"],
        }
    )


def build_app(menu_name: str, port: int, public_base_url: str = "") -> web.Application:
    menu = load_menu(menu_name)
    app = web.Application()
    app["menu"] = menu
    app["port"] = port
    app["public_base_url"] = public_base_url
    app["stripe_enabled"] = bool(STRIPE_SECRET_KEY and STRIPE_PUBLISHABLE_KEY)
    app["sessions"] = {}
    app["idempotency"] = {}
    app["reservations_booked"] = {}

    app.router.add_get("/", index)
    app.router.add_get("/.well-known/ucp", manifest)
    app.router.add_get("/catalog", catalog)
    app.router.add_post("/checkout-sessions", create_session)
    app.router.add_get("/checkout-sessions/{sid}", get_session)
    app.router.add_put("/checkout-sessions/{sid}", update_session)
    app.router.add_post("/checkout-sessions/{sid}/payment", create_payment)
    app.router.add_post("/checkout-sessions/{sid}/complete", complete_session)
    app.router.add_get("/reservations/availability", reservation_availability)
    app.router.add_post("/reservations", create_reservation)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    menu_name = os.getenv("UCP_MENU", "trattoria-north-beach")
    port = int(os.getenv("UCP_SERVER_PORT", "8090"))
    public_base_url = os.getenv("UCP_PUBLIC_BASE_URL", "")
    app = build_app(menu_name, port, public_base_url)
    logger.info(
        "UCP demo server: menu=%s port=%d stripe=%s",
        menu_name,
        port,
        "on" if app["stripe_enabled"] else "off (mock_payment_handler only)",
    )
    web.run_app(app, host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
