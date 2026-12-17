from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trading_mcp.queries import Queries
from trading_mcp.rpc_client import RpcError


def test_commission_gateway_filter_and_precision():
    rpc = Mock()
    config = SimpleNamespace(permissions=SimpleNamespace(allowed_gateways=["ctp", "ib"]))
    status = {"instance_id": "test", "gateways": {g: {"kind": g} for g in ("ctp", "ib", "hidden")}}
    rpc.call.side_effect = [status, status, status, {"OpenRatioByMoney": 6e-8}]
    query = Queries(rpc, config)
    for gateway in ("hidden", "ib"):
        with pytest.raises(RpcError):
            query.commission_rate(gateway, "A2705.DCE")
    assert query.commission_rate("ctp", "A2705.DCE")["OpenRatioByMoney"] == 6e-8
    rpc.call.assert_called_with("get_commission_rate", "ctp", "A2705.DCE")
