from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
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


@pytest.mark.parametrize(("oauth", "qmt_native"), [(False, False), (True, False), (True, True)])
def test_guarded_native_dispatch_and_atomic_duplicate(tmp_path, oauth, qmt_native):
    backend = Backend()
    native = []
    runtime = SimpleNamespace(
        policy=SimpleNamespace(allow_trading=True),
        entry=lambda gateway: {"enable_trading": True, "kind": "qmt" if qmt_native else "mock"},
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
    if qmt_native:
        runtime.snapshot = lambda: {"gateways": {"MOCK": {"state": "READY", "trading_ready": True}}}
    main = SimpleNamespace(
        runtime=runtime, gateways={"MOCK": gate},
        get_contract=lambda symbol: contract, get_order=lambda order_id: existing,
        send_order=lambda request, gateway: native.append(("submit", request, gateway)) or "MOCK.42",
        cancel_order=lambda request, gateway: native.append(("cancel", request, gateway)),
    )
    public = tmp_path / "operator.pem"
    public.write_bytes(backend.key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
    transaction_key = tmp_path / "transaction.key"
    transaction_key.write_bytes(bytes(range(32)))
    authentication = {"transaction_key_file": transaction_key} if oauth else {"public_key_file": public}
    limits = ({"native_qmt_rules": True} if qmt_native else
              {"symbols": ["DEMO.LOCAL"], "max_order_volume": 2, "max_order_notional": 1000})
    guard = TradingGuard(main, {
        **authentication,
        "accounts": {"MOCK": {"account": "sample", "actors": ["operator"], **limits}},
    }, tmp_path / "server.sqlite3")
    rpc = RpcServer()
    rpc.register(backend.get_server_status)
    rpc.register(backend.get_gateway_snapshot)
    guard.install(rpc)
    req, pub = endpoints()
    rpc.start(req, pub)
    try:
        transport = ({"server": {"transport": "streamable-http"}, "oauth": AUTH,
                      "transaction_key_file": transaction_key} if oauth else {})
        client_limits = ({"native_qmt_rules": True} if qmt_native else
                         {"trading_symbols": ["DEMO.LOCAL"], "max_order_volume": 2, "max_order_notional": 1000})
        cfg = Config(**transport, rpc={"request_address": req}, permissions={
            "read_only": False, "state_file": tmp_path / "client.sqlite3",
            "allowed_gateways": ["MOCK"], "trading_accounts": ["sample"],
            "trading_gateways": ["MOCK"], "trading_subjects": ["operator"],
            **client_limits,
        })
        client = PhaseOneClient(req, 1000)
        with pytest.raises(RpcError, match="RPC_REJECTED"):
            client.call("send_order", None, "MOCK")
        service = Transactions(cfg, Queries(client, cfg))
        order = Order(gateway="MOCK", account="sample", symbol="DEMO", exchange="LOCAL",
                      direction="LONG", offset="OPEN", order_type="LIMIT",
                      price="500" if qmt_native else "5", volume="200000" if qmt_native else "1")
        invalid = client.call("execute_trading_intent", "0" * 32, "submit", order.model_dump(mode="json"), {})
        assert invalid["code"] == "INVALID_OPERATOR_APPROVAL"
        for action, intent in (("submit", order), ("cancel", Cancel(gateway="MOCK", account="sample", vt_orderid="MOCK.existing"))):
            operation = service.prepare(action, intent, actor="operator")
            oid = operation["request_id"]
            if oauth:
                with pytest.raises(RpcError, match="EXPLICIT_CONFIRMATION_REQUIRED"):
                    service.execute(oid, action, actor="operator", digest=operation["digest"])
                with pytest.raises(RpcError, match="NOT_FOUND"):
                    service.execute(oid, action, actor="someone-else", digest=operation["digest"], confirm=True)
            else:
                service.approve(oid, operation["digest"], backend.key)
            with ThreadPoolExecutor(max_workers=2) as workers:
                attempts = [workers.submit(service.execute, oid, action, actor="operator",
                                           digest=operation["digest"], confirm=True) for _ in range(2)]
                assert {item.result()["state"] for item in attempts} <= {"ACCEPTED", "UNKNOWN"}
            assert service.status(oid, actor="operator")["state"] == "ACCEPTED"
        assert [(kind, gateway) for kind, _, gateway in native] == [("submit", "MOCK"), ("cancel", "MOCK")]
    finally:
        rpc.stop()
        rpc.join()
