"""A small MCP server to try approvals with. Orders live in memory."""

import os
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.tools import Tool
from pydantic import BaseModel, BeforeValidator, StrictInt

# JSON Schema and PostgreSQL both treat 20.0 as the same integer as 20.
WholeEuros = Annotated[
    StrictInt, BeforeValidator(lambda n: int(n) if isinstance(n, float) and n.is_integer() else n)
]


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


def find_order(order_id: str) -> Order:
    """Find an order by its id."""
    return ORDERS[order_id]


def refund_order(order_id: str, amount_eur: WholeEuros) -> Order:
    """Send money back for an order."""
    order = ORDERS[order_id]
    if not 0 < amount_eur <= order.amount_eur - order.refunded_eur:
        raise ValueError("The amount is larger than what is left of the order")
    order.refunded_eur += amount_eur
    print(f"refunded {amount_eur} EUR of {order_id}", flush=True)
    return order


# The SDK otherwise discards extra fields that distinguish two approval requests.
refund = Tool.from_function(refund_order)
arguments = refund.fn_metadata.arg_model
arguments.model_config["extra"] = "forbid"
arguments.model_rebuild(force=True)
refund.parameters = arguments.model_json_schema()
server = MCPServer("crm", tools=[Tool.from_function(find_order), refund])


if __name__ == "__main__":
    server.run("streamable-http", host=os.environ.get("HOST", "127.0.0.1"), port=9000)
