"""A small MCP server to try approvals with. Orders live in memory."""

import os
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult
from pydantic import BaseModel, StrictInt


class CrmServer(MCPServer):
    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context | None = None
    ) -> CallToolResult | InputRequiredResult:
        # History compares the original arguments. MCP would silently drop extra fields.
        if name == "refund_order" and arguments.keys() - {"order_id", "amount_eur"}:
            raise ToolError("A refund accepts only order_id and amount_eur")
        return await super().call_tool(name, arguments, context)


class Order(BaseModel):
    id: str
    customer: str
    amount_eur: int
    refunded_eur: int = 0


ORDERS = {
    order.id: order
    for order in (
        Order(id="A-1001", customer="Lena Brandt", amount_eur=120),
        Order(id="A-1002", customer="Omar Haddad", amount_eur=45),
    )
}
server = CrmServer("crm")


@server.tool()
def find_order(order_id: str) -> Order:
    """Find an order by its id."""
    return ORDERS[order_id]


@server.tool()
def refund_order(order_id: str, amount_eur: StrictInt) -> Order:
    """Send money back for an order. Supply only order_id and an integer amount_eur."""
    order = ORDERS[order_id]
    if not 0 < amount_eur <= order.amount_eur - order.refunded_eur:
        raise ValueError("The amount is larger than what is left of the order")
    order.refunded_eur += amount_eur
    print(f"refunded {amount_eur} EUR of {order_id}", flush=True)
    return order


if __name__ == "__main__":
    server.run("streamable-http", host=os.environ.get("HOST", "127.0.0.1"), port=9000)
