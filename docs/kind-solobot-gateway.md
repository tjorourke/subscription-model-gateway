# One gateway for the kind-solobot cluster

The standalone agentgateway container is the only gateway of the `kind-solobot` kagent
cluster. The in-cluster gateway (namespace `agentgateway-system`) was removed on
30 Dec 2026. Files: `agentgateway/kind-solobot/`.

| Traffic | Pods call | Auth at the gateway |
|---|---|---|
| Models | `http://host.orb.internal:18790/v1` | API key `kagent-cluster` (Bearer or `x-agw-api-key`) |
| A2A `/agents/<ns>/<agent>/` and user-token MCP `/mcp/<server>/` | `http://host.orb.internal:18800` | Keycloak JWT, audience `kagent-enterprise-api` |
| Actor-token MCP `/mcp/relay/`, `/mcp/web/` | `http://host.orb.internal:18801` | Agent Substrate IdP JWT, audience `solobot-mcp` |

kagent refuses one destination that serves both user-token and actor-token MCP servers,
which is why there are two MCP listeners (they were 8081 and 8082 in the cluster).

## Gateway to cluster

`docker-compose.kagent.example.yml` attaches the container to the `kind` Docker network
with the fixed address 192.168.97.250 and publishes 18800 and 18801 on loopback.
`standalone-access.yaml` adds one NodePort Service per MCP server, for the kagent
controller and for the IdP (node port = 23000 + service port), with
`externalTrafficPolicy: Local`, and NetworkPolicies that admit 192.168.97.250 only.
The gateway calls `http://solobot-worker:<nodePort>`; Docker DNS resolves the node name,
so a changed node address does not matter. Another container on the `kind` network, or
the Mac itself, gets no answer from those node ports.

## Policies

`kagent.example.yaml` holds the config fragments. They mirror the removed objects:

| Was (cluster) | Is (standalone) |
|---|---|
| `llm-v1-limits` 120 requests/min, 4M tokens/min | `llm.policies.localRateLimit`, two rules for key `kagent-cluster` |
| `llm-v1-budget` / `llm-v1-day` 500M tokens/day, Block | `llm.budgets[]` `kagent-cluster-daily` |
| `kagent-a2a-jwt` | route `kagent-a2a`: `a2a`, `jwtAuth`, `authorization` |
| `mcp-listener-jwt`, `mcp-actor-listener-jwt` | `jwtAuth` on every `mcp-*` route |
| `mcp-tools-*` (17) | `mcpAuthorization.rules` per route, expressions copied verbatim |
| `mcp-builder-tools`, `kagent-mcp-tool-authz-canary` | `authorization.rules` on `mcp-builder`, `mcp-github-live` |
| `gateway-observability` access log | `frontendPolicies.accessLog.otlp`, kagent traffic only |
| `llm-mac-upstream-auth`, `llm-v1-apikey` | not needed: pods present the `kagent-cluster` key themselves |

A local rate limit list applies every rule to every request, and `conditional` runs only
the first match, so a rule is scoped to one key by its bucket key: requests of other keys
get `uuid()`, a bucket of their own each time. Other keys keep 60 requests/min and
20M tokens/min.

JWKS are files, not URLs. The gateway fetches a JWKS URL while it loads its config, so a
URL would stop the gateway from starting whenever the cluster is down. Run
`refresh-jwks.sh` after a Keycloak realm key or Agent Substrate key rotation.

## Deploy

1. `kubectl --context kind-solobot apply -f agentgateway/kind-solobot/standalone-access.yaml`
2. Copy `docker-compose.kagent.example.yml` to `~/.config/agentgateway/docker-compose.kagent.yml`.
   `scripts/deploy-orbstack.sh` picks it up as an overlay.
3. Put the upstream credentials and the IdP CA under `~/.config/agentgateway/kagent/`
   (mode 600) and run `refresh-jwks.sh` there.
4. Add the fragments to the live config, validate with `--validate-only`, deploy.

## Sources

- Config schema: https://docs.solo.io/agentgateway/standalone/latest/reference/configuration/config.json
- JWT: https://agentgateway.dev/docs/standalone/latest/documentation/configuration/security/authentication/jwt-authn.md
- A2A: https://agentgateway.dev/docs/standalone/latest/documentation/agent/a2a.md
- Rate limits and bucket keys: https://docs.solo.io/agentgateway/standalone/latest/documentation/configuration/resiliency/rate-limits.md
- Conditional policies: https://docs.solo.io/agentgateway/standalone/latest/documentation/configuration/policies/conditional-policies.md
- Budgets: https://docs.solo.io/agentgateway/standalone/latest/documentation/llm/cost-controls/budget-limits/attribute-budgets.md
- CEL variables (`uuid`, `destination.port`, `mcp.tool`): https://docs.solo.io/agentgateway/standalone/latest/reference/cel/variables.md

The running image is a PR build (`2026.12.2-pr9787`) and is older than the published
schema: `gateways.<name>.frontendPolicies` is in the schema but this build rejects it,
so the access log sits at the top level with a filter.
