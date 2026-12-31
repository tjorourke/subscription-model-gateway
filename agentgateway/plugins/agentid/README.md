# agentid: agent identity for actor tokens

A native plugin for Solo Enterprise for agentgateway (standalone). It tells the gateway
which kagent Agent is calling when the caller presents an Agent Substrate actor token, so
that many agents can share one ModelConfig and still be authorised, rate limited,
budgeted and logged one by one.

```
agent -> atenet-egress mints an actor token, aud [agw-llm, kagent-agent-info]
      -> gateway: jwtAuth verifies it (preserveToken: true)
      -> agentid (postAuthentication): POST <lookupUrl>/kagent.api.v1.AgentIdentityService/ResolveAgentIdentity
         (gRPC-Web, the same bearer token, empty request)
      -> metadata agentid.agent = "<namespace>/<name>", agentid.uid, agentid.sessionId
      -> authorisation, localRateLimit keys, budgets (standardAttributes), access log
```

- kagent answers from the session's actor binding. The caller cannot choose the agent.
- Answers are cached by the SHA-256 of the token until the token's `exp` (never longer
  than `cacheMaxSeconds`). Failures are not cached.
- A token from the configured issuer that cannot be resolved gets `403` (fail closed):
  lookup down, time-out, non-zero `grpc-status`, a malformed reply, or a ModelConfig
  without the `kagent-agent-info` audience.
- A request without a verified JWT from that issuer (an API-key caller) is left alone: no
  lookup, no metadata.
- `Authorization` is removed once the agent is known, so the actor token never reaches
  the model provider.
- No JavaScript engine and no quickjs: plain Rust on the plugin SDK.

## Config

```yaml
llm:
  policies:
    jwtAuth:
      mode: permissive
      preserveToken: true          # otherwise the token is gone before the plugin runs
      providers:
        - issuer: https://idp.ate-system.svc
          audiences: [agw-llm]
          jwks: {file: /path/to/jwks.json}
    plugins:
    - name: agentid                # the CEL prefix: agentid.agent, agentid.uid, agentid.sessionId
      plugin: /path/to/plugin.so
      order: postAuthentication
      config:
        lookupUrl: http://kagent-controller:8083   # base URL of the controller's gRPC port
        issuer: https://idp.ate-system.svc         # only tokens from this issuer are resolved
        # timeoutMs: 3000  cacheMaxSeconds: 3600  cacheMaxEntries: 4096
    authorization:
      rules:
        - '!has(jwt.iss) || agentid.agent.startsWith(jwt["actor.ate.dev"].atespace + "/")'
    localRateLimit:
      - {maxTokens: 60, tokensPerFill: 60, fillInterval: 60s, type: requests, key: 'has(jwt.iss) ? agentid.agent : uuid()'}
config:
  standardAttributes:
    agent: 'agentid.agent'         # then llm.budgets[].subject can be {agent: "*"} or one agent
frontendPolicies:
  accessLog:
    add:
      agent: 'has(agentid.agent) ? agentid.agent : ""'
```

The ModelConfig side: `spec.actorJwt.audiences: [agw-llm, kagent-agent-info]`.

## Build

```sh
./build.sh          # tests, then dist/plugin.so for linux/arm64 (./build.sh amd64 for x86)
```

The build runs in `rust:1.100.0-bookworm` (low glibc requirement) against the plugin SDK
of `solo-io/agentgateway-plugins` at the revision pinned in `Cargo.toml`. The plugin ABI
is only guaranteed for the gateway version the SDK was built for: this revision loads in
`agentgateway-enterprise` pr-9787 (`loaded plugin name=agentid abi_version=1`). Rebuild
and try it on a spare port before changing the gateway image.

## Tested

Unit tests (`cargo test`, in `build.sh`): reply decoding, bad replies, cache expiry and
size, API-key callers skipped, cached identity to metadata, failures to 403.
On a rig and on the live gateway: metadata in authorisation, rate-limit keys, budgets and
the access log; two agents on one ModelConfig limited and budgeted separately; lookup
down gives 403 for agents while API keys still work. See `docs/kind-solobot-gateway.md`.
