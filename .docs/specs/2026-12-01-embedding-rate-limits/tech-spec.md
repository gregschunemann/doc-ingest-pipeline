# Technical Specification

> Spec: Embedding Rate Limit Resilience
> Created: 2026-12-01
> Status: In Progress

## Design

Use a single embedding-specific retry policy with SDK retries disabled for the
request. Prefer valid `retry-after-ms` and `retry-after` values; otherwise use
bounded exponential backoff with jitter. Do not retry sooner than a valid server
delay, including when it exceeds the remaining retry budget. Preserve transient
error handling, explicitly declined retries, vector shapes, dimensions, and
managed identity. Propagate exhausted errors to the queue host.

Pace sequential calls using monotonic time and an operator-configurable interval.
The interval is local to the caller, not a deployment-wide rate limit. Keep the
existing all-embeddings-before-upload behavior and do not claim atomic Search
uploads or checkpointed document progress.

Log bounded, non-sensitive request diagnostics without document text, URLs,
credentials, or SAS values. Document queue replay, poison recovery, and timeout
constraints. Deployable utilities under `src/functions` are a manual mirror.

## Verification

Use mocked requests, time, and jitter to test 429 recovery, retry headers,
retry and timeout budgets, permanent failures, pacing, diagnostics, and Push
failure propagation. Run focused and full pytest plus applicable style checks;
verify the deployable mirror. Live testing requires separate approval.

## References

- [Azure OpenAI rate-limit best practices](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota?tabs=python#rate-limit-best-practices)
- [OpenAI Python 1.109.1 retry implementation](https://github.com/openai/openai-python/blob/v1.109.1/src/openai/_base_client.py)
