from dataclasses import dataclass
from typing import Any

QUERY_ERRORS = {
    "COMMISSION_UNSUPPORTED", "COMMISSION_NOT_READY", "COMMISSION_TIMEOUT",
    "COMMISSION_REJECTED", "COMMISSION_INVALID_RESPONSE", "COMMISSION_RATE_LIMIT",
    "COMMISSION_NOT_FOUND", "COMMISSION_INVALID_CONTRACT", "COMMISSION_BUSY",
    "HISTORY_UNSUPPORTED", "HISTORY_INTERVAL_UNSUPPORTED", "HISTORY_RANGE_TOO_LARGE",
    "HISTORY_RANGE_REQUIRES_ORDERED_TIMEZONE_AWARE_TIMES", "HISTORY_UPSTREAM_TIMEOUT",
    "HISTORY_UPSTREAM_FAILED", "HISTORY_MALFORMED_RESPONSE", "HISTORY_CONTRACT_NOT_FOUND",
    "MARKET_SUBSCRIPTION_LIMIT", "MARKET_SUBSCRIPTION_NOT_RELEASABLE", "MARKET_DISCONNECTED",
    "MARKET_LEASE_INVALID", "CONTRACT_NOT_AVAILABLE", "TRADE_HISTORY_TRACK_LIMIT",
    "TRADE_HISTORY_TRACK_RATE_LIMIT", "TRADE_HISTORY_TRACKING_UNSUPPORTED",
    "GATEWAY_NOT_AUTHENTICATED", "UNKNOWN_OR_DISABLED_GATEWAY",
}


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
            code = message.strip().splitlines()[-1].rpartition(": ")[2] if message.strip() else ""
            if code in QUERY_ERRORS:
                raise RpcError(code) from None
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
