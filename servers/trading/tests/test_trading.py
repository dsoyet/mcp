import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import os
import socket
import sys
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
import httpx
import jwt
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.auth.provider import AccessToken
import pytest
from pydantic import ValidationError
from vnpy.rpc import RpcServer
from vnpy.trader.constant import Direction, Exchange, Product
from vnpy.trader.object import AccountData, BarData, ContractData, PositionData, TickData

from trading_mcp.auth import Verifier
from trading_mcp.config import Config, OAuth, load
from trading_mcp.queries import Queries
from trading_mcp.rpc_client import PhaseOneClient, RpcError
from trading_mcp.serialization import serialize
from trading_mcp.server import create_server
from trading_mcp.transactions import Cancel, Order, Transactions, approval_message


class Backend:
    def __init__(self):
        self.instance = "test-instance"
        self.enabled = True
        self.transaction = False
        self.calls = []
        self.timeout = False
        self.recovered = False
        self.market_state = "not_subscribed"
        self.lease_state = "live"
        self.history_state = "synchronized_empty"
        self.history_supported = False

    def get_server_status(self):
        row = {
            "enabled": self.enabled, "kind": "fixture", "state": "READY",
            "contracts_seen": True, "account_initialized": True, "positions_initialized": True, "network": True,
        }
        return {
            "source_commit": "a" * 40, "environment_version": "python-test",
            "deployed_at": "2025-12-31T23:00:00+00:00",
            "instance_id": self.instance, "recorded_at": "2026-01-01T00:00:00+00:00",
            "readonly": True, "rpc_active": True, "gateways": {"MOCK": row, "SECOND": row},
        }

    def get_gateway_snapshot(self, name):
        contract = ContractData(
            gateway_name=name, symbol="DEMO", exchange=Exchange.LOCAL, name="Demo future",
            product=Product.FUTURES, size=10, pricetick=1,
            history_data=self.history_supported,
        )
        records = {
            "instance_id": self.instance, "sequence": 12,
            "status": self.get_server_status()["gateways"][name],
            "accounts": [AccountData(gateway_name=name, accountid="sample", balance=100)],
            "positions": [
                PositionData(gateway_name=name, symbol="DEMO", exchange=Exchange.LOCAL,
                             direction=Direction.LONG, volume=2)
            ],
            "contracts": [contract],
            "orders": [], "trades": [], "active_orders": [], "ticks": [],
        }
        return records

    def acquire_market_data(self, *args):
        self.market_state = self.lease_state
        return {"lease_id": "a" * 32, "state": "requested"}

    def release_market_data(self, lease):
        assert lease == "a" * 32
        return {"released": True, "upstream": "release_requested"}

    def get_market_data_state(self, gateway, contract, stale_after):
        tick = TickData(gateway_name=gateway, symbol=contract.split(".")[0], exchange=Exchange.LOCAL,
                        datetime=datetime.now(timezone.utc), last_price=100)
        return {"state": self.market_state, "tick": tick if self.market_state in {"live", "stale"} else None}

    def query_history(self, req, gateway):
        assert req.start.utcoffset().total_seconds() == 8 * 3600
        return [BarData(gateway_name=gateway, symbol=req.symbol, exchange=req.exchange,
                        datetime=stamp, interval=req.interval) for stamp in (req.end, req.start)]

    def get_trade_history_status(self, gateway, contract):
        symbol = {"state": self.history_state, "synchronized": self.history_state == "synchronized_empty",
                  "coverage_start_ms": 1770000000000, "last_success_at": "2026-02-03T00:00:00Z", "error": None}
        return {"state": self.history_state, "initialized": symbol["synchronized"],
                "scope": "tracked_scope", "symbols": {"DEMO.LOCAL": symbol}, "symbol": symbol}

    def call(self, method, *args, retry=False):
        self.calls.append(method)
        if method == "get_trading_protocol":
            if not self.transaction:
                raise RpcError("RPC_METHOD_UNAVAILABLE")
            return {
                "version": 1, "oauth_confirmation": True, "durable_request_ids": True,
                "gateways": ["MOCK"],
            }
        if method == "preview_trading_intent":
            return {"valid": True}
        if method == "get_trading_operation":
            return {"state": "ACCEPTED", "vt_orderid": "MOCK.42"} if self.recovered else {"state": "UNKNOWN"}
        if method == "execute_trading_intent":
            from trading_mcp.transactions import transaction_mac

            request_id, action, payload, approval = args
            message = approval_message(request_id, approval["actor"], action, payload, approval["expires"])
            assert approval["mac"] == transaction_mac(bytes(range(32)), message)
            if self.timeout:
                raise RpcError("RPC_TIMEOUT")
            return {"state": "ACCEPTED", "vt_orderid": "MOCK.42"}
        if method == "subscribe":
            return None
        return getattr(self, method)(*args)


def test_cache_and_filters():
    backend = Backend()
    service = Queries(backend, Config(permissions={"allowed_gateways": ["MOCK"]}))
    assert list(service.status()["gateways"]) == ["MOCK"]
    with pytest.raises(RpcError, match="GATEWAY_NOT_CONFIGURED_OR_ALLOWED"):
        service.status("SECOND")
    results = service.view("accounts", account="MOCK.sample")
    assert results["items"][0]["vt_accountid"] == "MOCK.sample"
    assert service.view("positions", account="unknown")["failures"] == {"MOCK": "ACCOUNT_FILTER_UNAVAILABLE"}
    assert service.view("orders")["data_state"] == "not_synchronized"
    assert service.view("ticks", contract=["DEMO.LOCAL"])["data_state"] == "no_tick_observed"
    assert service.subscribe("MOCK", "DEMO.LOCAL")["state"] == "requested"
    with pytest.raises(RpcError, match="UNSUPPORTED"):
        service.bars("MOCK", "DEMO.LOCAL", "DAILY", "2026-01-01", "2026-01-03", 5)


def test_tick_uses_bounded_lease_and_reports_timeout_and_staleness():
    backend = Backend()
    service = Queries(backend, Config(market_wait_seconds=0.1))
    assert service.tick("MOCK", "DEMO.LOCAL")["market_state"]["state"] == "live"
    assert backend.calls.count("acquire_market_data") == backend.calls.count("release_market_data") == 1
    backend.market_state, backend.lease_state = "stale", "awaiting_first_tick"
    assert service.tick("MOCK", "DEMO.LOCAL")["market_state"]["detail_code"] == "MARKET_WAIT_TIMEOUT"
    assert backend.calls.count("release_market_data") == 2
    readonly_no_market = Queries(backend, Config(permissions={"subscribe": False}))
    backend.market_state = "stale"
    result = readonly_no_market.tick("MOCK", "DEMO.LOCAL")
    assert result["market_state"]["state"] == "stale" and not result["market_state"]["subscription_allowed"]
    assert backend.calls.count("acquire_market_data") == 2


@pytest.mark.parametrize("interval", ["MINUTE", "HOUR", "DAILY"])
def test_history_routing_order_timezone_and_limit(interval):
    backend = Backend()
    backend.history_supported = True
    result = Queries(backend, Config()).bars("MOCK", "DEMO.LOCAL", interval,
        "2026-01-01T08:00:00+08:00", "2026-01-02T08:00:00+08:00", 1)
    assert result["truncated"]
    assert datetime.fromisoformat(result["items"][0]["datetime"]) == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert result["items"][0]["interval"]["name"] == interval


@pytest.mark.parametrize("state", ["not_tracked", "not_synchronized", "partial", "synchronized_empty", "failed"])
def test_trade_coverage_and_unauthorized_tracking(state):
    backend = Backend()
    backend.history_state = state
    service = Queries(backend, Config())
    result = service.trades("MOCK", None, "DEMO.LOCAL", 50, None)
    assert result["trade_history_state"] == state
    assert result["complete_in_scope"] is (state == "synchronized_empty")
    assert result["trade_history"]["MOCK"]["symbol"]["coverage_start_ms"] == 1770000000000
    with pytest.raises(RpcError, match="TRADE_HISTORY_TRACK_DISABLED"):
        service.track_trade_history("MOCK", "DEMO.LOCAL")
    assert "track_trade_history" not in backend.calls


def test_pagination_and_native_serialization():
    backend = Backend()
    service = Queries(backend, Config())
    first = service.view("contracts", search="demo", limit=1)
    second = service.view("contracts", search="demo", limit=1, token=first["next_cursor"])
    assert first["items"][0]["gateway_name"] != second["items"][0]["gateway_name"]
    assert first["items"][0]["product"]["name"] == "FUTURES"
    assert second["next_cursor"] is None
    backend.instance = "restarted"
    with pytest.raises(RpcError, match="STALE_CURSOR"):
        service.view("contracts", search="demo", limit=1, token=first["next_cursor"])
    value = serialize([Decimal("0.000000101"), float("nan"), datetime(2026, 1, 1)])
    assert value == ["0.000000101", None, None]


@pytest.mark.parametrize("name", ["UTC", "Asia/Shanghai", "Asia/Singapore", "America/New_York"])
def test_mcp_timestamp_normalization_preserves_instant(name):
    instant = datetime(2026, 7, 1, 12, 30, 10, tzinfo=timezone.utc)
    local = instant.astimezone(ZoneInfo(name))
    tick = TickData(gateway_name="MOCK", symbol="DEMO", exchange=Exchange.LOCAL,
                    datetime=local, localtime=local.replace(tzinfo=None))
    value = serialize(tick)
    assert value["datetime"] == "2026-07-01T12:30:10+00:00"
    assert value["localtime"] is None


def test_config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[permissions]\nallowed_gateways=["MOCK"]\n', encoding="utf-8")
    monkeypatch.setenv("TRADING_MCP_RPC_ADDRESS", "tcp://127.0.0.1:4201")
    assert load(path).rpc.request_address.endswith(":4201")
    with pytest.raises(ValidationError):
        Config(rpc={"request_address": "tcp://public.example.org:4101"})
    with pytest.raises(ValidationError):
        Config(server={"transport": "streamable-http"})
    with pytest.raises(ValidationError):
        Config(permissions={"read_only": False})


@pytest.mark.parametrize("timeout,recovered,expected", [
    (False, False, "ACCEPTED"), (True, False, "UNKNOWN"), (True, True, "ACCEPTED"),
])
def test_confirmed_transaction_and_duplicate(tmp_path, timeout, recovered, expected):
    key_file = tmp_path / "transport.key"
    key_file.write_bytes(bytes(range(32)))
    cfg = Config(server={"transport": "streamable-http"}, oauth=AUTH,
                 transaction_key_file=key_file, permissions={
        "read_only": False, "state_file": tmp_path / "operations.sqlite3",
        "trading_subject": "alice",
    })
    backend = Backend()
    service = Transactions(cfg, Queries(backend, cfg))
    order = Order(gateway="MOCK", account="sample", symbol="DEMO", exchange="LOCAL",
                  direction="LONG", offset="OPEN", order_type="LIMIT", price="5", volume="1")
    with pytest.raises(RpcError, match="TRANSACTIONAL_GATEWAY_REQUIRED"):
        service.prepare("submit", order, actor="alice")
    backend.transaction = True
    backend.timeout = timeout
    backend.recovered = recovered
    operation = service.prepare("submit", order, actor="alice")
    request_id = operation["request_id"]
    with pytest.raises(RpcError, match="EXPLICIT_CONFIRMATION_REQUIRED"):
        service.execute(request_id, "submit", actor="alice")
    with pytest.raises(RpcError, match="NOT_FOUND"):
        service.execute(request_id, "submit", actor="other")
    with pytest.raises(RpcError, match="EXPLICIT_CONFIRMATION_REQUIRED"):
        service.execute(request_id, "submit", actor="alice", digest="wrong", confirm=True)
    assert service.execute(request_id, "submit", actor="alice", digest=operation["digest"], confirm=True)["state"] == expected
    assert service.execute(request_id, "submit", actor="alice", digest=operation["digest"], confirm=True)["state"] == expected
    assert backend.calls.count("execute_trading_intent") == 1
    assert "send_order" not in backend.calls
    cancellation = service.prepare("cancel", Cancel(
        gateway="MOCK", account="sample", vt_orderid="MOCK.42"), actor="alice")
    assert cancellation["state"] == "AWAITING_CONFIRMATION"


def test_strategy_capabilities_are_bounded_read_only_and_gateway_scoped():
    class Regional(Backend):
        def get_server_status(self):
            state = super().get_server_status()
            state["readonly"] = False
            state["gateways"]["MOCK"] = dict(
                state["gateways"]["MOCK"], kind="binance_portfolio", authenticated=True,
                trading_account="alias", strategy=dict(execution_enabled=True, types=["LIMIT", "MARKET"],
                                                       post_only=True, reduce_only=False, time_in_force=["GTX"]),
            )
            state["gateways"]["SECOND"] = dict(
                state["gateways"]["SECOND"], kind="ctp", state="CONNECTING", trading_account="stale",
                strategy=dict(execution_enabled=True, types=["LIMIT"]),
            )
            return state

    backend = Regional()
    query = Queries(backend, Config())
    summary = query.strategy_capabilities()
    assert not summary["items"] and "DEMO.LOCAL" not in str(summary)
    first, second = summary["gateways"].values()
    assert first["account"] == "alias" and first["trading"] and first["post_only"]
    assert first["order_types"] == ["LIMIT", "MARKET"] and first["time_in_force"] == ["GTX"]
    assert second["execution_enabled"] and not second["trading"] and second["account"] is None
    assert "permissions" not in first and "sides" not in first and second["post_only"] is None
    assert query.strategy_capabilities(search="  ")["items"] == []
    result = query.strategy_capabilities(search="future", limit=1)
    assert result["total_in_snapshot"] == 2 and len(result["items"]) == 1
    assert result["items"][0]["minimum_quantity"] == "1"
    assert result["items"][0]["quantity_step"] is None
    next_page = query.strategy_capabilities(search="future", limit=1, token=result["next_cursor"])
    assert next_page["items"][0]["gateway"] == "SECOND"
    assert next_page["items"][0]["minimum_quantity"] is None
    assert next_page["items"][0]["quantity_step"] == "1"
    assert not query.strategy_capabilities("MOCK", "missing")["items"]
    scoped = Queries(backend, Config(permissions={"allowed_gateways": ["SECOND"]}))
    with pytest.raises(RpcError, match="GATEWAY_NOT_CONFIGURED_OR_ALLOWED"):
        scoped.strategy_capabilities("MOCK")
    assert set(backend.calls) == {"get_server_status", "get_gateway_snapshot"}


def test_qmt_exact_contract_lookup_search_and_gateway_isolation():
    class WithQmt(Backend):
        def get_server_status(self):
            state = super().get_server_status()
            state["gateways"]["SECOND"] = state["gateways"]["SECOND"] | {"kind": "qmt"}
            return state

        def resolve_contract(self, name, vt_symbol):
            assert name == "SECOND"
            if vt_symbol == "510300.SSE":
                return ContractData(gateway_name=name, symbol="510300", exchange=Exchange.SSE,
                                    name="fixture", product=Product.EQUITY, size=1, pricetick=0.001)
            return None

    backend = WithQmt()
    query = Queries(backend, Config())
    assert query.contract("SECOND", "510300.SSE").vt_symbol == "510300.SSE"
    for hint in ("510300.SH", "510300.SSE", "510300"):
        matches = query.strategy_capabilities("SECOND", hint)
        assert matches["items"] == [dict(gateway="SECOND", vt_symbol="510300.SSE", name="fixture",
                                          valid_strategy_symbol=True, price_tick="0.001",
                                          quantity_step="1", minimum_quantity=None)]
        view = query.view("contracts", "SECOND", search=hint)
        assert [item["vt_symbol"] for item in view["items"]] == ["510300.SSE"]
    assert query.view("contracts", "SECOND", search="950000.SZ")["items"] == []
    before = len(backend.calls)
    assert query.view("contracts", "MOCK", search="510300")["items"] == []
    assert "resolve_contract" not in backend.calls[before:]


def endpoints():
    with socket.socket() as req, socket.socket() as pub:
        req.bind(("127.0.0.1", 0))
        pub.bind(("127.0.0.1", 0))
        return tuple(f"tcp://127.0.0.1:{sock.getsockname()[1]}" for sock in (req, pub))


def test_native_rpc_reconnect_and_stdio(tmp_path):
    os.environ["LANGUAGE"] = "en_US"
    req, pub = endpoints()
    backend = Backend()
    client = PhaseOneClient(req, 100)
    with pytest.raises(RpcError, match="RPC_TIMEOUT"):
        client.call("get_server_status", retry=True)
    server = RpcServer()
    server.register(backend.get_server_status)
    server.register(backend.get_gateway_snapshot)
    server.start(req, pub)
    try:
        assert client.call("get_server_status", retry=True)["instance_id"] == backend.instance
        config = tmp_path / "client.local.toml"
        config.write_text(f'[rpc]\nrequest_address="{req}"\n', encoding="utf-8")

        async def call():
            params = StdioServerParameters(
                command=sys.executable, args=["-c", "from trading_mcp.server import main;main()", "--config", str(config)],
            )
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                assert "send_order" not in tools and "cancel_order" not in tools
                assert tools["get_positions"].annotations.readOnlyHint
                assert tools["get_strategy_capabilities"].annotations.readOnlyHint
                status = (await session.call_tool("get_server_status", {})).structuredContent
                assert {"mcp_source_commit", "mcp_environment_version", "mcp_deployed_at"} <= status.keys()
                assert status["mcp_deployed_at"] is None
                assert status["source_commit"] == "a" * 40
                assert status["environment_version"] == "python-test"
                assert status["deployed_at"] == "2025-12-31T23:00:00+00:00"
                info = await session.call_tool("get_strategy_capabilities", {"gateway": "MOCK", "search": "Demo"})
                assert info.structuredContent["items"][0]["vt_symbol"] == "DEMO.LOCAL"
                result = await session.call_tool("get_positions", {"gateway": "MOCK"})
                assert not result.isError
                assert result.structuredContent["items"][0]["volume"] == 2
        asyncio.run(call())
    finally:
        server.stop()
        server.join()


AUTH = {
    "issuer": "https://auth.example.org", "resource": "https://market.example.org/mcp",
    "audience": "https://market.example.org/mcp", "client_id": "mcp-test",
    "jwks_url": "https://auth.example.org/jwks.json",
}


def test_real_rs256_verifier_signature_and_claims():
    private = generate_private_key(public_exponent=65537, key_size=2048)
    verifier = Verifier(OAuth(**AUTH))
    verifier.keys = SimpleNamespace(get_signing_keys=lambda refresh=False: [
        SimpleNamespace(key_id="test", key=private.public_key()),
    ])
    claims = {
        "sub": "operator", "iss": AUTH["issuer"], "aud": AUTH["audience"], "scope": "mcp:read account:read",
        "client_id": AUTH["client_id"], "iat": int(time.time()), "exp": int(time.time()) + 60,
    }

    async def check():
        def signed(values, typ="at+jwt"):
            return jwt.encode(values, private, algorithm="RS256", headers={"kid": "test", "typ": typ})
        good = await verifier.verify_token(signed(claims))
        assert good.subject == "operator"
        scp = {key: value for key, value in claims.items() if key != "scope"} | {"scp": ["mcp:read", "account:read"]}
        assert set((await verifier.verify_token(signed(scp))).scopes) == {"mcp:read", "account:read"}
        assert await verifier.verify_token(signed(claims, "JWT")) is None
        for invalid in ({"aud": "elsewhere"}, {"client_id": "another"}, {"exp": 5}, {"iss": "https://elsewhere.example"}, {"scp": ["order:submit"]}):
            assert await verifier.verify_token(signed(claims | invalid)) is None
    asyncio.run(check())


def test_streamable_http_auth_and_scopes():
    class Tokens:
        async def verify_token(self, token):
            if token != "fixture":
                return None
            return AccessToken(token=token, client_id="mcp-test", scopes=["mcp:read"], subject="test", resource=AUTH["resource"])

    mcp = create_server(Config(
        server={"transport": "streamable-http"}, oauth=AUTH | {"read_scope_grants": ["status:read"]},
    ), Backend(), Tokens())
    app = mcp.streamable_http_app()

    async def call():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=AUTH["resource"].removesuffix("/mcp")) as client:
                response = await client.get("/.well-known/oauth-protected-resource/mcp")
                assert response.json()["resource"] == AUTH["resource"]
                headers = {"Accept": "application/json, text/event-stream"}
                body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "get_accounts", "arguments": {}}}
                assert (await client.post("/mcp", json=body, headers=headers)).status_code == 401
                headers["Authorization"] = "Bearer fixture"
                forbidden = await client.post("/mcp", json=body, headers=headers)
                assert forbidden.json().get("result", {}).get("structuredContent", {}).get("error") == "INSUFFICIENT_SCOPE", forbidden.text
                body["params"]["name"] = "get_strategy_capabilities"
                refused = await client.post("/mcp", json=body, headers=headers)
                assert refused.json()["result"]["structuredContent"]["error"] == "INSUFFICIENT_SCOPE"
                body["params"]["name"] = "list_gateways"
                allowed = await client.post("/mcp", json=body, headers=headers)
                assert "MOCK" in allowed.json()["result"]["structuredContent"]["gateways"]
    asyncio.run(call())


def test_phase3_scopes_control_order_tools(tmp_path, monkeypatch):
    from trading_mcp.order_rpc import OrderClient

    calls = []

    def observe(_client, method, *args, retry=False):
        calls.append(method)
        if method == "get_trading_protocol":
            return {"version": 1, "durable_request_ids": True, "oauth_confirmation": True, "gateways": ["MOCK"]}
        assert method == "preview_trading_intent" and args[2] == "test"
        return {"valid": True}

    monkeypatch.setattr(OrderClient, "call", observe)

    class Tokens:
        async def verify_token(self, token):
            scopes = ["mcp:read"] + (["trading:preview"] if token == "preview" else [])
            return AccessToken(token=token, client_id="mcp-test", scopes=scopes, subject="test", resource=AUTH["resource"])

    mcp = create_server(Config(server={"transport": "streamable-http"}, oauth=AUTH,
                               permissions={"read_only": False, "allowed_gateways": ["MOCK"],
                                            "state_file": tmp_path / "ops.sqlite3"},
                               order_socket=tmp_path / "orders.sock"), Backend(), Tokens())
    order = dict(gateway="MOCK", account="fixture", symbol="DEMO", exchange="LOCAL", direction="LONG",
                 offset="OPEN", order_type="LIMIT", price="100", volume="1", time_in_force="GTC",
                 post_only=False, reduce_only=False)
    app = mcp.streamable_http_app()

    async def check():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://market.example.org") as client:
                async def request(name, token, arguments):
                    result = await client.post("/mcp", headers={"Accept": "application/json, text/event-stream",
                                                               "Authorization": "Bearer " + token},
                                               json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                     "params": {"name": name, "arguments": arguments}})
                    return result.json()["result"]
                denied = await request("preview_order", "readonly", {"order": order})
                assert denied["structuredContent"]["error"] == "INSUFFICIENT_SCOPE"
                assert (await request("preview_order", "preview", {"order": order}))["structuredContent"]["ok"]
                send = await request("send_order", "preview", {"request_id": "x", "digest": "y", "confirm": True})
                assert send["structuredContent"]["error"] == "INSUFFICIENT_SCOPE"

    asyncio.run(check())
    assert calls == ["get_trading_protocol", "preview_trading_intent"]
