import base64
from datetime import datetime
from decimal import Decimal, InvalidOperation
from time import monotonic, sleep
import hashlib
import json
import re
from typing import Annotated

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
POSITION_TABLES = {"accounts", "positions"}
QMT_EXCHANGES = {"SH": "SSE", "SZ": "SZSE", "BJ": "BSE", "SSE": "SSE", "SZSE": "SZSE", "BSE": "BSE"}


def qmt_contract_codes(text, exchange=None):
    match = re.fullmatch(r"([0-9]{6})(?:\.([a-zA-Z]+))?", (text or "").strip())
    if not match:
        return []
    suffix = (match[2] or exchange or "").upper()
    exchanges = [QMT_EXCHANGES[suffix]] if suffix in QMT_EXCHANGES else [] if suffix else ["SSE", "SZSE", "BSE"]
    return [f"{match[1]}.{market}" for market in exchanges]


def value(item, key, default=None):
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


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


def strategy_contract(item, kind):
    def positive(*fields):
        for key in fields:
            raw = value(item, key)
            if raw is None:
                raw = (value(item, "extra") or {}).get(key)
            try:
                number = Decimal(str(raw))
            except InvalidOperation:
                continue
            if number.is_finite() and 0 < number <= Decimal("1e12") and number.adjusted() >= -28:
                return format(number, "f")
        return None

    # vn.py's default min_volume is not proof of a venue lot or increment.
    minimum = positive("minimum_quantity", "min_qty", "minQty", "minSize")
    if minimum is None and kind in {"binance_spot", "binance_portfolio", "ib"}:
        minimum = positive("min_volume")
    step = positive("quantity_step", "volume_step", "stepSize", "sizeIncrement")
    if step is None and kind in {"qmt", "ctp"}:
        step = "1"  # Integer shares/contracts required by the adapter.
    symbol = value(item, "vt_symbol")
    return {
        "gateway": value(item, "gateway_name"), "vt_symbol": symbol, "name": value(item, "name"),
        "valid_strategy_symbol": bool(re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Z0-9]+", symbol or "")),
        "price_tick": positive("pricetick", "price_tick", "minTick"),
        "quantity_step": step, "minimum_quantity": minimum,
    }


class Queries:
    def __init__(self, client, config):
        self.rpc = client
        self.config = config

    def status(self, gateway=None):
        raw = self.rpc.call("get_server_status", retry=True)
        allow = self.config.permissions.allowed_gateways
        rows = {name: item for name, item in raw["gateways"].items() if not allow or name in allow}
        if gateway is not None and gateway not in rows:
            raise RpcError("GATEWAY_NOT_CONFIGURED_OR_ALLOWED")
        return {
            "instance_id": raw["instance_id"], "recorded_at": raw.get("recorded_at"),
            "readonly": raw.get("readonly"), "rpc_active": raw.get("rpc_active"),
            "oms_snapshot_store": (raw.get("oms_snapshots") or {}).get("state"),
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
             search=None, identity=None, limit=50, token=None, *, snapshots=None, project=serialize):
        state, snaps, failures = snapshots or self.snapshots(gateway)
        rows, observed = [], {}
        has_data_sources = table in POSITION_TABLES and (
            state.get("oms_snapshot_store") is not None
            or any(table in snap.get("account_positions", {}) for snap in snaps.values())
        )
        if failures and not snaps:
            raise RpcError(next(iter(failures.values())))
        for name, snap in snaps.items():
            status = snap["status"]
            evidence = snap.get("account_positions", {}).get(table) if has_data_sources else None
            if has_data_sources and evidence is None:
                evidence = {"state": "unavailable", "gateway_status": status.get("state"),
                            "sync_complete": False, "items": []}
            values = evidence["items"] if evidence is not None else snap.get(table, [])
            qmt_search = []
            if table == "contracts" and status.get("kind") == "qmt" and status.get("enabled"):
                qmt_search = qmt_contract_codes(search, exchange)
                requested = [contract] if isinstance(contract, str) else contract or qmt_search
                cached = {value(item, "vt_symbol") for item in values}
                values = list(values)
                for symbol in requested:
                    if symbol in cached:
                        continue
                    try:
                        item = self.resolve_qmt_contract(name, symbol)
                    except RpcError as exc:
                        failures[name] = exc.code
                        break
                    if item is not None:
                        values.append(item)
            if account is not None and values and not any(
                value(item, "source_account") or value(item, "vt_accountid")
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
            if evidence is not None:
                observed[name].update({key: val for key, val in evidence.items() if key != "items"})
                observed[name]["initialized"] = evidence["sync_complete"]
                observed[name]["observed_at"] = evidence.get("data_at")
                observed[name]["record_count"] = len(values)
            for item in values:
                if value(item, "gateway_name") != name:
                    continue
                if account is not None and account not in (
                    value(item, "source_account"), value(item, "vt_accountid")
                ):
                    continue
                if contract is not None and value(item, "vt_symbol") not in (
                    contract if isinstance(contract, list) else [contract]
                ):
                    continue
                if exchange is not None and exchange not in (
                    value(value(item, "exchange"), "name"), value(value(item, "exchange"), "value"),
                ):
                    continue
                if search and value(item, "vt_symbol") not in qmt_search and search.casefold() not in (
                    f"{value(item, 'vt_symbol', '')} {value(item, 'name', '')}".casefold()
                ):
                    continue
                if identity is not None and value(item, IDS[table]) != identity:
                    continue
                rows.append(item)
        rows.sort(key=lambda item: (value(item, "gateway_name"), value(item, IDS[table], "")))
        fingerprint_parts = [
            state["instance_id"], table, list(observed), gateway, account, contract, exchange, search, identity,
        ]
        if table in POSITION_TABLES:
            # Reject a continuation if the result changed; never page through a
            # mixture of two account/position snapshots.
            fingerprint_parts.extend((serialize(rows), failures, {
                name: (data.get("state"), data.get("initialized")) for name, data in observed.items()
            }))
        fingerprint = hashlib.sha256(json.dumps(fingerprint_parts, sort_keys=True).encode()).hexdigest()
        result = page(rows, limit, token, fingerprint)
        result["items"] = [project(item) for item in result["items"]]
        response = {
            "ok": True, "source": "oms_cache", "instance_id": state["instance_id"],
            "recorded_at": state["recorded_at"], "gateways": observed, "failures": failures,
            "data_state": (
                "partial" if failures else "present" if rows else
                "no_tick_observed" if table == "ticks" else
                "empty" if observed and all(s["initialized"] for s in observed.values())
                else "not_synchronized"
            ), **result,
        }
        if has_data_sources:
            states = {data["state"] for data in observed.values()}
            response.update(
                source="oms_snapshot_view",
                data_state="partial" if failures else next(iter(states)) if len(states) == 1 else "mixed",
            )
            if gateway in observed:
                response.update({key: observed[gateway].get(key) for key in (
                    "gateway_status", "sync_complete", "data_at", "snapshot_at", "snapshot_age_seconds", "trading_day",
                )})
        return response

    def strategy_capabilities(self, gateway=None, search=None, limit=20, token=None):
        search = (search or "").strip()
        if not search and token:
            raise RpcError("INVALID_OR_STALE_CURSOR")
        snapshots = self.snapshots(gateway)
        state, snaps, failures = snapshots
        gateways = {}
        for name, observed in state["gateways"].items():
            status = snaps.get(name, {}).get("status", observed)
            policy = status.get("strategy") or {}
            ready = (status.get("state") == "READY" and status.get("authenticated")
                     and status.get("account_initialized") and status.get("trading_account"))
            execution = policy.get("execution_enabled")
            trading = bool(ready and execution is True and state["readonly"] is False
                           and status.get("trading_ready", True) and status.get("trading_enabled", True))
            gateways[name] = {
                "gateway": name, "kind": status.get("kind"), "state": status.get("state"),
                "account": status["trading_account"] if ready else None,
                "execution_enabled": execution, "trading": trading,
                "order_types": policy.get("types", []), "time_in_force": policy.get("time_in_force"),
                "post_only": policy.get("post_only"), "reduce_only": policy.get("reduce_only"),
            }
        result = {"ok": True, "recorded_at": state["recorded_at"], "gateways": gateways,
                  "failures": failures, "items": [], "next_cursor": None}
        if search:
            def project(item):
                return strategy_contract(item, gateways[value(item, "gateway_name")]["kind"])

            matches = self.view("contracts", gateway, search=search, limit=limit, token=token,
                                snapshots=snapshots, project=project)
            for key in ("items", "total_in_snapshot", "next_cursor"):
                result[key] = matches[key]
        return result

    def gateway_snapshot(self, gateway, limit=10):
        state, snaps, failures = self.snapshots(gateway)
        if failures:
            raise RpcError(failures[gateway])
        snapshot = snaps[gateway]
        account_positions = snapshot.get("account_positions", {})
        return serialize({
            "ok": True, "source": "oms_cache", "instance_id": state["instance_id"],
            "sequence": snapshot.get("sequence"), "status": snapshot["status"],
            "tables": {
                name: {
                    "total": len(rows), "initialized": bool(evidence.get("sync_complete", snapshot["status"].get(flag))),
                    "items": rows[:limit],
                    **{key: value for key, value in evidence.items() if key != "items"},
                }
                for name, flag in TABLES.items()
                for evidence in [account_positions.get(name, {})]
                for rows in [evidence.get("items", snapshot.get(name, []))]
            },
        })

    def contract(self, gateway, contract):
        _, snaps, failures = self.snapshots(gateway)
        if failures:
            raise RpcError(failures[gateway])
        snapshot = snaps[gateway]
        if snapshot["status"].get("error_code") == "CONTRACT_ID_COLLISION":
            raise RpcError("GATEWAY_CONTRACT_COLLISION")
        matches = [item for item in snapshot.get("contracts", []) if item.vt_symbol == contract and item.gateway_name == gateway]
        if not matches and snapshot["status"].get("kind") == "qmt":
            item = self.resolve_qmt_contract(gateway, contract)
            if item is not None:
                return item
        if len(matches) != 1:
            raise RpcError("CONTRACT_NOT_AVAILABLE")
        return matches[0]

    def commission_rate(self, gateway, vt_symbol):
        status = self.status(gateway)["gateways"][gateway]
        if status.get("kind") != "ctp":
            raise RpcError("COMMISSION_UNSUPPORTED")
        return self.rpc.call("get_commission_rate", gateway, vt_symbol)

    def resolve_qmt_contract(self, gateway, vt_symbol):
        try:
            item = self.rpc.call("resolve_contract", gateway, vt_symbol, retry=True)
        except RpcError as exc:
            if exc.code == "RPC_METHOD_UNAVAILABLE":
                return None
            raise
        if item is not None and (item.gateway_name != gateway or item.vt_symbol != vt_symbol):
            raise RpcError("GATEWAY_CONTRACT_COLLISION")
        return item

    def subscribe(self, gateway, contract):
        if not self.config.permissions.subscribe:
            raise RpcError("MARKET_SUBSCRIPTION_DISABLED")
        self.contract(gateway, contract)
        lease = self.rpc.call("acquire_market_data", gateway, contract, False)
        return {"ok": True, "gateway": gateway, "vt_symbol": contract, **lease}

    def release(self, lease_id):
        if not self.config.permissions.subscribe:
            raise RpcError("MARKET_SUBSCRIPTION_DISABLED")
        return {"ok": True, **self.rpc.call("release_market_data", lease_id)}

    def tick(self, gateway, contract):
        self.contract(gateway, contract)
        cached = self.view("ticks", gateway, contract=contract, limit=1)

        def market_state():
            return self.rpc.call("get_market_data_state", gateway, contract, self.config.market_stale_seconds)

        try:
            state = market_state()
        except RpcError as exc:
            if exc.code == "RPC_METHOD_UNAVAILABLE":
                return {**cached, "market_state": {"state": "coverage_not_reported"}}
            raise
        detail = None
        if state["state"] in {"not_subscribed", "awaiting_first_tick", "stale"} and self.config.permissions.subscribe:
            lease = None
            try:
                lease = self.rpc.call("acquire_market_data", gateway, contract)
                deadline = monotonic() + self.config.market_wait_seconds
                while True:
                    state = market_state()
                    if state["state"] in {"live", "disconnected"}:
                        break
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        detail = "MARKET_WAIT_TIMEOUT"
                        break
                    sleep(min(0.2, remaining))
            except RpcError as exc:
                if exc.code not in {"MARKET_SUBSCRIPTION_LIMIT", "MARKET_SUBSCRIPTION_NOT_RELEASABLE",
                                    "MARKET_DISCONNECTED", "RPC_METHOD_UNAVAILABLE"}:
                    raise
                detail = exc.code
            finally:
                if lease:
                    try:
                        self.rpc.call("release_market_data", lease["lease_id"])
                    except RpcError:
                        # Trading Server also expires every lease.
                        detail = detail or "MARKET_LEASE_RELEASE_DEFERRED"
        tick = state["tick"]
        info = {k: v for k, v in state.items() if k != "tick"}
        info.update(detail_code=detail, subscription_allowed=self.config.permissions.subscribe,
                    tick_time=serialize(tick.datetime) if tick else None)
        view_state = "present" if state["state"] == "live" else "no_tick_observed" if not tick else state["state"]
        return {**cached, "market_state": info, "data_state": view_state,
                "items": [serialize(tick)] if tick else [], "total_in_snapshot": int(tick is not None)}

    def trades(self, gateway, account, contract, limit, token):
        result = self.view("trades", gateway, account, contract, limit=limit, token=token)
        coverage = {}
        for name in result["gateways"]:
            try:
                history = self.rpc.call("get_trade_history_status", name, contract)
            except RpcError as exc:
                status = {"state": "coverage_not_reported", "error": exc.code, "complete_in_scope": False}
            else:
                symbols = history.get("symbols") or {}
                selected = history.get("symbol", history)
                status = {**history, "state": selected["state"], "tracked_symbols": sorted(symbols),
                          "synchronized_symbols": sorted(k for k, v in symbols.items() if v["synchronized"]),
                          "complete_in_scope": selected.get("synchronized", history["initialized"])
                          and bool(history.get("scope"))}
            coverage[name] = status
        result["trade_history"] = coverage
        result["complete_in_scope"] = bool(coverage) and not result["failures"] and all(
            row["complete_in_scope"] for row in coverage.values()
        )
        if gateway in coverage and coverage[gateway]["state"] != "coverage_not_reported":
            state = coverage[gateway]["state"]
            result["trade_history_state"] = state
            result["data_state"] = {"synchronized": "present", "synchronized_empty": "empty",
                                    "partial": "partial"}.get(state, "not_synchronized")
            if coverage[gateway].get("local_history_persistent") and result["items"]:
                result["data_state"] = {
                    "synchronized": "present", "synchronized_empty": "present", "partial": "partial"
                }.get(state, "cached")
        return result

    def track_trade_history(self, gateway, contract):
        if not self.config.permissions.track_trade_history:
            raise RpcError("TRADE_HISTORY_TRACK_DISABLED")
        self.contract(gateway, contract)
        return {"ok": True, **self.rpc.call("track_trade_history", gateway, contract)}

    def bars(self, gateway, contract, interval, start, end, limit):
        from vnpy.trader.constant import Interval
        from vnpy.trader.object import HistoryRequest

        item = self.contract(gateway, contract)
        if not item.history_data:
            raise RpcError("HISTORY_UNSUPPORTED")
        try:
            beginning, ending = datetime.fromisoformat(start), datetime.fromisoformat(end)
            if beginning.tzinfo is None or ending.tzinfo is None or not 0 < (ending - beginning).total_seconds() <= 31 * 86400:
                raise ValueError
            request = HistoryRequest(item.symbol, item.exchange, beginning, ending, Interval[interval])
        except (ValueError, KeyError):
            raise RpcError("INVALID_HISTORY_RANGE_OR_INTERVAL") from None
        if request.interval == Interval.MINUTE and (ending - beginning).total_seconds() > 8000 * 60:
            raise RpcError("HISTORY_RANGE_TOO_LARGE")
        bars = self.rpc.call("query_history", request, gateway, retry=False)
        if bars is None:
            raise RpcError("HISTORY_UNAVAILABLE")
        if any(bar.datetime is None or bar.datetime.utcoffset() is None for bar in bars):
            raise RpcError("HISTORY_TIMESTAMP_UNAVAILABLE")
        bars = sorted(bars, key=lambda bar: bar.datetime)
        return {
            "ok": True, "source": "gateway_history", "gateway": gateway,
            "data_state": "present" if bars else "empty",
            "items": serialize(bars[:limit]), "truncated": len(bars) > limit,
        }

    def capabilities(self, gateway):
        _, snapshots, failures = self.snapshots(gateway)
        if failures:
            raise RpcError(failures[gateway])
        snapshot = snapshots[gateway]
        status = snapshot["status"]
        capability = self.income_capability(gateway)
        result = {
            "ok": True, "gateway": gateway, "state": status["state"], "kind": status["kind"],
            "history": (
                "advertised_by_contract" if any(item.history_data for item in snapshot.get("contracts", []))
                else "not_advertised" if status.get("contracts_seen") else "unknown"
            ),
            "market_subscription": "rpc_supported",
            "orders": "requires_verified_transactional_rpc",
            "income_history": capability,
            "source": "phase1_status_and_contract_metadata",
        }
        if status["kind"] in {"qmt", "ib"}:
            result["orders"] = self.rpc.call("get_gateway_capabilities", gateway, retry=True)
        return result

    def qmt_preview(self, action, order):
        status = self.status(order.gateway)
        if not status.get("ok", True):
            raise RpcError(status.get("error", "QMT_GATEWAY_UNAVAILABLE"))
        result = self.rpc.call("preview_qmt_intent", action, order.model_dump(mode="json"), retry=True)
        if not result.get("valid"):
            raise RpcError(result.get("error", "QMT_PREVIEW_REJECTED"))
        return {**result, "ok": True, "can_submit": False}

    def qmt_read_only_permissions(self, gateway, account):
        capability = self.capabilities(gateway)
        if capability["kind"] != "qmt":
            raise RpcError("GATEWAY_NOT_CONFIGURED_OR_ALLOWED")
        preview = self.rpc.call("preview_qmt_intent", "permissions", {"gateway": gateway, "account": account}, retry=True)
        return {"ok": True, "gateway": gateway, "account": account,
                "actions": {"preview": preview.get("valid") is True, "submit": False, "cancel": False},
                "explicit_confirmation_required": True, "capabilities": capability["orders"]}

    def income_capability(self, gateway):
        try:
            return self.rpc.call("get_income_capability", gateway, retry=True)
        except RpcError as exc:
            if exc.code != "RPC_METHOD_UNAVAILABLE":
                raise
            return {"supported": False, "persistent": False, "supported_income_types": []}

    def income(self, gateway, account, contract, income_type, asset, start, end,
               limit=None, cursor=None, group_by=None, *, summary=False, gateways=None,
               product_type=None, product_id=None, original_income_type=None):
        if (gateway is None) == (gateways is None) or gateways is not None and (
            not 1 <= len(gateways) <= 8 or len(set(gateways)) != len(gateways)
        ):
            return {"ok": False, "error": "INVALID_INCOME_GATEWAYS"}
        for name in gateways if gateways is not None else [gateway]:
            self.status(name)
        if gateway is not None and not self.income_capability(gateway)["supported"]:
            return {"ok": False, "error": "INCOME_UNSUPPORTED", "gateway": gateway}
        filters = {"account": account, "contract": contract, "income_type": income_type, "asset": asset,
                   "start": start, "end": end}
        filters.update({key: value for key, value in (("product_type", product_type), ("product_id", product_id),
                                                     ("original_income_type", original_income_type)) if value is not None})
        target = gateway if gateway is not None else gateways
        if summary:
            return self.rpc.call("get_income_summary", target, filters, group_by, retry=True)
        return self.rpc.call("get_income_history", target, filters | {"limit": limit, "cursor": cursor}, retry=True)
