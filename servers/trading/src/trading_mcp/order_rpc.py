"""Types and local client for the authenticated Trading Server order RPC."""

import json
from pathlib import Path
import socket
from typing import Annotated, Literal

from pydantic import Field, StrictBool

from .config import Strict
from .rpc_client import RpcError

Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
Exact = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,12})?$")]


class Venue(Strict):
    gateway: Label
    account: Label


class OrderIntent(Venue):
    vt_symbol: Label
    direction: Literal["LONG", "SHORT"]
    offset: Literal["NONE", "OPEN", "CLOSE"]
    order_type: Literal["LIMIT"]
    price: Exact
    volume: Exact
    time_in_force: Literal["DAY", "GTC", "GTX"]
    post_only: StrictBool
    reduce_only: StrictBool
    client_order_id: Label


class CancelIntent(Venue):
    vt_orderid: Label
    client_order_id: Label


class Approval(Strict):
    expires: int
    signature: str = Field(min_length=88, max_length=88)


class OrderClient:
    def __init__(self, path: Path):
        self.path = path

    def call(self, method, payload, token, approval=None):
        message = {
            "action": method, "payload": payload.model_dump(), "actor": token.subject,
            "scopes": token.scopes, "expires": token.expires_at,
            "approval": approval.model_dump() if approval is not None else None,
        }
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(6)
                client.connect(str(self.path))
                client.sendall((json.dumps(message) + "\n").encode())
                with client.makefile("rb") as stream:
                    body = stream.readline(65537)
                if len(body) > 65536 or not body.endswith(b"\n"):
                    raise ValueError
                response = json.loads(body)
                if not isinstance(response, dict):
                    raise ValueError
                return response
        except (OSError, ValueError):
            raise RpcError("ORDER_RPC_UNAVAILABLE") from None
