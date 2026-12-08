from trading_mcp.config import Config
from trading_mcp.queries import Queries
from trading_mcp.rpc_client import RpcError
import pytest


class Backend:
    def __init__(self):
        self.calls = []

    def call(self, name, *args, **kwargs):
        self.calls.append((name, args))
        if name == "get_server_status":
            return {"instance_id": "fixture", "gateways": {"PAPI": {}, "SPOT": {}}}
        if name == "get_income_capability":
            return {"supported": args[0] == "PAPI"}
        return {"ok": True, "data_state": "cached", "complete_in_scope": False}


def test_income_tools_delegate_filters_and_reject_unsupported_gateway():
    backend = Backend()
    query = Queries(backend, Config())
    fields = (None, None, "FUNDING_FEE", "USDT", None, None)
    assert query.income("SPOT", *fields, limit=100)["error"] == "INCOME_UNSUPPORTED"
    assert query.income("PAPI", *fields, group_by=["contract"], summary=True)["data_state"] == "cached"
    name, args = backend.calls[-1]
    assert name == "get_income_summary" and args[-1] == ["contract"]
    assert args[1]["income_type"] == "FUNDING_FEE"


def test_multi_gateway_checks_every_gateway_before_query():
    backend = Backend()
    params = (None, None, None, None, None, None, None)
    query = Queries(backend, Config(permissions={"allowed_gateways": ["PAPI"]}))
    with pytest.raises(RpcError, match="GATEWAY_NOT_CONFIGURED_OR_ALLOWED"):
        query.income(*params, gateways=["PAPI", "SPOT"], product_type="BFUSD", summary=True)
    assert not any(name == "get_income_summary" for name, _ in backend.calls)
    query = Queries(backend, Config())
    assert query.income(*params, gateways=["PAPI", "SPOT"], product_type="BFUSD", summary=True)["ok"]
    assert backend.calls[-1][1][0] == ["PAPI", "SPOT"]
    assert backend.calls[-1][1][1]["product_type"] == "BFUSD"
