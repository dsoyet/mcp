# MCP servers

[Trading MCP](servers/trading/README.md) connects an MCP client to an existing [Phase 1 Trading Server](https://github.com/dsoyet/trade/tree/e2c0249444dfc2a72c8014ab1376efde8a5fd37e).

```sh
uv sync --locked
uv run pytest
uv run ruff check .
uv run trading-mcp --config servers/trading/config.local.example.toml
```

The default stdio server is read-only. The HTTP service requires an OAuth issuer, audience, public resource URL and JWKS endpoint. [Phase 1 RPC mapping](docs/phase1-rpc.md) · [NixOS and proxy deployment](docs/deployment.md)
