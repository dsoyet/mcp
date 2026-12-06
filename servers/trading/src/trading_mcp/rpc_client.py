from dataclasses import dataclass
from typing import Any


@dataclass
class RpcError(Exception):
    code: str

    def __str__(self):
        return self.code


class PhaseOneClient:
    """Use vn.py's native RPC wire implementation with a fresh REQ per operation."""

    def __init__(self, address: str, timeout_ms: int):
        self.address = address
        self.timeout_ms = timeout_ms

    def call(self, name: str, *args: Any, retry: bool = False) -> Any:
        for attempt in range(2 if retry else 1):
            try:
                return self._call(name, args)
            except RpcError as exc:
                if exc.code != "RPC_TIMEOUT" or attempt or not retry:
                    raise

    def _call(self, name, args):
        from vnpy.rpc import RpcClient
        from vnpy.rpc.client import RemoteException
        import zmq

        # No subscriber thread is needed: each MCP query reads a fresh OMS snapshot.
        client = RpcClient()
        try:
            client._socket_req.connect(self.address)
            return getattr(client, name)(*args, timeout=self.timeout_ms)
        except RemoteException as exc:
            message = str(exc)
            if message.startswith("Timeout of "):
                raise RpcError("RPC_TIMEOUT") from None
            if "UNKNOWN_GATEWAY" in message:
                raise RpcError("GATEWAY_NOT_CONFIGURED") from None
            if "NotImplementedError" in message:
                raise RpcError("UNSUPPORTED") from None
            if f"KeyError: '{name}'" in message:
                raise RpcError("RPC_METHOD_UNAVAILABLE") from None
            raise RpcError("RPC_REJECTED") from None
        except (ValueError, TypeError, ImportError, AttributeError):
            raise RpcError("RPC_DATA_INCOMPATIBLE") from None
        except zmq.ZMQError:
            raise RpcError("RPC_UNAVAILABLE") from None
        finally:
            client._context.destroy(linger=0)
