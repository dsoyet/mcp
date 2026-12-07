import pytest

from trading_mcp.config import Config
from trading_mcp.queries import Queries
from trading_mcp.rpc_client import RpcError


class Backend:
    def __init__(self):
        self.states = {"ONE": "cached", "TWO": "live"}
        self.items = {"ONE": [], "TWO": [
            {"gateway_name": "TWO", "vt_positionid": f"TWO.{n}", "volume": n}
            for n in (1, 2)
        ]}

    def call(self, method, gateway=None, retry=False):
        status = {name: {"enabled": True, "positions_initialized": state == "live",
                         "state": "READY" if state == "live" else "DISCONNECTED"}
                  for name, state in self.states.items()}
        if method == "get_server_status":
            return {"instance_id": "one", "recorded_at": "2026-12-07T02:00:00+00:00",
                    "gateways": status, "oms_snapshots": {"state": "ready"}}
        state = self.states[gateway]
        return {
            "instance_id": "one", "status": status[gateway], "positions": [],
            "account_positions": {"positions": {
                "state": state, "sync_complete": state != "unavailable",
                "gateway_status": status[gateway]["state"],
                "data_at": "2026-12-07T01:00:00+00:00" if state != "unavailable" else None,
                "snapshot_at": "2026-12-07T01:00:01+00:00" if state == "cached" else None,
                "snapshot_age_seconds": 3599 if state == "cached" else None,
                "items": self.items[gateway],
            }},
        }


def test_complete_cached_empty_and_unavailable_are_distinct():
    backend = Backend()
    queries = Queries(backend, Config())
    mixed = queries.view("positions")
    assert mixed["data_state"] == "mixed"
    assert mixed["gateways"]["ONE"]["record_count"] == 0
    assert mixed["gateways"]["TWO"]["state"] == "live"
    cached = queries.view("positions", "ONE")
    assert cached["data_state"] == "cached" and cached["sync_complete"]
    assert cached["recorded_at"] != cached["data_at"] != cached["snapshot_at"]
    assert queries.gateway_snapshot("ONE")["tables"]["positions"]["state"] == "cached"
    backend.states["ONE"] = "unavailable"
    absent = queries.view("positions", "ONE")
    assert absent["data_state"] == "unavailable" and not absent["sync_complete"]


def test_paging_rejects_changed_content_even_if_ids_and_count_stay_the_same():
    backend = Backend()
    queries = Queries(backend, Config())
    first = queries.view("positions", "TWO", limit=1)
    assert queries.view("positions", "TWO", limit=1, token=first["next_cursor"])["items"][0]["volume"] == 2
    backend.items["TWO"][1]["volume"] = 7
    with pytest.raises(RpcError, match="INVALID_OR_STALE_CURSOR"):
        queries.view("positions", "TWO", limit=1, token=first["next_cursor"])
