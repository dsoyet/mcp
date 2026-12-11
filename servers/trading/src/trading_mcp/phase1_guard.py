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


class Policy(Strict):
    transaction_key_file: Path
    trading_subject: str = Field(min_length=1, max_length=256)
    stop_file: Path


class TradingGuard:
    def __init__(self, main, policy, database: Path):
        self.main = main
        self.policy = Policy.model_validate(policy)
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
        runtime = self.main.runtime
        gateways = {name: runtime.entry(name)["kind"] for name in self.main.gateways}
        return {
            "version": 1, "durable_request_ids": True, "oauth_confirmation": True,
            "gateways": sorted(name for name, kind in gateways.items() if kind in {"qmt", "ctp"}),
            "native_qmt_gateways": sorted(name for name, kind in gateways.items() if kind == "qmt"),
        }

    def get_trading_permissions(self, gateway, account):
        runtime = self.main.runtime
        row = runtime.snapshot()["gateways"].get(gateway, {})
        if gateway not in self.get_trading_protocol()["gateways"] or row.get("trading_account") != account:
            return {"ok": False, "code": "GATEWAY_OR_ACCOUNT_FORBIDDEN"}
        ready = row["state"] == "READY" and row.get("account_initialized") is True
        if runtime.entry(gateway)["kind"] == "qmt":
            ready = ready and row.get("trading_ready") is True
        enabled = runtime.policy.allow_trading
        halted = self.policy.stop_file.exists()
        return {"ok": True, "trading_ready": ready, "global_trading_enabled": enabled,
                "trading_stopped": halted, "actions": {"preview": ready,
                "submit": enabled and ready and not halted, "cancel": enabled and ready and not halted}}

    @staticmethod
    def denied(*args, **kwargs):
        raise PermissionError("SIGNED_TRADING_RPC_REQUIRED")

    def parse(self, action, payload, *, executing=False):
        from vnpy.trader.constant import Direction, Exchange, Offset, OrderType
        from vnpy.trader.object import OrderRequest

        if action == "submit":
            intent = Order.model_validate(payload)
        elif action == "cancel":
            intent = Cancel.model_validate(payload)
        else:
            raise ValueError("UNSUPPORTED_ACTION")
        permission = self.get_trading_permissions(intent.gateway, intent.account)
        if not permission["ok"]:
            raise PermissionError("GATEWAY_OR_ACCOUNT_FORBIDDEN")
        if not permission["actions"][action if executing else "preview"]:
            raise PermissionError("GATEWAY_TRADING_NOT_READY")
        runtime = self.main.runtime
        entry = runtime.entry(intent.gateway)
        gate = self.main.gateways[intent.gateway]
        qmt = entry.get("kind") == "qmt"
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
        elif (intent.order_type != "LIMIT" or intent.direction not in {"LONG", "SHORT"}
              or intent.offset not in {"OPEN", "CLOSE", "CLOSETODAY", "CLOSEYESTERDAY"}
              or intent.volume % 1 or not contract.pricetick
              or intent.price % type(intent.price)(str(contract.pricetick))):
            raise ValueError("UNSUPPORTED_CTP_ORDER_PARAMETERS")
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
        if gate is None:
            return outcome
        if hasattr(gate, "reconcile_intent"):
            identity = "cq" + request_id[:20] if action == "submit" else payload["vt_orderid"].split(".", 1)[1]
            evidence = gate.reconcile_intent(identity, action)
        else:
            order_id = outcome.get("vt_orderid")
            order = self.main.get_order(order_id) if order_id else None
            if order is None or order.status.name == "SUBMITTING" or action == "cancel" and order.is_active():
                return outcome
            evidence = order.status.name, order_id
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
        if actor != self.policy.trading_subject:
            return {"state": "REJECTED", "code": "TRADING_SUBJECT_FORBIDDEN"}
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
            gateway, request = self.parse(action, payload, executing=True)
        except (ValueError, PermissionError, ValidationError, KeyError, ArithmeticError):
            result = {"state": "REJECTED", "code": "SERVER_POLICY_REJECTED"}
        else:
            try:
                if action == "submit":
                    if hasattr(self.main.gateways[gateway], "reconcile_intent"):
                        request.reference = "cq" + request_id[:20]
                    vt_orderid = self.main.send_order(request, gateway)
                    if vt_orderid and self.main.runtime.entry(gateway)["kind"] == "qmt":
                        result = {"state": "ACCEPTED", "vt_orderid": vt_orderid}
                    else:
                        result = unknown | ({"vt_orderid": vt_orderid} if vt_orderid else {})
                else:
                    self.main.cancel_order(request, gateway)
                    if self.main.runtime.entry(gateway)["kind"] == "ctp":
                        result = unknown | {"vt_orderid": payload["vt_orderid"]}
                    else:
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
        for method in (self.get_trading_protocol, self.get_trading_permissions, self.preview_trading_intent,
                       self.execute_trading_intent, self.get_trading_operation):
            rpc.register(method)
