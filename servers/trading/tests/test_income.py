from trading_mcp.config import Config
from trading_mcp.queries import Queries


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
