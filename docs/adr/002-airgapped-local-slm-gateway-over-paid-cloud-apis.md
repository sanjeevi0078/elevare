# ADR 002: Air-gapped local SLM gateway over paid cloud APIs

- **Status:** Accepted (Sprint 2, extended in Sprints 5 and 7)
- **Code:** `services/model_gateway.py`, `config.py` (MODEL GATEWAY block), `scripts/generate_slm_dataset.py`, `evals/slm_benchmark.py`

## Context

v1 called Llama 3.3 70B on Groq with an API key. Idea text, founder profiles and workspace documents left the machine on every call. Cost and latency were outside our control, and outages were invisible until users hit them. The tasks themselves are narrow: structured JSON extraction, tool routing, short grounded answers. A small model fine-tuned on our own contracts can do them.

## Decision

All model traffic goes through one `ModelGateway` that speaks the OpenAI-compatible `/v1/chat/completions` protocol to a **local** backend (mlx_lm.server, vLLM, llama.cpp, Ollama):

- **Air-gap by default:** `validate_llm_base_url` rejects public hosts unless `ALLOW_REMOTE_PUBLIC_LLM=true`. Loopback, RFC 1918 and Tailscale CGNAT ranges are allowed, so a Mac running MLX on the tailnet works with zero keys.
- **Constrained JSON:** a strict output contract plus the Pydantic JSON Schema in the system prompt (`mlx_lm.server` ignores `response_format`). `<think>` blocks and fences are stripped, and validation errors are fed back in the exact layout the fine-tuning data uses.
- **Tiering:** Tier-1 (Qwen3-4B, target `elevare-slm-4b`) falls back to Tier-2 (Qwen3-8B) after repeated failures.
- **Budgets and breakers:** `RunBudget` caps steps, tokens and wall time per run, and a circuit breaker opens per endpoint.
- **Mock provider:** `LLM_PROVIDER=mock` is the default for development and CI. It is deterministic and needs no model at all.

## Rejected alternatives

- **Stay on a hosted API (Groq, OpenAI, Anthropic).** It gives the best raw quality, but it sends tenant data off-box and costs money per call. CI would also depend on a third-party key and quota.
- **Provider SDK per backend.** Every serious local server speaks the OpenAI protocol, so one HTTP client with a URL guard is a smaller attack surface than several SDKs.
- **Rely on `response_format` / grammar decoding alone.** Not every local server supports it. Schema-in-prompt plus validation feedback works on all of them, and a constrained-decoding flag (`SEND_RESPONSE_FORMAT`) remains available.

## Trade-offs and operational consequences

- **Quality is unproven until measured.** A 4B model is weaker than a 70B one at open-ended reasoning. That is why Suite B exists: stock Qwen3-4B versus fine-tuned `elevare-slm-4b` on 60 held-out cases, raw single-shot path as the headline number, gateway path reported separately with its Tier-2 fallback rate. No live numbers are published yet.
- **Someone must run the model.** Production needs a GPU or Apple-silicon host. `TIER2_BASE_URL` can point at a bigger box.
- **The fine-tuning data is tied to the gateway's prompt layout.** Changing the strict output contract or the repair layout requires regenerating the dataset. The generator imports the same production builders to keep them in lock-step.
