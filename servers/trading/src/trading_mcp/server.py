import argparse
import asyncio
from importlib import import_module
import os
from pathlib import Path
import signal
from typing import Annotated, Any
from urllib.parse import urlsplit

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse

from .auth import Verifier, auth_settings
from .config import Config, load
from .order_rpc import Label, OrderClient
from .queries import Limit, Queries, error
from .rpc_client import PhaseOneClient, RpcError
from .transactions import Order, Cancel, Transactions

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
SUBSCRIBE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
TRADE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)


def create_server(config: Config, rpc=None, verifier=None) -> FastMCP:
    http = config.server.transport == "streamable-http"
    if rpc is None:
        os.environ["LANGUAGE"] = config.rpc.language
        # vn.py installs a SIGINT handler on import, which requires the main thread.
        handler = signal.getsignal(signal.SIGINT)
        try:
            import_module("vnpy.rpc")
        finally:
            signal.signal(signal.SIGINT, handler)
        rpc = PhaseOneClient(config.rpc.request_address, config.rpc.timeout_ms)
    query = Queries(rpc, config)
    order_backend = OrderClient(config.order_socket) if config.order_socket is not None else None
    trading = Transactions(config, query, order_backend) if not config.permissions.read_only else None
    oauth = {}
    if http:
        authority = urlsplit(config.oauth.resource).netloc
        oauth = {
            "token_verifier": verifier or Verifier(config.oauth),
            "auth": auth_settings(config.oauth),
            "transport_security": TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[authority, "127.0.0.1:*", "localhost:*", "[::1]:*"],
                allowed_origins=[f"https://{authority}"],
            ),
        }
    app = FastMCP(
        config.server.name, host=config.server.host, port=config.server.port,
        stateless_http=True, json_response=True, **oauth,
    )

    async def dispatch(scopes, function, *args, subject=False, **kwargs):
        actor = "local"
        if http:
            token = get_access_token()
            granted = set(token.scopes) if token else set()
            if config.oauth.access_scope in granted:
                granted.update(config.oauth.read_scope_grants)
            if token is None or not set(scopes) <= granted:
                return error("INSUFFICIENT_SCOPE")
            actor = getattr(token, "subject", None)
            if subject and not actor:
                return error("AUTHENTICATED_SUBJECT_REQUIRED")
        try:
            if subject:
                kwargs["actor"] = actor
            return await asyncio.to_thread(function, *args, **kwargs)
        except RpcError as exc:
            return error(exc.code)

    @app.custom_route("/healthz", methods=["GET"])
    async def health(_request):
        try:
            state = await asyncio.to_thread(query.status)
            ready = bool(state["rpc_active"])
        except RpcError:
            ready = False
        return JSONResponse({"ready": ready}, status_code=200 if ready else 503)

    @app.tool(annotations=READ, structured_output=True)
    async def get_server_status() -> dict[str, Any]:
        """Return configured, authorized gateway states and the server instance."""
        return await dispatch(("status:read",), query.status)

    @app.tool(annotations=READ, structured_output=True)
    async def list_gateways() -> dict[str, Any]:
        """Discover configured gateways and their connection states."""
        return await dispatch(("status:read",), query.status)

    @app.tool(annotations=READ, structured_output=True)
    async def get_gateway_status(gateway: str) -> dict[str, Any]:
        """Return the connection and synchronization evidence for one gateway."""
        return await dispatch(("status:read",), query.status, gateway)

    @app.tool(annotations=READ, structured_output=True)
    async def get_gateway_capabilities(gateway: str) -> dict[str, Any]:
        """Return available capability evidence; history may vary by contract."""
        result = await dispatch(("status:read", "market:read"), query.capabilities, gateway)
        return result

    @app.tool(annotations=READ, structured_output=True)
    async def get_strategy_capabilities(gateway: str | None = None, search: str | None = None,
                                        limit: Limit = 20, cursor: str | None = None) -> dict[str, Any]:
        """Discover regional gateways and native order options. Without search, summaries only.
        Search by contract name, code or vt_symbol. Null means unknown.
        """
        return await dispatch(("status:read", "market:read", "account:read"),
                              query.strategy_capabilities, gateway, search, limit, cursor)

    @app.tool(annotations=READ, structured_output=True)
    async def get_gateway_snapshot(gateway: str, limit_per_table: Limit = 10) -> dict[str, Any]:
        """Read a bounded atomic OMS snapshot with table counts and sync flags."""
        return await dispatch(
            ("status:read", "account:read", "position:read", "order:read", "market:read"),
            query.gateway_snapshot, gateway, limit_per_table,
        )

    @app.tool(annotations=READ, structured_output=True)
    async def get_accounts(gateway: str | None = None, account: str | None = None,
                           limit: Limit = 50, cursor: str | None = None) -> dict[str, Any]:
        """Read live or last synchronized account values. Cached values are historical and cannot confirm funds available now. Unavailable means no trusted data."""
        return await dispatch(("account:read",), query.view, "accounts", gateway, account, limit=limit, token=cursor)

    @app.tool(annotations=READ, structured_output=True)
    async def get_income_history(
        gateway: str | None = None, account: str | None = None, contract: str | None = None,
        income_type: str | None = None, asset: str | None = None, start: str | None = None,
        end: str | None = None, limit: Limit = 100, cursor: str | None = None,
        gateways: list[str] | None = None, product_type: str | None = None,
        product_id: str | None = None, original_income_type: str | None = None,
    ) -> dict[str, Any]:
        """Read exchange ledger entries for gateway or gateways, default 24h. Use offset ISO 8601, end exclusive. For BFUSD payouts use product_type=BFUSD and income_type=EARN_REWARD. Check per-source coverage."""
        return await dispatch(("account:read",), query.income, gateway, account, contract, income_type,
                              asset, start, end, limit, cursor, gateways=gateways, product_type=product_type,
                              product_id=product_id, original_income_type=original_income_type)

    @app.tool(annotations=READ, structured_output=True)
    async def get_income_summary(
        gateway: str | None = None, account: str | None = None, contract: str | None = None,
        income_type: str | None = None, asset: str | None = None, start: str | None = None,
        end: str | None = None, group_by: list[str] | None = None,
        gateways: list[str] | None = None, product_type: str | None = None,
        product_id: str | None = None, original_income_type: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate exchange ledger rows for gateway or gateways, split by original asset. Group by gateway, account, contract, income_type, original_income_type, asset, product_type, or product_id. Trading, Earn and interest income are separate. Transfers are excluded from net income. Check per-source coverage."""
        return await dispatch(("account:read",), query.income, gateway, account, contract, income_type,
                              asset, start, end, group_by=group_by, summary=True, gateways=gateways,
                              product_type=product_type, product_id=product_id, original_income_type=original_income_type)

    @app.tool(annotations=READ, structured_output=True)
    async def get_positions(gateway: str | None = None, account: str | None = None, contract: str | None = None,
                            limit: Limit = 50, cursor: str | None = None) -> dict[str, Any]:
        """Read live or last synchronized positions. Zero means empty only for a complete result. Cached positions cannot establish current exposure. Contract is the native vt_symbol."""
        return await dispatch(("position:read",), query.view, "positions", gateway, account, contract, limit=limit, token=cursor)

    @app.tool(annotations=READ, structured_output=True)
    async def get_orders(gateway: str | None = None, account: str | None = None, contract: str | None = None,
                         limit: Limit = 50, cursor: str | None = None) -> dict[str, Any]:
        """Read cached orders within the available synchronization scope."""
        return await dispatch(("order:read",), query.view, "orders", gateway, account, contract, limit=limit, token=cursor)

    @app.tool(annotations=READ, structured_output=True)
    async def get_active_orders(gateway: str | None = None, account: str | None = None, contract: str | None = None,
                                limit: Limit = 50, cursor: str | None = None) -> dict[str, Any]:
        """Read the active-order cache; an unsynchronized cache is not evidence of zero orders."""
        return await dispatch(("order:read",), query.view, "active_orders", gateway, account, contract, limit=limit, token=cursor)

    @app.tool(annotations=READ, structured_output=True)
    async def get_order(vt_orderid: str, gateway: str) -> dict[str, Any]:
        """Find an order by full vn.py vt_orderid and its gateway."""
        return await dispatch(("order:read",), query.view, "orders", gateway, identity=vt_orderid, limit=1)

    @app.tool(annotations=READ, structured_output=True)
    async def get_trades(gateway: str | None = None, account: str | None = None, contract: str | None = None,
                         limit: Limit = 50, cursor: str | None = None) -> dict[str, Any]:
        """Read cached fills and reported sync coverage. Does not expand the tracked history scope."""
        return await dispatch(("order:read",), query.trades, gateway, account, contract, limit, cursor)

    @app.tool(annotations=READ, structured_output=True)
    async def get_contracts(gateway: str | None = None, exchange: str | None = None,
                            limit: Limit = 50, cursor: str | None = None) -> dict[str, Any]:
        """List cached native contracts with paging."""
        return await dispatch(("market:read",), query.view, "contracts", gateway, exchange=exchange, limit=limit, token=cursor)

    @app.tool(annotations=READ, structured_output=True)
    async def get_commission_rate(gateway: str, vt_symbol: str) -> dict[str, Any]:
        """Query the logged-in CTP account's raw futures commission ratios per money and lot."""
        return await dispatch(("account:read",), query.commission_rate, gateway, vt_symbol)

    @app.tool(annotations=READ, structured_output=True)
    async def get_contract(gateway: str, vt_symbol: str) -> dict[str, Any]:
        """Find a contract by gateway and full symbol. QMT resolves uncached securities from the venue."""
        return await dispatch(("market:read",), query.view, "contracts", gateway, contract=vt_symbol, limit=1)

    @app.tool(annotations=READ, structured_output=True)
    async def search_contracts(search: str, gateway: str | None = None, exchange: str | None = None,
                               limit: Limit = 50, cursor: str | None = None) -> dict[str, Any]:
        """Search cached names or symbols. QMT also resolves exact security codes without a market subscription."""
        return await dispatch(("market:read",), query.view, "contracts", gateway, exchange=exchange, search=search, limit=limit, token=cursor)

    @app.tool(annotations=SUBSCRIBE if config.permissions.subscribe else READ, structured_output=True)
    async def get_tick(gateway: str, vt_symbol: str) -> dict[str, Any]:
        """Read a tick and its freshness. May briefly lease a market subscription; stale ticks are marked."""
        return await dispatch(("market:read",), query.tick, gateway, vt_symbol)

    @app.tool(annotations=READ, structured_output=True)
    async def get_ticks(gateway: str | None = None,
                        vt_symbols: Annotated[list[str], Field(max_length=100)] | None = None,
                        exchange: str | None = None, limit: Limit = 50, cursor: str | None = None) -> dict[str, Any]:
        """Return paged latest ticks from the OMS cache."""
        return await dispatch(("market:read",), query.view, "ticks", gateway, contract=vt_symbols, exchange=exchange, limit=limit, token=cursor)

    @app.tool(annotations=READ, structured_output=True)
    async def get_bars(gateway: str, vt_symbol: str, interval: str, start: str, end: str, limit: Limit = 200) -> dict[str, Any]:
        """Query bounded gateway history with a vn.py Interval name and ISO timestamps with time zones."""
        return await dispatch(("market:read",), query.bars, gateway, vt_symbol, interval, start, end, limit)

    if config.permissions.subscribe:
        @app.tool(annotations=SUBSCRIBE, structured_output=True)
        async def subscribe_market_data(gateway: str, vt_symbol: str) -> dict[str, Any]:
            """Lease a shared subscription for a limited time. Returns a lease ID for early release."""
            return await dispatch(("market:read",), query.subscribe, gateway, vt_symbol)

        @app.tool(annotations=SUBSCRIBE, structured_output=True)
        async def release_market_data(lease_id: Annotated[str, Field(min_length=32, max_length=32)]) -> dict[str, Any]:
            """Release this lease. Shared or unsupported upstream subscriptions may remain active."""
            return await dispatch(("market:read",), query.release, lease_id)

    if config.permissions.track_trade_history:
        @app.tool(annotations=SUBSCRIBE, structured_output=True)
        async def track_trade_history(gateway: str, vt_symbol: str) -> dict[str, Any]:
            """Persistently track a contract for future fill reconciliation. Requires explicit server policy."""
            return await dispatch(("order:read",), query.track_trade_history, gateway, vt_symbol)

    if config.permissions.qmt_read_only_preview:
        @app.tool(annotations=READ, structured_output=True)
        async def get_trading_permissions(gateway: Label, account: Label) -> dict[str, Any]:
            """Read the effective permission boundary for read-only QMT access."""
            return await dispatch(("status:read", "order:read"), query.qmt_read_only_permissions, gateway, account)

        @app.tool(annotations=READ, structured_output=True)
        async def preview_order(order: Order) -> dict[str, Any]:
            """Validate a QMT limit order against live contract metadata without an execution intent."""
            return await dispatch(("order:read",), query.qmt_preview, "submit", order)

        @app.tool(annotations=READ, structured_output=True)
        async def preview_cancel(order: Cancel) -> dict[str, Any]:
            """Confirm a QMT order is active without requesting cancellation."""
            return await dispatch(("order:read",), query.qmt_preview, "cancel", order)

    elif trading is not None:
        def trading_subject_allowed():
            token = get_access_token()
            return token is not None and bool(token.subject) and (
                config.permissions.trading_subject is None or token.subject == config.permissions.trading_subject
            )

        def trading_meta(scope):
            if config.oauth is None:
                return None
            return {"securitySchemes": [{"type": "oauth2", "scopes": [config.oauth.access_scope, scope]}]}

        @app.tool(annotations=READ, structured_output=True)
        async def get_trading_permissions(gateway: Label, account: Label) -> dict[str, Any]:
            def permissions(*, actor):
                trading.check_venue(gateway, account)
                if order_backend is not None:
                    return order_backend.call("get_trading_permissions", gateway, account, actor, list(scopes))
                trading.backend(gateway)
                policy = trading.rpc.call("get_trading_permissions", gateway, account, retry=True)
                if not policy["ok"]:
                    return error(policy["code"])
                return policy | {"gateway": gateway, "account": account, "explicit_confirmation_required": True,
                                 "actions": {name: enabled and config.transaction_scope(name) in scopes
                                             for name, enabled in policy["actions"].items()}}

            token = get_access_token()
            scopes = token.scopes if token else ()
            if not trading_subject_allowed():
                return error("TRADING_SUBJECT_FORBIDDEN")
            return await dispatch(("order:read",), permissions, subject=True)

        @app.tool(annotations=SUBSCRIBE, structured_output=True, meta=trading_meta(config.transaction_scope("preview")))
        async def preview_order(order: Order) -> dict[str, Any]:
            """Preview exact order parameters without submitting an order."""
            if not trading_subject_allowed():
                return error("TRADING_SUBJECT_FORBIDDEN")
            return await dispatch((config.transaction_scope("preview"),), trading.prepare, "submit", order, subject=True)

        @app.tool(annotations=SUBSCRIBE, structured_output=True, meta=trading_meta(config.transaction_scope("preview")))
        async def preview_cancel(order: Cancel) -> dict[str, Any]:
            """Preview cancellation of a specific order without requesting cancellation."""
            if not trading_subject_allowed():
                return error("TRADING_SUBJECT_FORBIDDEN")
            return await dispatch((config.transaction_scope("preview"),), trading.prepare, "cancel", order, subject=True)

        @app.tool(annotations=TRADE, structured_output=True, meta=trading_meta(config.transaction_scope("submit")))
        async def send_order(request_id: str, digest: str | None = None, confirm: bool = False) -> dict[str, Any]:
            """Execute the previewed action once. With OAuth, supply its digest and set confirm only after the user's explicit confirmation."""
            if not trading_subject_allowed():
                return error("TRADING_SUBJECT_FORBIDDEN")
            return await dispatch((config.transaction_scope("submit"),), trading.execute, request_id, "submit",
                                  digest=digest, confirm=confirm, subject=True)

        @app.tool(annotations=TRADE, structured_output=True, meta=trading_meta(config.transaction_scope("cancel")))
        async def cancel_order(request_id: str, digest: str | None = None, confirm: bool = False) -> dict[str, Any]:
            """Execute the previewed action once. With OAuth, supply its digest and set confirm only after the user's explicit confirmation."""
            if not trading_subject_allowed():
                return error("TRADING_SUBJECT_FORBIDDEN")
            return await dispatch((config.transaction_scope("cancel"),), trading.execute, request_id, "cancel",
                                  digest=digest, confirm=confirm, subject=True)

        @app.tool(annotations=READ, structured_output=True)
        async def get_operation_status(request_id: str) -> dict[str, Any]:
            """Read the durable status. UNKNOWN requires reconciliation and is not authorization to retry."""
            if not trading_subject_allowed():
                return error("TRADING_SUBJECT_FORBIDDEN")
            return await dispatch(("order:read",), trading.status, request_id, subject=True)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    config = load(args.config)
    create_server(config).run(transport=config.server.transport)


if __name__ == "__main__":
    main()
