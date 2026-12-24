"""A small MCP server to try approvals with. Orders live in memory."""

import os

from mcp.server import MCPServer
from pydantic import BaseModel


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
server = MCPServer("crm")


@server.tool()
def find_order(order_id: str) -> Order:
    """Find an order by its id."""
    return ORDERS[order_id]


@server.tool()
def refund_order(order_id: str, amount_eur: int) -> Order:
    """Send money back for an order."""
    order = ORDERS[order_id]
    if not 0 < amount_eur <= order.amount_eur - order.refunded_eur:
        raise ValueError("The amount is larger than what is left of the order")
    order.refunded_eur += amount_eur
    print(f"refunded {amount_eur} EUR of {order_id}", flush=True)
    return order


if __name__ == "__main__":
    server.run("streamable-http", host=os.environ.get("HOST", "127.0.0.1"), port=9000)
