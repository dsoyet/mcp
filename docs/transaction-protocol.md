# Trading MCP confirmed-intent protocol

Trading MCP validates the configured OAuth issuer, audience, client, subject and operation scope. Its trusted ChatGPT client must ask the user to confirm a write. The MCP tool then requires the stored preview ID and exact digest under the same subject before sending an execution request. A raw confirm flag is insufficient. The service authenticates the OAuth client and trusts the client to obtain the human click. It does not receive independent cryptographic evidence of the click.

Preview stores the immutable payload and a five-minute expiry. The digest covers compact, key-sorted JSON of ["trading-mcp-approval-v1", request_id, actor, action, payload, expires]. Changing any parameter requires a new preview. The backend verifies the authorization envelope, account, operation and live Gateway state before recording an intent and attempting execution once. UNKNOWN requires read-only reconciliation.

OVH sends the same preview/execute/status workflow through the local Unix Socket. The backend checks SO_PEERCRED against the dedicated MCP user. Shanghai uses the existing service HMAC over the same message on the private CS89 link. The HMAC authenticates the service and payload, not the user.

Legacy mutation RPC calls are rejected on confirmed-trading deployments. Each regional OAuth client grants preview, submit and cancel scopes for the single owner across the accounts reached by that connector. Trading Server discovers and verifies native account bindings. Connected accounts inherit the instance-wide live policy and stop switch. Gateway and account are part of the confirmed payload. Native broker rules determine the available order types and cancellation rights.
