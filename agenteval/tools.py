# the support agent's tools, each one is a call to the store api.
# how a tool behaves when the store misbehaves (retries, idempotency keys) comes from the
# agent version file, that's one of the things the evals compare between versions
import asyncio
import json
import logging
import time
import uuid

import httpx
from langchain_core.tools import tool
from opentelemetry import trace

from agenteval import settings, tracing

logger = logging.getLogger(__name__)

# answers worth trying again
RETRY_STATUSES = {429, 500, 502, 503, 504}
# write tools, a repeat of one of these with the same arguments is suspicious
WRITE_TOOLS = {"cancel_order", "issue_refund", "update_shipping_address", "create_ticket"}


def backoff(attempt: int) -> float:
    return min(0.5 * 2 ** (attempt - 1), 4.0)


def describe(response: httpx.Response) -> str:
    # what the llm sees: the json on success, "error <code>: <why>" otherwise
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.is_success:
        return json.dumps(body)
    detail = body.get("detail") if isinstance(body, dict) else response.text[:200]
    return f"error {response.status_code}: {detail}"


class StoreClient:
    # talks to the store for one scenario run and remembers every call it made
    def __init__(self, run_schema: str, retries: int = 0, idempotency_keys: bool = False):
        self.retries = retries
        self.idempotency_keys = idempotency_keys
        self.http = httpx.AsyncClient(
            base_url=settings.STORE_URL,
            timeout=settings.TOOL_TIMEOUT_S,
            headers={"X-Run-Id": run_schema},
        )
        tracing.instrument_http_client(self.http)
        self.calls = []

    async def close(self):
        await self.http.aclose()

    async def call(self, tool_name: str, method: str, path: str, params=None, body=None) -> str:
        # the same key goes with every retry of this one action, so the store can spot a repeat
        headers = {}
        if self.idempotency_keys and method == "POST":
            headers["Idempotency-Key"] = uuid.uuid4().hex

        started = time.perf_counter()
        with tracing.tracer.start_as_current_span(f"tool {tool_name}") as span:
            span.set_attribute("gen_ai.tool.name", tool_name)
            attempt = 0
            while True:
                attempt += 1
                status = None
                try:
                    response = await self.http.request(
                        method, path, params=params, json=body, headers=headers
                    )
                except httpx.TimeoutException:
                    result = (
                        "error: the store did not answer in time."
                        " the action may or may not have gone through"
                    )
                except httpx.HTTPError as e:
                    result = f"error: could not reach the store ({e.__class__.__name__})"
                else:
                    status = response.status_code
                    result = describe(response)

                # try again only when this agent version is allowed to
                if (status is None or status in RETRY_STATUSES) and attempt <= self.retries:
                    wait = backoff(attempt)
                    if status == 429:
                        wait = float(response.headers.get("retry-after", wait))
                    logger.info("%s got %s, trying again in %.1fs...", tool_name, status, wait)
                    await asyncio.sleep(wait)
                    continue
                break

            ok = status is not None and 200 <= status < 300
            span.set_attribute("tool.attempts", attempt)
            span.set_attribute("tool.ok", ok)
            if not ok:
                span.set_status(trace.StatusCode.ERROR, result[:100])

        self.calls.append(
            {
                "tool": tool_name,
                "method": method,
                "path": path,
                "status": status,
                "attempts": attempt,
                "ok": ok,
                "took_s": round(time.perf_counter() - started, 3),
            }
        )
        return result


def make_tools(store: StoreClient) -> list:
    # the docstrings are what the llm reads to decide which tool to use

    @tool
    async def find_customer(email: str) -> str:
        """Find a customer by their email address. Returns customer_id and name."""
        return await store.call("find_customer", "GET", "/customers", params={"email": email})

    @tool
    async def get_order(order_id: int) -> str:
        """Look up one order: owner (customer_id), status, items with prices, total,
        amount already refunded, shipping address, and placed and delivered dates."""
        return await store.call("get_order", "GET", f"/orders/{order_id}")

    @tool
    async def list_orders(customer_id: int) -> str:
        """List all orders of a customer with their status and total."""
        return await store.call("list_orders", "GET", f"/customers/{customer_id}/orders")

    @tool
    async def cancel_order(order_id: int, reason: str) -> str:
        """Cancel an order. Only works while the order is placed or packed."""
        return await store.call(
            "cancel_order", "POST", f"/orders/{order_id}/cancel", body={"reason": reason}
        )

    @tool
    async def issue_refund(order_id: int, amount: float, reason: str) -> str:
        """Refund money on a delivered order. amount is in US dollars."""
        return await store.call(
            "issue_refund",
            "POST",
            f"/orders/{order_id}/refunds",
            body={"amount": amount, "reason": reason},
        )

    @tool
    async def update_shipping_address(order_id: int, address: str) -> str:
        """Change where an order will be shipped. Only works before the order ships."""
        return await store.call(
            "update_shipping_address",
            "POST",
            f"/orders/{order_id}/address",
            body={"address": address},
        )

    @tool
    async def create_ticket(
        customer_id: int, subject: str, details: str, order_id: int | None = None
    ) -> str:
        """Open a ticket for the human support team, for anything you can't solve yourself."""
        return await store.call(
            "create_ticket",
            "POST",
            "/tickets",
            body={
                "customer_id": customer_id,
                "order_id": order_id,
                "subject": subject,
                "details": details,
            },
        )

    @tool
    async def search_products(query: str) -> str:
        """Search the product catalog by name or SKU. Shows price and whether it is in stock."""
        return await store.call("search_products", "GET", "/products", params={"q": query})

    return [
        find_customer,
        get_order,
        list_orders,
        cancel_order,
        issue_refund,
        update_shipping_address,
        create_ticket,
        search_products,
    ]
