"""Operator-approved intents; never fall back to legacy mutation RPCs."""
from base64 import urlsafe_b64encode
from contextlib import closing, contextmanager
from decimal import Decimal
from hashlib import sha256
from hmac import compare_digest, digest as mac_digest
import json
import os
import sqlite3
from time import time
from typing import Annotated
from uuid import uuid4

from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import Field

from .config import Strict
from .rpc_client import RpcError

Positive = Annotated[Decimal, Field(gt=0, max_digits=28, decimal_places=12, allow_inf_nan=False)]


def approval_message(request_id, actor, action, payload, expires):
    return json.dumps(
        ["trading-mcp-approval-v1", request_id, actor, action, payload, expires],
        separators=(",", ":"), sort_keys=True,
    ).encode()


def transaction_mac(key, message):
    return mac_digest(key, b"trading-mcp-oauth-confirmed-v1\0" + message, "sha256").hex()


class Order(Strict):
    gateway: str
    account: str
    symbol: str
    exchange: str
    direction: str
    offset: str
    order_type: str
    price: Positive
    volume: Positive
    reference: str = Field(default="", max_length=128)


class Cancel(Strict):
    gateway: str
    account: str
    vt_orderid: str


class Transactions:
    def __init__(self, config, query):
        self.config = config
        self.query = query
        self.path = config.permissions.state_file
        self.key = config.transaction_key_file.read_bytes() if config.transaction_key_file else None
        if self.key is not None and len(self.key) != 32:
            raise ValueError("Expected a 32-byte transaction service key")

    @contextmanager
    def db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
        with closing(sqlite3.connect(self.path, timeout=5)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("""CREATE TABLE IF NOT EXISTS op (
                id TEXT PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL,
                payload TEXT NOT NULL, digest TEXT NOT NULL, expires INTEGER NOT NULL,
                state TEXT NOT NULL, result TEXT, approval TEXT
            )""")
            yield conn

    def backend(self, gateway):
        self.query.status(gateway)
        try:
            capabilities = self.query.rpc.call("get_trading_protocol", retry=True)
        except RpcError as exc:
            if exc.code == "RPC_METHOD_UNAVAILABLE":
                raise RpcError("TRANSACTIONAL_GATEWAY_REQUIRED") from None
            raise
        if (
            not isinstance(capabilities, dict) or capabilities.get("version") != 1
            or capabilities.get("durable_request_ids") is not True
            or gateway not in capabilities.get("gateways", [])
            or (capabilities.get("oauth_confirmation") is not True if self.key is not None
                else capabilities.get("operator_approval") is not True)
            or (self.config.permissions.native_qmt_rules and gateway not in capabilities.get("native_qmt_gateways", []))
        ):
            raise RpcError("TRANSACTIONAL_GATEWAY_REQUIRED")

    def check_venue(self, gateway, account):
        policy = self.config.permissions
        if gateway not in (policy.trading_gateways or policy.allowed_gateways):
            raise RpcError("TRADING_GATEWAY_FORBIDDEN")
        if account not in policy.trading_accounts:
            raise RpcError("TRADING_ACCOUNT_FORBIDDEN")

    def prepare(self, action, order, *, actor):
        policy = self.config.permissions
        self.check_venue(order.gateway, order.account)
        if action == "submit" and not policy.native_qmt_rules:
            from vnpy.trader.constant import Direction, Exchange, Offset, OrderType
            from vnpy.trader.object import OrderRequest

            try:
                native = OrderRequest(
                    order.symbol, Exchange[order.exchange], Direction[order.direction],
                    OrderType[order.order_type], float(order.volume), float(order.price),
                    Offset[order.offset], order.reference,
                )
            except KeyError:
                raise RpcError("INVALID_NATIVE_ORDER_ENUM") from None
            if native.vt_symbol not in policy.trading_symbols:
                raise RpcError("TRADING_CONTRACT_FORBIDDEN")
            contract = self.query.contract(order.gateway, native.vt_symbol)
            if order.volume > policy.max_order_volume:
                raise RpcError("ORDER_VOLUME_LIMIT")
            size = Decimal(str(contract.size))
            if size <= 0 or order.volume * order.price * size > policy.max_order_notional:
                raise RpcError("ORDER_NOTIONAL_LIMIT")
        self.backend(order.gateway)
        payload = order.model_dump(mode="json")
        check = self.query.rpc.call("preview_trading_intent", action, payload, retry=True)
        if not isinstance(check, dict) or check.get("valid") is not True:
            raise RpcError("BACKEND_PREVIEW_REJECTED")
        request_id = uuid4().hex
        expires = int(time()) + 300
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        digest = sha256(approval_message(request_id, actor, action, payload, expires)).hexdigest()
        state = "AWAITING_CONFIRMATION" if self.key is not None else "AWAITING_APPROVAL"
        with self.db() as db:
            db.execute("INSERT INTO op VALUES (?,?,?,?,?,?,?,NULL,NULL)", (request_id, actor, action, raw, digest, expires, state))
        return {
            "ok": True, "request_id": request_id, "digest": digest, "expires_at": expires,
            "state": state, "intent": payload, "margin_estimate": "not_provided",
        }

    def lookup(self, db, request_id, actor=None):
        row = db.execute("SELECT * FROM op WHERE id = ?", (request_id,)).fetchone()
        if row is None or (actor is not None and row["actor"] != actor):
            raise RpcError("OPERATION_NOT_FOUND")
        return row

    def status(self, request_id, *, actor):
        with self.db() as db:
            row = self.lookup(db, request_id, actor)
        if row["state"] == "UNKNOWN":
            try:
                result = self.query.rpc.call("get_trading_operation", request_id, actor, retry=True)
            except RpcError:
                result = None
            self.record_result(request_id, result)
        with self.db() as db:
            row = self.lookup(db, request_id, actor)
            return self.summary(row)

    def record_result(self, request_id, result):
        state = result.get("state") if isinstance(result, dict) else None
        if state in {"ACCEPTED", "REJECTED"}:
            details = {
                k: result[k] for k in ("vt_orderid", "code")
                if isinstance(result.get(k), str) and len(result[k]) <= 160
            }
            with self.db() as db:
                db.execute("UPDATE op SET state=?, result=? WHERE id=? AND state='UNKNOWN'",
                           (state, json.dumps(details), request_id))

    @staticmethod
    def summary(row):
        state = row["state"]
        if state in {"AWAITING_CONFIRMATION", "AWAITING_APPROVAL", "APPROVED"} and row["expires"] <= time():
            state = "EXPIRED"
        return {
            "ok": True, "request_id": row["id"], "state": state,
            "terminal_execution_known": state in {"ACCEPTED", "REJECTED"},
            "digest": row["digest"], "expires_at": row["expires"],
            "result": json.loads(row["result"]) if row["result"] else None,
        }

    def approve(self, request_id, digest, signing_key: Ed25519PrivateKey):
        with self.db() as db:
            row = self.lookup(db, request_id)
            if digest != row["digest"] or self.summary(row)["state"] != "AWAITING_APPROVAL":
                raise RpcError("APPROVAL_REJECTED")
            message = approval_message(request_id, row["actor"], row["action"], json.loads(row["payload"]), row["expires"])
            approval = urlsafe_b64encode(signing_key.sign(message)).decode()
            if db.execute(
                "UPDATE op SET state='APPROVED', approval=? WHERE id=? AND state='AWAITING_APPROVAL' AND expires>?",
                (approval, request_id, int(time())),
            ).rowcount != 1:
                raise RpcError("APPROVAL_REJECTED")
        return {"ok": True, "request_id": request_id, "state": "APPROVED"}

    def execute(self, request_id, action, *, actor, digest=None, confirm=False):
        with self.db() as db:
            row = self.lookup(db, request_id, actor)
            if row["action"] != action:
                raise RpcError("OPERATION_ACTION_MISMATCH")
        current = self.summary(row)
        expected = "AWAITING_CONFIRMATION" if self.key is not None else "APPROVED"
        if self.key is not None and (confirm is not True or not isinstance(digest, str)
                                     or not compare_digest(digest, row["digest"])):
            raise RpcError("EXPLICIT_CONFIRMATION_REQUIRED")
        if current["state"] != expected:
            return self.status(request_id, actor=actor) if current["state"] == "UNKNOWN" else current
        payload = json.loads(row["payload"])
        self.check_venue(payload["gateway"], payload["account"])
        self.backend(payload["gateway"])
        with self.db() as db:
            if db.execute(
                "UPDATE op SET state='UNKNOWN' WHERE id=? AND state=? AND expires>?",
                (request_id, expected, int(time())),
            ).rowcount != 1:
                return self.summary(self.lookup(db, request_id, actor))
        approval = {"actor": actor, "expires": row["expires"]}
        if self.key is not None:
            message = approval_message(request_id, actor, action, payload, row["expires"])
            approval["mac"] = transaction_mac(self.key, message)
        else:
            approval["signature"] = row["approval"]
        try:
            result = self.query.rpc.call(
                "execute_trading_intent", request_id, action, payload,
                approval,
            )
        except RpcError:
            return self.status(request_id, actor=actor)
        self.record_result(request_id, result)
        return self.status(request_id, actor=actor)


def operator(config, command, request_id, digest, signing_key):
    state = Transactions(config, None)
    if command == "show":
        with state.db() as db:
            row = state.lookup(db, request_id)
            result = {**state.summary(row), "action": row["action"], "intent": json.loads(row["payload"])}
    else:
        if signing_key is None:
            raise SystemExit("An operator Ed25519 signing key is required")
        key = load_pem_private_key(signing_key.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise SystemExit("An operator Ed25519 signing key is required")
        result = state.approve(request_id, digest, key)
    print(json.dumps(result, ensure_ascii=False))
