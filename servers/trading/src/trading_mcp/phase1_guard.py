"""Optional Phase 1 RPC registration; run this inside Trading Server, never in MCP."""
from contextlib import closing
from hmac import compare_digest
import json
import os
from pathlib import Path
import re
import sqlite3
from time import time

from pydantic import Field, ValidationError

from .config import Strict
from .transactions import Cancel, Order, approval_message, transaction_mac


class Venue(Strict):
    account: str
    actors: list[str] = Field(min_length=1)
    native_qmt_rules: bool = True


class Policy(Strict):
    transaction_key_file: Path
    accounts: dict[str, Venue] = Field(min_length=1)


class TradingGuard:
    def __init__(self, main, policy, database: Path):
        self.main = main
        self.policy = Policy.model_validate(policy)
        if any(venue.native_qmt_rules and main.runtime.entry(name)["kind"] != "qmt"
               for name, venue in self.policy.accounts.items()):
            raise ValueError("Only a QMT gateway can use native QMT rules")
        self.database = database
        self.mac_key = self.policy.transaction_key_file.read_bytes()
        if len(self.mac_key) != 32:
            raise ValueError("Expected a 32-byte transaction service key")
        try:
            os.close(os.open(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
        with closing(self.db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, message BLOB NOT NULL, state TEXT NOT NULL,
                result TEXT NOT NULL
            )""")

    def db(self):
        return sqlite3.connect(self.database, timeout=5)

    def get_trading_protocol(self):
        return {
            "version": 1, "durable_request_ids": True, "oauth_confirmation": True,
            "gateways": sorted(self.policy.accounts),
            "native_qmt_gateways": sorted(name for name, venue in self.policy.accounts.items()
                                          if venue.native_qmt_rules),
        }

    @staticmethod
    def denied(*args, **kwargs):
        raise PermissionError("SIGNED_TRADING_RPC_REQUIRED")

    def parse(self, action, payload):
        from vnpy.trader.constant import Direction, Exchange, Offset, OrderType
        from vnpy.trader.object import OrderRequest

        if action == "submit":
            intent = Order.model_validate(payload)
        elif action == "cancel":
            intent = Cancel.model_validate(payload)
        else:
            raise ValueError("UNSUPPORTED_ACTION")
        venue = self.policy.accounts.get(intent.gateway)
        if venue is None or intent.account != venue.account:
            raise PermissionError("GATEWAY_OR_ACCOUNT_FORBIDDEN")
        runtime = self.main.runtime
        entry = runtime.entry(intent.gateway)
        gate = self.main.gateways[intent.gateway]
        row = runtime.snapshot()["gateways"][intent.gateway]
        qmt = entry.get("kind") == "qmt"
        enabled = getattr(runtime, "gateway_policies", {}).get(intent.gateway, runtime.policy).allow_trading
        if (
            not enabled or not entry.get("enable_trading") or row["state"] != "READY"
            or qmt and row.get("trading_ready") is not True
            or action == "submit" and row.get("trading_ready") is False
        ):
            raise PermissionError("GATEWAY_TRADING_NOT_READY")
        source_account = getattr(gate, "source_account", None)
        if source_account is not None and source_account != intent.account:
            raise PermissionError("CONNECTED_ACCOUNT_MISMATCH")
        if action == "cancel":
            if qmt:
                order = next((item for item in gate.execution_view("active_orders")
                              if item.vt_orderid == intent.vt_orderid), None)
            else:
                order = self.main.get_order(intent.vt_orderid)
            if order is None or order.gateway_name != intent.gateway or not order.is_active():
                raise ValueError("ACTIVE_ORDER_NOT_FOUND")
            return intent.gateway, order.create_cancel_request()
        if intent.order_type not in {"LIMIT", "FAK", "FOK"}:
            raise ValueError("UNPRICED_ORDER_UNSUPPORTED")
        if intent.time_in_force not in {None, "DAY"} or intent.post_only or intent.reduce_only:
            raise ValueError("UNSUPPORTED_NATIVE_ORDER_FLAGS")
        request = OrderRequest(
            symbol=intent.symbol, exchange=Exchange[intent.exchange],
            direction=Direction[intent.direction], offset=Offset[intent.offset],
            type=OrderType[intent.order_type], volume=intent.volume if qmt else float(intent.volume),
            price=intent.price if qmt else float(intent.price),
            reference=intent.reference,
        )
        contract = gate.resolve_contract(request.vt_symbol) if qmt else self.main.get_contract(request.vt_symbol)
        if contract is None or contract.gateway_name != intent.gateway:
            raise ValueError("CONTRACT_UNAVAILABLE")
        if qmt:
            gate.prepare_order(request)
            gate.check_execution_funds(request)
        return intent.gateway, request

    def preview_trading_intent(self, action, payload):
        try:
            self.parse(action, payload)
        except (ValueError, PermissionError, ValidationError, KeyError, ArithmeticError):
            return {"valid": False}
        return {"valid": True}

    def get_trading_operation(self, request_id, actor):
        with closing(self.db()) as db:
            result = db.execute("SELECT message,result FROM operations WHERE id=?", (request_id,)).fetchone()
        if result is None or json.loads(result[0])[2] != actor:
            return {"state": "UNKNOWN"}
        outcome = json.loads(result[1])
        if outcome.get("state") != "UNKNOWN":
            return outcome
        _, _, _, action, payload, _ = json.loads(result[0])
        gate = self.main.gateways.get(payload["gateway"])
        if gate is None or not hasattr(gate, "reconcile_intent"):
            return outcome
        identity = "cq" + request_id[:20] if action == "submit" else payload["vt_orderid"].split(".", 1)[1]
        evidence = gate.reconcile_intent(identity, action)
        if evidence is None:
            return outcome
        state, order_id = evidence
        if state == "REJECTED" and action == "submit" or action == "cancel" and state != "CANCELLED":
            outcome = {"state": "REJECTED", "code": "BROKER_RECONCILIATION", "vt_orderid": order_id}
        else:
            outcome = {"state": "ACCEPTED", "vt_orderid": order_id}
        with closing(self.db()) as db, db:
            db.execute("UPDATE operations SET state=?,result=? WHERE id=? AND state='UNKNOWN'",
                       (outcome["state"], json.dumps(outcome), request_id))
        return outcome

    def execute_trading_intent(self, request_id, action, payload, approval):
        try:
            actor, expires = (approval[key] for key in ("actor", "expires"))
            if not (
                isinstance(request_id, str) and re.fullmatch(r"[0-9a-f]{32}", request_id)
                and isinstance(actor, str) and 0 < len(actor) <= 256
                and type(expires) is int
                and isinstance(payload, dict)
            ):
                raise ValueError
            message = approval_message(request_id, actor, action, payload, expires)
            mac = approval.get("mac")
            if not isinstance(mac, str) or not re.fullmatch("[0-9a-f]{64}", mac) or not compare_digest(
                mac, transaction_mac(self.mac_key, message)
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return {"state": "REJECTED", "code": "INVALID_SERVICE_CONFIRMATION"}
        venue = self.policy.accounts.get(payload.get("gateway"))
        if venue is None or venue.actors and actor not in venue.actors:
            return {"state": "REJECTED", "code": "ACTOR_NOT_AUTHORIZED_FOR_VENUE"}
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT message,result FROM operations WHERE id=?", (request_id,)).fetchone()
            if existing:
                if existing[0] != message:
                    return {"state": "REJECTED", "code": "CONFLICTING_REQUEST_ID"}
                return json.loads(existing[1])
            if not time() < expires <= time() + 300:
                return {"state": "REJECTED", "code": "APPROVAL_EXPIRED"}
            unknown = {"state": "UNKNOWN"}
            db.execute("INSERT INTO operations VALUES (?,?,?,?)",
                       (request_id, message, "UNKNOWN", json.dumps(unknown)))

        try:
            gateway, request = self.parse(action, payload)
        except (ValueError, PermissionError, ValidationError, KeyError, ArithmeticError):
            result = {"state": "REJECTED", "code": "SERVER_POLICY_REJECTED"}
        else:
            try:
                if action == "submit":
                    if hasattr(self.main.gateways[gateway], "reconcile_intent"):
                        request.reference = "cq" + request_id[:20]
                    vt_orderid = self.main.send_order(request, gateway)
                    result = {"state": "ACCEPTED", "vt_orderid": vt_orderid} if vt_orderid else unknown
                else:
                    self.main.cancel_order(request, gateway)
                    result = unknown if hasattr(self.main.gateways[gateway], "reconcile_intent") else {"state": "ACCEPTED"}
            except Exception:
                result = unknown
        with closing(self.db()) as db, db:
            db.execute("UPDATE operations SET state=?,result=? WHERE id=?",
                       (result["state"], json.dumps(result), request_id))
        return result

    def install(self, rpc):
        for name in ("send_order", "cancel_order", "send_orders", "cancel_orders", "send_quote", "cancel_quote"):
            def reject(*args, **kwargs):
                self.denied(*args, **kwargs)

            reject.__name__ = name
            rpc.register(reject)
        for method in (self.get_trading_protocol, self.preview_trading_intent,
                       self.execute_trading_intent, self.get_trading_operation):
            rpc.register(method)
