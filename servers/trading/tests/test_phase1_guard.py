from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from vnpy.rpc import RpcServer
from vnpy.trader.constant import Direction, Exchange, OrderType, Product, Status
from vnpy.trader.object import ContractData, OrderData

from trading_mcp.config import Config
from trading_mcp.phase1_guard import TradingGuard
from trading_mcp.queries import Queries
from trading_mcp.rpc_client import PhaseOneClient, RpcError
from trading_mcp.transactions import Cancel, Order, Transactions

from test_trading import AUTH, Backend, endpoints


def test_guarded_native_dispatch_and_atomic_duplicate(tmp_path):
    backend = Backend()
    native = []
    runtime = SimpleNamespace(
        policy=SimpleNamespace(allow_trading=True),
        entry=lambda gateway: {"kind": "qmt"},
        snapshot=backend.get_server_status,
    )
    contract = ContractData(gateway_name="MOCK", symbol="DEMO", exchange=Exchange.LOCAL,
                            name="Demo", product=Product.FUTURES, size=10, pricetick=1)
    existing = OrderData(
        gateway_name="MOCK", symbol="DEMO", exchange=Exchange.LOCAL, orderid="existing",
        type=OrderType.LIMIT, direction=Direction.LONG, status=Status.NOTTRADED,
        datetime=datetime.now(timezone.utc),
    )
    gate = SimpleNamespace(source_account="sample", resolve_contract=lambda _: contract,
                           execution_view=lambda _: [existing], prepare_order=lambda _: None,
                           check_execution_funds=lambda _: None)
    runtime.snapshot = lambda: {"gateways": {"MOCK": {"state": "READY", "trading_ready": True,
                                                     "account_initialized": True, "trading_account": gate.source_account}}}
    main = SimpleNamespace(
        runtime=runtime, gateways={"MOCK": gate},
        get_contract=lambda symbol: contract, get_order=lambda order_id: existing,
        send_order=lambda request, gateway: native.append(("submit", request, gateway)) or "MOCK.42",
        cancel_order=lambda request, gateway: native.append(("cancel", request, gateway)),
    )
    transaction_key = tmp_path / "transaction.key"
    transaction_key.write_bytes(bytes(range(32)))
    guard = TradingGuard(main, {
        "transaction_key_file": transaction_key,
        "trading_subject": "operator", "stop_file": tmp_path / "stop",
    }, tmp_path / "server.sqlite3")
    rpc = RpcServer()
    rpc.register(backend.get_server_status)
    rpc.register(backend.get_gateway_snapshot)
    guard.install(rpc)
    req, pub = endpoints()
    rpc.start(req, pub)
    try:
        cfg = Config(server={"transport": "streamable-http"}, oauth=AUTH,
                     transaction_key_file=transaction_key, rpc={"request_address": req}, permissions={
            "read_only": False, "state_file": tmp_path / "client.sqlite3",
            "trading_subject": "operator",
        })
        client = PhaseOneClient(req, 1000)
        with pytest.raises(RpcError, match="RPC_REJECTED"):
            client.call("send_order", None, "MOCK")
        service = Transactions(cfg, Queries(client, cfg))
        order = Order(gateway="MOCK", account="sample", symbol="DEMO", exchange="LOCAL",
                      direction="LONG", offset="OPEN", order_type="LIMIT",
                      price="500", volume="200000")
        invalid = client.call("execute_trading_intent", "0" * 32, "submit", order.model_dump(mode="json"), {})
        assert invalid["code"] == "INVALID_SERVICE_CONFIRMATION"
        for action, intent in (("submit", order), ("cancel", Cancel(gateway="MOCK", account="sample", vt_orderid="MOCK.existing"))):
            operation = service.prepare(action, intent, actor="operator")
            oid = operation["request_id"]
            with pytest.raises(RpcError, match="EXPLICIT_CONFIRMATION_REQUIRED"):
                service.execute(oid, action, actor="operator", digest=operation["digest"])
            with pytest.raises(RpcError, match="NOT_FOUND"):
                service.execute(oid, action, actor="someone-else", digest=operation["digest"], confirm=True)
            with ThreadPoolExecutor(max_workers=2) as workers:
                attempts = [workers.submit(service.execute, oid, action, actor="operator",
                                           digest=operation["digest"], confirm=True) for _ in range(2)]
                assert {item.result()["state"] for item in attempts} <= {"ACCEPTED", "UNKNOWN"}
            assert service.status(oid, actor="operator")["state"] == "ACCEPTED"
        assert [(kind, gateway) for kind, _, gateway in native] == [("submit", "MOCK"), ("cancel", "MOCK")]
        gate.source_account = "discovered"
        assert not client.call("get_trading_permissions", "MOCK", "sample")["ok"]
        assert client.call("get_trading_permissions", "MOCK", "discovered")["actions"]["submit"]
        (tmp_path / "stop").touch()
        assert client.call("get_trading_permissions", "MOCK", "discovered")["actions"] == {
            "preview": True, "submit": False, "cancel": False,
        }
    finally:
        rpc.stop()
        rpc.join()
