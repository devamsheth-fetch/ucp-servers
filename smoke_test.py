"""In-process smoke test for the demo UCP server (no port binding).

Exercises the exact REST contract the ucp-restaurant-agent drives:
manifest -> catalog -> create/update session -> mock complete -> reservations.
Run: uv run python smoke_test.py
"""

from __future__ import annotations

import asyncio

from aiohttp.test_utils import TestClient, TestServer

from server import build_app


async def main() -> None:
    app = build_app("trattoria-north-beach", 8090)
    async with TestClient(TestServer(app)) as client:
        # 1) manifest
        r = await client.get("/.well-known/ucp")
        assert r.status == 200, r.status
        man = await r.json()
        assert man["ucp"]["services"]["dev.ucp.shopping"]["rest"]["endpoint"]
        caps = [c["name"] for c in man["ucp"]["capabilities"]]
        assert "dev.ucp.shopping.checkout" in caps
        handler_ids = [h["id"] for h in man["payment"]["handlers"]]
        assert "mock_payment_handler" in handler_ids
        print("manifest OK:", man["merchant"]["name"], "handlers:", handler_ids)

        # 2) catalog
        r = await client.get("/catalog")
        cat = await r.json()
        first = cat["items"][0]
        assert {"id", "name", "price", "currency", "available"} <= set(first)
        print("catalog OK:", len(cat["items"]), "items; e.g.", first["id"], first["price"])

        # 3) create session (agent sends [{item:{id}, quantity}])
        r = await client.post(
            "/checkout-sessions",
            json={"currency": "USD", "line_items": [{"item": {"id": "margherita"}, "quantity": 2}]},
            headers={"idempotency-key": "smoke-1"},
        )
        assert r.status == 200, (r.status, await r.text())
        sess = await r.json()
        sid = sess["id"]
        li = sess["line_items"][0]
        assert li["item"]["title"] and li["item"]["price"] and li["quantity"] == 2
        total = next(t["amount"] for t in sess["totals"] if t["type"] == "total")
        assert total == li["item"]["price"] * 2
        print("create OK:", sid, "total", total)

        # idempotency replays same session
        r = await client.post(
            "/checkout-sessions",
            json={"currency": "USD", "line_items": [{"item": {"id": "margherita"}, "quantity": 2}]},
            headers={"idempotency-key": "smoke-1"},
        )
        assert (await r.json())["id"] == sid
        print("idempotency OK")

        # 4) update: add an item + apply a discount code
        r = await client.put(
            f"/checkout-sessions/{sid}",
            json={
                "line_items": [
                    {"item": {"id": "margherita"}, "quantity": 2},
                    {"item": {"id": "tiramisu"}, "quantity": 1},
                ],
                "discounts": {"codes": ["WELCOME10"]},
            },
        )
        sess = await r.json()
        applied = sess["discounts"]["applied"]
        assert applied and applied[0]["code"] == "WELCOME10", sess["discounts"]
        print("update+discount OK: applied", applied[0]["code"], applied[0]["amount"])

        # 5) stripe payment unavailable -> 503 (agent falls back to mock)
        r = await client.post(f"/checkout-sessions/{sid}/payment", json={})
        assert r.status == 503, r.status
        print("payment 503 (no stripe) OK")

        # 6) complete via mock_payment_handler
        r = await client.post(
            f"/checkout-sessions/{sid}/complete",
            json={"payment": {"handler_id": "mock_payment_handler", "token": "success_token"}},
        )
        assert r.status == 200, (r.status, await r.text())
        done = await r.json()
        assert done["status"] == "completed" and done["order"]["order_id"]
        print("complete OK:", done["order"]["order_id"])

        # bad mock token -> 402 payment_failed
        r2 = await client.post(
            "/checkout-sessions",
            json={"line_items": [{"item": {"id": "diavola"}, "quantity": 1}]},
        )
        sid2 = (await r2.json())["id"]
        r2 = await client.post(
            f"/checkout-sessions/{sid2}/complete",
            json={"payment": {"handler_id": "mock_payment_handler", "token": "nope"}},
        )
        assert r2.status == 402 and (await r2.json())["error"]["code"] == "payment_failed"
        print("bad token 402 OK")

        # 7) reservations
        r = await client.get("/reservations/availability?date=2026-06-10&party_size=2")
        slots = (await r.json())["slots"]
        assert any(s["available"] for s in slots)
        print("availability OK:", sum(1 for s in slots if s["available"]), "open slots")

        r = await client.post(
            "/reservations",
            json={"date": "2026-06-10", "time": "19:00", "party_size": 2, "guest_name": "Sam"},
        )
        res = await r.json()
        assert res["status"] == "confirmed" and res["id"]
        print("reservation OK:", res["id"])

        # double-book same slot -> 409
        r = await client.post(
            "/reservations",
            json={"date": "2026-06-10", "time": "19:00", "party_size": 2},
        )
        assert r.status == 409 and (await r.json())["error"]["code"] == "slot_unavailable"
        print("double-book 409 OK")

    print("\nALL SMOKE CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
