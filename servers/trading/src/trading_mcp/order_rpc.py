"""Types and local client for the authenticated Trading Server order RPC."""

import json
from pathlib import Path
import socket
from typing import Annotated

from pydantic import Field

from .rpc_client import RpcError

Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]


class OrderClient:
    def __init__(self, path: Path):
        self.path = path

    def call(self, method, *args, retry=False):
        message = {"method": method, "args": args}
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
