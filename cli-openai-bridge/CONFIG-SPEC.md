# agentgateway.yaml specification (Stage 1)

Write ~/code/cli-openai-bridge/agentgateway.yaml for standalone agentgateway v1.8.1 (installed on the Mac mini as ~/.local/bin/agentgateway). Use ONLY fields that exist in the v1.8.1 standalone JSON schema https://agentgateway.dev/schema/config (download it and check every field you use against it) and in the official docs https://agentgateway.dev/docs/standalone/latest/ (virtual models: documentation/llm/virtual-models.md; gateways: documentation/configuration/gateways.md; custom provider: integrations/llm/providers/custom.md; OpenRouter: integrations/llm/providers/openrouter.md; retries: documentation/configuration/resiliency/retries.md). Do not invent fields.

Front the local cli-openai-bridge (127.0.0.1:18780), which exposes OpenAI-compatible endpoints:
- POST /gemini/v1/chat/completions (models gemini-carbon, gemini-neon, gemini-hydrogen)
- POST /claude/v1/chat/completions (models claude-opus, claude-sonnet, claude-fable)
- POST /codex/v1/chat/completions (model codex-astra)
- also POST /v1/chat/completions
The bridge returns 429 on rate/usage limits and 503 on auth, timeout or other failures.

Requirements:
1. One gateway named "cli", bindAddress 127.0.0.1, port 18790. Attach llm to it with llm.gateways.
2. Internal llm.models (visibility: internal) for each bridge model, using provider custom with formats [{type: completions}] and params.baseUrl pointing at the matching provider path, e.g. http://127.0.0.1:18780/gemini/v1 (the custom provider appends /chat/completions to baseUrl). Set params.model to the bridge model name so the bridge receives the right model. The bridge needs no API key; if the custom provider insists on a key, check the docs/schema for how to handle that and do not invent one.
3. Internal llm.models for OpenRouter overflow using provider: openrouter and params.apiKey: "$OPENROUTER_API_KEY":
   - or-high -> anthropic/claude-opus-5.5
   - or-medium -> anthropic/claude-sonnet-5.5
   - or-low -> anthropic/claude-sonnet-5.5
   - image -> google/gemini-nano-banana-3 (public)
   - grok -> x-ai/grok-4.7 (public)
4. Health on each internal model so 429 also counts as unhealthy: health.unhealthyExpression using CEL "response.code == 429 || response.code >= 500", plus health.eviction with duration 30s (keep eviction present so default eviction behaviour is kept).
5. Virtual models with routing.failover.targets and priority:
   - high: gemini-carbon (0) -> claude-opus (1) -> codex-astra (2) -> or-high (3)
   - medium: gemini-neon (0) -> claude-sonnet (1) -> codex-astra (2) -> or-medium (3)
   - low: gemini-hydrogen (0) -> claude-sonnet (1) -> codex-astra (2) -> or-low (3)
   Failover targets must be concrete llm.models entries.
6. Also expose the concrete bridge models publicly? No: keep bridge models internal, but DO make the virtual models high, medium, low and the image and grok models directly requestable.
7. llm.policies.retry so the request that triggers failover is retried on the next target: attempts: 3, codes [429, 500, 502, 503, 504]. Check the retry field names in the schema.
8. Do NOT add rate limits in this file (handled separately). Do not add a config.database.
9. Put a comment at the top listing the docs pages used.
10. Validate the YAML parses (python yaml or node) and commit it locally in the git repo. Do not push. Do not start agentgateway.

Also add a short section to README.md describing the tier aliases and the config file.

