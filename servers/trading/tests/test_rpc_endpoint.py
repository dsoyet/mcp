import pytest
from pydantic import ValidationError

from trading_mcp.config import Rpc


@pytest.mark.parametrize("address", ["172.21.11.246", "10.5.2.1", "192.168.50.3"])
def test_private_rpc_requires_an_explicit_trust_boundary(address):
    endpoint = f"tcp://{address}:4101"
    with pytest.raises(ValidationError):
        Rpc(request_address=endpoint)
    assert Rpc(request_address=endpoint, trusted_private_endpoint=True).request_address == endpoint


@pytest.mark.parametrize("address", ["8.8.8.8", "0.0.0.0", "169.254.1.2", "test.invalid"])
def test_private_rpc_rejects_other_remote_addresses(address):
    with pytest.raises(ValidationError):
        Rpc(request_address=f"tcp://{address}:4101", trusted_private_endpoint=True)
