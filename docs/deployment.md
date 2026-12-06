# Deployment

Use the same package on both nodes. Import [the module](../deploy/nixos/trading-mcp.nix), set `services.trading-mcp.enable = true` and point `configFile` to a root-readable TOML source, such as a sops-nix secret. Set the module's `port` to match TOML. By default the first service start creates a virtual environment from uv.lock and the configured package index. An independently built package can replace the default through `services.trading-mcp.package`. The public Caddy endpoint must preserve HTTP methods, responses and bearer headers.

```caddyfile
trading.example.org {
    reverse_proxy 127.0.0.1:8080
}
```

Use separate OAuth client IDs and resource audiences per node. Configure an issuer that publishes discovery metadata and issues RS256 JWT access tokens with sub, iat, exp, aud, scope, and client_id or azp claims. Application URLs and the registered resource determine the audience. The SDK publishes OAuth protected-resource metadata and verifies authentication before serving requests. The service verifies token audience, issuer, client and scopes. Validate client compatibility, public discovery and Authelia token claims before enabling a production proxy. Do not put trading scopes on a read-only client.

| Permission | Tool access |
| --- | --- |
| mcp:read | Base HTTP authentication gate, configurable as oauth.access_scope |
| status:read | Server, gateway and synchronization state |
| market:read / market:subscribe | Contract, tick and history queries / explicit subscription |
| account:read / position:read / order:read | Cached account / position / order and fill data |
| order:preview / order:submit / order:cancel | Authenticated transaction mode only, with independent approval |

The domestic MCP process can use an SSH tunnel to a trusted Trading Server reached over the VPC. Forward its REQ port to the loopback address in the domestic config. The overseas node uses the local loopback. No node-to-node links are required. Keep the RPC private because it uses pickle. Process health is available at /healthz; 503 means the Trading Server is unavailable. Prefer direct probes of the local MCP HTTP listener; exposing this route via Caddy is optional.

Actual Authelia/Caddy production integration and ChatGPT/Codex connection require host-specific validation. No real order is part of automated verification.
