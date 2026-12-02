# Spec Requirements Document

> Spec: Embedding Rate Limit Resilience
> Created: 2026-12-01
> Status: In Progress

## Overview

Make sequential Push-mode document ingestion more resilient to Azure OpenAI
embedding throttling without changing index schemas or deployment topology.

## User Stories

### Large Document Ingestion

As a pipeline operator, I want embedding requests to honor service retry
guidance and avoid bursts, so large documents can complete when throttling is
transient and failures remain actionable when it is sustained.

## Spec Scope

1. **Retry** - Bound embedding request retries and respect service delays.
2. **Pacing** - Smooth sequential embedding requests per invocation.
3. **Observability** - Record safe rate-limit diagnostics and failure outcomes.
4. **Verification** - Test retry, pacing, and failure propagation locally.

## Out of Scope

- Distributed rate limiting, concurrent-writer guarantees, and generation fencing.
- Integrated Vectorization, Search schema changes, and quota modifications.
- Automatic deployment, queue purges, and live test documents without approval.

## Expected Deliverable

1. Transient embedding errors receive bounded, header-aware retries without
   nested SDK retries; permanent errors remain visible to the queue host.
2. Pacing and retry budgets are configurable and documented, with limits on
   the guarantee for large documents and shared deployments.
