import base64
from datetime import datetime
import hashlib
import json
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import Field

from .rpc_client import RpcError
from .serialization import serialize

Limit = Annotated[int, Field(ge=1, le=200)]
TABLES = {
    "accounts": "account_initialized", "positions": "positions_initialized",
    "orders": "orders_initialized", "active_orders": "orders_initialized",
    "trades": "trades_initialized", "contracts": "contracts_seen",
    "ticks": "market_data_connected",
}
IDS = {
    "accounts": "vt_accountid", "positions": "vt_positionid", "orders": "vt_orderid",
    "active_orders": "vt_orderid", "trades": "vt_tradeid", "contracts": "vt_symbol",
    "ticks": "vt_symbol",
}


def error(code):
    return {"ok": False, "error": code}


def cursor(offset, fingerprint):
    return base64.urlsafe_b64encode(f"{offset}:{fingerprint}".encode()).decode()


def page(rows, limit, token, fingerprint):
    offset = 0
    if token:
        try:
            if len(token) > 256:
                raise ValueError
            text = base64.b64decode(token, altchars=b"-_", validate=True).decode()
            number, match = text.split(":", 1)
            offset = int(number)
            if not 0 <= offset <= len(rows) or match != fingerprint:
                raise ValueError
        except (ValueError, UnicodeError):
            raise RpcError("INVALID_OR_STALE_CURSOR") from None
    end = offset + limit
    return {
        "items": rows[offset:end], "total_in_snapshot": len(rows),
        "next_cursor": cursor(end, fingerprint) if end < len(rows) else None,
    }


class Queries:
    def __init__(self, client, config):
        self.rpc = client
        self.config = config
        self.timezone = ZoneInfo(config.rpc.timezone)

    def status(self, gateway=None):
        raw = self.rpc.call("get_server_status", retry=True)
        allow = self.config.permissions.allowed_gateways
        rows = {name: item for name, item in raw["gateways"].items() if not allow or name in allow}
        if gateway is not None and gateway not in rows:
            raise RpcError("GATEWAY_NOT_CONFIGURED_OR_ALLOWED")
        return {
            "instance_id": raw["instance_id"], "recorded_at": raw.get("recorded_at"),
            "readonly": raw.get("readonly"), "rpc_active": raw.get("rpc_active"),
            "gateways": {gateway: rows[gateway]} if gateway else rows,
        }

    def snapshots(self, gateway=None):
        state = self.status(gateway)
        result, failures = {}, {}
        for name, row in state["gateways"].items():
            if not row.get("enabled"):
                result[name] = {"status": row}
                continue
            try:
                snap = self.rpc.call("get_gateway_snapshot", name, retry=True)
                if snap["instance_id"] != state["instance_id"]:
                    raise RpcError("RPC_INSTANCE_CHANGED")
                result[name] = snap
            except RpcError as exc:
                failures[name] = exc.code
        return state, result, failures

    def view(self, table, gateway=None, account=None, contract=None, exchange=None,
             search=None, identity=None, limit=50, token=None):
        state, snaps, failures = self.snapshots(gateway)
        rows, observed = [], {}
        if failures and not snaps:
            raise RpcError(next(iter(failures.values())))
        for name, snap in snaps.items():
            status = snap["status"]
            values = snap.get(table, [])
            if account is not None and values and not any(
                getattr(item, "source_account", None) or getattr(item, "vt_accountid", None)
                for item in values
            ):
                failures[name] = "ACCOUNT_FILTER_UNAVAILABLE"
                continue
            observed[name] = {
                "connection": status.get("state"),
                "error": status.get("error_code"),
                "initialized": bool(status.get(TABLES[table])),
                "observed_at": status.get(f"{TABLES[table]}_at") or status.get("updated_at"),
            }
            for item in values:
                if item.gateway_name != name:
                    continue
                if account is not None and account not in (
                    getattr(item, "source_account", None), getattr(item, "vt_accountid", None)
                ):
                    continue
                if contract is not None and getattr(item, "vt_symbol", None) not in (
                    contract if isinstance(contract, list) else [contract]
                ):
                    continue
                if exchange is not None and exchange not in (
                    getattr(getattr(item, "exchange", None), "name", None),
                    getattr(getattr(item, "exchange", None), "value", None),
                ):
                    continue
                if search and search.casefold() not in (
                    f"{getattr(item, 'vt_symbol', '')} {getattr(item, 'name', '')}".casefold()
                ):
                    continue
                if identity is not None and getattr(item, IDS[table], None) != identity:
                    continue
                rows.append(item)
        rows.sort(key=lambda item: (item.gateway_name, getattr(item, IDS[table], "")))
        fingerprint = hashlib.sha256(json.dumps([
            state["instance_id"], table, list(observed), gateway, account, contract, exchange, search, identity,
        ]).encode()).hexdigest()
        result = page(rows, limit, token, fingerprint)
        result["items"] = [serialize(item, self.timezone) for item in result["items"]]
        return {
            "ok": True, "source": "oms_cache", "instance_id": state["instance_id"],
            "recorded_at": state["recorded_at"], "gateways": observed, "failures": failures,
            "data_state": (
                "partial" if failures else "present" if rows else
                "no_tick_observed" if table == "ticks" else
                "empty" if observed and all(s["initialized"] for s in observed.values())
                else "not_synchronized"
            ), **result,
        }

    def gateway_snapshot(self, gateway, limit=10):
        state, snaps, failures = self.snapshots(gateway)
        if failures:
            raise RpcError(failures[gateway])
        snapshot = snaps[gateway]
        return serialize({
            "ok": True, "source": "oms_cache", "instance_id": state["instance_id"],
            "sequence": snapshot.get("sequence"), "status": snapshot["status"],
            "tables": {
                name: {
                    "total": len(snapshot.get(name, [])), "initialized": bool(snapshot["status"].get(flag)),
                    "items": snapshot.get(name, [])[:limit],
                }
                for name, flag in TABLES.items()
            },
        }, self.timezone)

    def contract(self, gateway, contract):
        _, snaps, failures = self.snapshots(gateway)
        if failures:
            raise RpcError(failures[gateway])
        snapshot = snaps[gateway]
        if snapshot["status"].get("error_code") == "CONTRACT_ID_COLLISION":
            raise RpcError("GATEWAY_CONTRACT_COLLISION")
        matches = [item for item in snapshot.get("contracts", []) if item.vt_symbol == contract and item.gateway_name == gateway]
        if len(matches) != 1:
            raise RpcError("CONTRACT_NOT_AVAILABLE")
        return matches[0]

    def subscribe(self, gateway, contract):
        from vnpy.trader.object import SubscribeRequest

        item = self.contract(gateway, contract)
        if not self.status(gateway)["gateways"][gateway].get("network"):
            raise RpcError("GATEWAY_NOT_CONNECTED")
        self.rpc.call("subscribe", SubscribeRequest(item.symbol, item.exchange), gateway)
        return {"ok": True, "state": "requested", "gateway": gateway, "vt_symbol": contract}

    def bars(self, gateway, contract, interval, start, end, limit):
        from vnpy.trader.constant import Interval
        from vnpy.trader.object import HistoryRequest

        item = self.contract(gateway, contract)
        if not item.history_data:
            raise RpcError("UNSUPPORTED")
        try:
            beginning, ending = datetime.fromisoformat(start), datetime.fromisoformat(end)
            if beginning.tzinfo is None or ending.tzinfo is None or not 0 < (ending - beginning).total_seconds() <= 31 * 86400:
                raise ValueError
            request = HistoryRequest(item.symbol, item.exchange, beginning, ending, Interval[interval])
        except (ValueError, KeyError):
            raise RpcError("INVALID_HISTORY_RANGE_OR_INTERVAL") from None
        bars = self.rpc.call("query_history", request, gateway, retry=False)
        if bars is None:
            raise RpcError("HISTORY_UNAVAILABLE")
        return {
            "ok": True, "source": "gateway_history", "gateway": gateway,
            "items": serialize(bars[:limit], self.timezone), "truncated": len(bars) > limit,
        }

    def capabilities(self, gateway):
        _, snapshots, failures = self.snapshots(gateway)
        if failures:
            raise RpcError(failures[gateway])
        snapshot = snapshots[gateway]
        status = snapshot["status"]
        return {
            "ok": True, "gateway": gateway, "state": status["state"], "kind": status["kind"],
            "history": (
                "advertised_by_contract" if any(item.history_data for item in snapshot.get("contracts", []))
                else "not_advertised" if status.get("contracts_seen") else "unknown"
            ),
            "market_subscription": "rpc_supported",
            "orders": "requires_verified_transactional_rpc",
            "source": "phase1_status_and_contract_metadata",
        }
