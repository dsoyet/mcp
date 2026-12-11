import ipaddress
import os
from decimal import Decimal
from pathlib import Path
import tomllib
from typing import Literal
from urllib.parse import urlsplit

from platformdirs import user_config_path, user_state_path
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Server(Strict):
    name: str = "Trading MCP"
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)


class Rpc(Strict):
    request_address: str = "tcp://127.0.0.1:4101"
    trusted_private_endpoint: bool = False
    timeout_ms: int = Field(default=6000, ge=100, le=30000)
    language: str = "en_US"
    timezone: str = "UTC"

    @model_validator(mode="after")
    def local_endpoint(self):
        address = urlsplit(self.request_address)
        host = ipaddress.ip_address(address.hostname or "")
        private = isinstance(host, ipaddress.IPv4Address) and any(
            host in ipaddress.IPv4Network(network)
            for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        )
        if (address.scheme != "tcp" or not address.port or address.path
                or address.query or address.fragment or address.username is not None
                or not (host.is_loopback or (self.trusted_private_endpoint and private))):
            raise ValueError("RPC requires loopback or an explicitly trusted private IPv4 endpoint")
        return self


class OAuth(Strict):
    issuer: str
    audience: str
    resource: str
    jwks_url: str
    client_id: str
    access_scope: str = "mcp:read"
    read_scope_grants: list[Literal[
        "status:read", "market:read", "account:read", "position:read", "order:read"
    ]] = Field(default_factory=list)

    @model_validator(mode="after")
    def https_urls(self):
        for value in (self.issuer, self.resource, self.jwks_url):
            url = urlsplit(value)
            if url.scheme != "https" or not url.hostname or url.username or url.fragment or url.query:
                raise ValueError("OAuth endpoint URLs must be HTTPS URLs")
        if not self.audience or not self.client_id or not self.access_scope:
            raise ValueError("OAuth audience, client and access scope are required")
        return self


class Permissions(Strict):
    read_only: bool = True
    qmt_read_only_preview: bool = False
    allowed_gateways: list[str] = Field(default_factory=list)
    trading_gateways: list[str] = Field(default_factory=list)
    subscribe: bool = True
    track_trade_history: bool = False
    trading_accounts: list[str] = Field(default_factory=list)
    trading_subjects: list[str] = Field(default_factory=list)
    native_qmt_rules: bool = False
    trading_symbols: list[str] = Field(default_factory=list)
    max_order_volume: Decimal = Field(default=Decimal("0"), ge=0, allow_inf_nan=False)
    max_order_notional: Decimal = Field(default=Decimal("0"), ge=0, allow_inf_nan=False)
    state_file: Path = Field(default_factory=lambda: user_state_path("trading-mcp") / "operations.sqlite3")

    @model_validator(mode="after")
    def trading_policy(self):
        if self.qmt_read_only_preview and (not self.read_only or not self.allowed_gateways):
            raise ValueError("QMT read-only previews require an explicit gateway allowlist")
        if self.native_qmt_rules:
            if (self.read_only or not self.trading_gateways or not self.trading_accounts or
                    self.trading_symbols or self.max_order_volume or self.max_order_notional):
                raise ValueError("Native QMT rules require explicit venue and account binding without local symbol or size limits")
        elif not self.read_only and not (
            self.allowed_gateways and self.trading_accounts and self.trading_symbols
            and self.max_order_volume > 0 and self.max_order_notional > 0
        ):
            raise ValueError("Trading mode requires explicit allowlists and positive limits")
        if set(self.trading_gateways) - set(self.allowed_gateways):
            raise ValueError("Trading gateways must also be in the read allowlist")
        return self


class Config(Strict):
    server: Server = Field(default_factory=Server)
    rpc: Rpc = Field(default_factory=Rpc)
    permissions: Permissions = Field(default_factory=Permissions)
    market_wait_seconds: float = Field(default=4, ge=0.1, le=10)
    market_stale_seconds: int = Field(default=60, ge=1, le=86400)
    oauth: OAuth | None = None
    order_socket: Path | None = None
    order_gateway: str | None = None
    order_gateways: tuple[str, ...] = ()
    transaction_key_file: Path | None = None

    @model_validator(mode="after")
    def transport(self):
        if self.server.transport not in {"stdio", "streamable-http"}:
            raise ValueError("Unsupported MCP transport")
        if self.server.transport == "streamable-http":
            if not ipaddress.ip_address(self.server.host).is_loopback or self.oauth is None:
                raise ValueError("HTTP requires loopback binding and OAuth")
        if self.order_socket is not None and (
            not self.order_socket.is_absolute() or self.server.transport != "streamable-http"
            or not self.allowed_order_gateways
            or not self.allowed_order_gateways.issubset(self.permissions.allowed_gateways)
            or not self.permissions.read_only
        ):
            raise ValueError("Order RPC requires HTTP OAuth, an allowed gateway, and legacy mutations disabled")
        if self.permissions.qmt_read_only_preview and self.order_socket is not None:
            raise ValueError("Configure only one order preview route")
        if self.transaction_key_file is not None and (
            self.permissions.read_only or self.server.transport != "streamable-http"
            or self.order_socket is not None or not self.permissions.trading_gateways
            or not self.permissions.trading_subjects
        ):
            raise ValueError("OAuth confirmations require HTTP and an explicit trading gateway allowlist")
        if self.permissions.native_qmt_rules and self.transaction_key_file is None:
            raise ValueError("Native QMT rules require scoped OAuth confirmation")
        return self

    @property
    def allowed_order_gateways(self) -> set[str]:
        return set(self.order_gateways) | ({self.order_gateway} if self.order_gateway else set())


def load(path: Path | None = None) -> Config:
    env_path = os.environ.get("TRADING_MCP_CONFIG")
    path = path or (Path(env_path) if env_path else None)
    default = user_config_path("trading-mcp") / "config.toml"
    if path or default.is_file():
        with (path or default).open("rb") as source:
            data = tomllib.load(source)
    else:
        data = {}
    if endpoint := os.environ.get("TRADING_MCP_RPC_ADDRESS"):
        data.setdefault("rpc", {})["request_address"] = endpoint
    if policy_file := os.environ.get("TRADING_MCP_TRADING_POLICY"):
        with Path(policy_file).open("rb") as source:
            overlay = tomllib.load(source)
        fields = {"trading_accounts", "trading_subjects"}
        if not data.get("permissions", {}).get("native_qmt_rules"):
            fields.update({"trading_symbols", "max_order_volume", "max_order_notional"})
        if set(overlay) != fields:
            raise ValueError("Invalid host-local Trading MCP venue policy")
        data.setdefault("permissions", {}).update(overlay)
    if key_file := os.environ.get("TRADING_MCP_TRANSACTION_KEY"):
        data["transaction_key_file"] = key_file
    return Config.model_validate(data)
