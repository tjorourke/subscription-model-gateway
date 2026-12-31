# One gateway for the kind-solobot cluster

The standalone agentgateway container is the only gateway of the `kind-solobot` kagent
cluster. The in-cluster gateway (namespace `agentgateway-system`) was removed on
30 Dec 2026. Files: `agentgateway/kind-solobot/`.

| Traffic | Pods call | Auth at the gateway |
|---|---|---|
| Models | `https://host.orb.internal:18790/v1` (TLS, local CA) | Agent Substrate actor token, audiences `agw-llm` and `kagent-agent-info`; the `agentid` plugin resolves the agent |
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
| `llm-v1-limits` 120 requests/min, 4M tokens/min | `llm.policies.localRateLimit`: all actor tokens together, plus 60 requests/min and 2M tokens/min per agent |
| `llm-v1-budget` / `llm-v1-day` 500M tokens/day, Block | `llm.budgets[]` `per-atespace-daily` (500M) and `per-agent-daily` (100M) |
| `kagent-a2a-jwt` | route `kagent-a2a`: `a2a`, `jwtAuth`, `authorization` |
| `mcp-listener-jwt`, `mcp-actor-listener-jwt` | `jwtAuth` on every `mcp-*` route |
| `mcp-tools-*` (17) | `mcpAuthorization.rules` per route, expressions copied verbatim |
| `mcp-builder-tools`, `kagent-mcp-tool-authz-canary` | `authorization.rules` on `mcp-builder`, `mcp-github-live` |
| `gateway-observability` access log | `frontendPolicies.accessLog.otlp`, kagent traffic only |
| `llm-mac-upstream-auth`, `llm-v1-apikey` | not needed: agents present their actor token; no shared key exists |

A local rate limit list applies every rule to every request, and `conditional` runs only
the first match, so a rule is scoped by its bucket key: requests it does not mean get `uuid()`, a bucket
of their own each time. API keys keep 60 requests/min and 20M tokens/min per key.

## Agent identity on the model listener

Agents share ModelConfigs. A ModelConfig holds no key; it asks Agent Substrate for an actor
token with the audiences `agw-llm` (this listener) and `kagent-agent-info` (kagent's lookup):

```yaml
spec:
  actorJwt:
    audiences: [agw-llm, kagent-agent-info]
    expirationSeconds: 900
  openAI:
    baseUrl: https://host.orb.internal:18790/v1
```

The gateway verifies the token (`jwtAuth`, `preserveToken: true`), then the native plugin
`agentid` (`agentgateway/plugins/agentid`, Rust, built for the running image's plugin ABI)
sends the token to kagent's `kagent.api.v1.AgentIdentityService/ResolveAgentIdentity`
(gRPC-Web on the controller's NodePort). kagent answers from the session's actor binding,
so the caller cannot choose the agent and the ModelConfig an author picked does not matter.
The plugin caches the answer by the SHA-256 of the token until the token expires, sets the
metadata `agentid.agent` (`<namespace>/<name>`), `agentid.uid` and `agentid.sessionId`, and
removes `Authorization`. A Substrate token it cannot resolve gets 403. A caller with an API
key is not looked up.

Authorisation, the per-agent rate limits, the budgets (`config.standardAttributes.agent`)
and the access log all read `agentid.agent`. Two agents on one ModelConfig are logged,
limited and budgeted separately; an agent pointed at another agent's ModelConfig is still
itself. A ModelConfig without `kagent-agent-info` gets 403.

Known limits: an answer stays cached for `cacheMaxSeconds` (60 here; without it, until the
token expires, 15 minutes at most), so a deleted agent is refused only after that; the plugin ABI is tied to the gateway build, so
rebuild `plugin.so` (`agentgateway/plugins/agentid/build.sh`) when the image changes.

## TLS on the model port

`:18790` serves TLS itself with a certificate from a local CA (`~/.config/agentgateway/tls`,
SANs `host.orb.internal`, `localhost`, `127.0.0.1`). Who trusts it and how:

| Client | Trust |
|---|---|
| Agents in the cluster | the CA in Agent Substrate's egress gateway config (`atenet-egress`) |
| `solobot-backend` | `SSL_CERT_DIR` with ConfigMap `model-gateway-ca` |
| `agent-launcher` and the Claude Code it starts | `GATEWAY_CA` added to Python's roots; `NODE_EXTRA_CA_CERTS` for the child |
| curl in scripts | `--cacert ~/.config/agentgateway/tls/ca.crt` |
| Tailscale Serve `:8448` (model-router, other machines) | `tailscale serve --bg --https=8448 https+insecure://127.0.0.1:18790`; clients see the Let's Encrypt certificate as before |

The leaf must carry Subject and Authority Key Identifiers. Python 3.13 and later verify
strictly and refuse a leaf without them (`Missing Authority Key Identifier`), which made
agent-launcher report the gateway as down and skip its opencode step. Issue it with an
extension file and write it over `gateway.crt` in place; the gateway reloads the file itself:

```bash
cd ~/.config/agentgateway/tls
printf '%s\n' 'subjectAltName = DNS:host.orb.internal, DNS:localhost, IP:127.0.0.1' \
  'basicConstraints = CA:FALSE' 'keyUsage = critical, digitalSignature' \
  'extendedKeyUsage = serverAuth' 'subjectKeyIdentifier = hash' \
  'authorityKeyIdentifier = keyid:always' > /tmp/leaf.cnf
openssl req -new -key gateway.key -subj "/CN=host.orb.internal" -out /tmp/leaf.csr
openssl x509 -req -in /tmp/leaf.csr -CA ca.crt -CAkey ca.key -CAserial ca.srl -days 825 \
  -sha256 -extfile /tmp/leaf.cnf -out /tmp/leaf.crt
openssl verify -x509_strict -CAfile ca.crt /tmp/leaf.crt && cat /tmp/leaf.crt > gateway.crt
```

opencode reaches the gateway through `:8448` and needs the gateway key itself when it is run
without agent-launcher: `"apiKey": "{file:~/.config/agentgateway/api-key}"` in the provider
options of `~/.config/opencode/opencode.json`.

JWKS are files, not URLs. The gateway fetches a JWKS URL while it loads its config, so a
URL would stop the gateway from starting whenever the cluster is down. `refresh-jwks.sh`
fetches both documents again and touches the live config only when one changed. The
LaunchAgent `local.subscription-model-gateway.kagent-jwks` runs it daily at 04:05 and logs
to `~/Library/Logs/agentgateway-kagent-jwks.log`; run it by hand straight after a Keycloak
realm key or Agent Substrate key rotation. `scripts/install-macos.sh` does not install this
agent:

```bash
label=local.subscription-model-gateway.kagent-jwks
sed "s|__HOME__|$HOME|g" launchd/$label.plist.template > ~/Library/LaunchAgents/$label.plist
plutil -lint ~/Library/LaunchAgents/$label.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/$label.plist
launchctl kickstart "gui/$(id -u)/$label"   # one run now
```

### Request guard and tool results

A request guard reads tool call results as well as the system prompt and the messages, so
whatever a search tool returns is checked too. The `ssn` builtin matches any bare 9-digit
number, with or without separators. A `web_search` result that linked a news article with
a 9-digit id (`.../articleshow/137128102.cms`) was therefore rejected with HTTP 400, and
the agent's task failed. The guard in `kagent.example.yaml` keeps `creditCard` (Luhn
checked, so a random 16-digit id does not match) and the credential patterns, and replaces
`ssn` with a pattern that needs the separators:

```yaml
- pattern: '\b\d{3}-\d{2}-\d{4}\b|\b\d{3} \d{2} \d{4}\b'
```

Checked on the live gateway after the change, as a user message and as a tool result:

| Text | Before | After |
|---|---|---|
| `137128102` (article id) | 400 | 200 |
| `137-12-8102`, `137 12 8102` | 400 | 400 |
| `4111 1111 1111 1111`, `4111111111111111` (test card) | 400 | 400 |
| `AKIAIOSFODNN7EXAMPLE`, `ghp_` + 36 characters, `sk-` + 24 characters | 400 | 400 |

What is given up: a US Social Security number typed as nine digits in a row is no longer
rejected. Narrowing `scope` to leave out `toolOutput` was the other option and was not
taken, because it would also let card numbers and keys in tool results through.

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
