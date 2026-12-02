"""LLM helper trimmed to embedding-only operations for ``doc-ingest-pipeline``.

Ported and modified from
``code/backend/batch/utilities/helpers/llm_helper.py`` of
``Azure-Samples/chat-with-your-data-solution-accelerator`` at commit
``5c99c241b3ef4f4bbbcfdcca0d4b4b3a405424c3``.

Modifications per spec-0002 (MODIFY entry in component-reuse-map):

* **Drops** all chat-completion paths (``get_llm``, ``get_streaming_llm``,
  ``get_chat_completion``, ``get_chat_completion_with_functions``,
  ``get_sk_chat_completion_service``, ``get_sk_service_settings``,
  ``get_ml_client``) -- they belong to the parent's chat/orchestration
  surface, excluded by DEC-001.
* **Drops** the ``langchain_openai`` / ``langchain.callbacks`` /
  ``semantic_kernel`` / ``azure.ai.ml`` imports that those chat paths
  required. This removes heavy ML dependencies from the deployable.
* ``get_embedding_model`` is kept but reimplemented as a lightweight
  proxy over the OpenAI SDK (no LangChain). It exposes the single method
  callers actually use: ``embed_query(text) -> List[float]``.
* ``generate_embeddings`` is kept verbatim (the ingestion hot path).
* ``get_chat_completion`` raises ``NotImplementedError`` so the
  image-captioning path in ``push_embedder`` produces a clear error if it
  is ever invoked despite ``USE_ADVANCED_IMAGE_PROCESSING=False``
  (see spec-0002 Out of Scope / Phase 4).
"""

from __future__ import annotations

import logging
import math
import random
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import List, Union

import openai
from openai import AzureOpenAI

from .env_helper import EnvHelper

logger = logging.getLogger(__name__)


def _retry_after_seconds(headers) -> float | None:
    value = headers.get("retry-after-ms")
    try:
        delay = float(value) / 1000
        if math.isfinite(delay) and delay >= 0:
            return delay
    except (TypeError, ValueError):
        pass

    value = headers.get("retry-after")
    try:
        delay = float(value)
        if math.isfinite(delay) and delay >= 0:
            return delay
    except (TypeError, ValueError):
        pass
    if not value:
        return None
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _rate_limit_metadata(headers) -> dict:
    metadata = {}
    request_id = headers.get("x-request-id") or headers.get("apim-request-id")
    if request_id and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_id):
        metadata["embedding_request_id"] = request_id
    for header in (
        "x-ratelimit-limit-requests",
        "x-ratelimit-limit-tokens",
        "x-ratelimit-remaining-requests",
        "x-ratelimit-remaining-tokens",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
    ):
        try:
            value = float(headers.get(header))
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value >= 0:
            metadata[header.replace("-", "_")] = value
    return metadata


class _EmbeddingModelProxy:
    """Minimal stand-in for ``langchain_openai.AzureOpenAIEmbeddings``.

    Only ``embed_query`` is consumed downstream (``AzureSearchHelper`` uses
    it to detect the embedding dimension once on cold start).
    """

    def __init__(self, llm_helper: "LLMHelper") -> None:
        self._llm_helper = llm_helper

    def embed_query(self, text: str) -> List[float]:
        return self._llm_helper.generate_embeddings(text)


class LLMHelper:
    def __init__(self):
        logger.info("Initializing LLMHelper (embedding-only)")
        self.env_helper: EnvHelper = EnvHelper()
        self.auth_type_keys = self.env_helper.is_auth_type_keys()
        self.token_provider = self.env_helper.AZURE_TOKEN_PROVIDER

        if self.auth_type_keys:
            self.openai_client = AzureOpenAI(
                azure_endpoint=self.env_helper.AZURE_OPENAI_ENDPOINT,
                api_version=self.env_helper.AZURE_OPENAI_API_VERSION,
                api_key=self.env_helper.OPENAI_API_KEY,
            )
        else:
            self.openai_client = AzureOpenAI(
                azure_endpoint=self.env_helper.AZURE_OPENAI_ENDPOINT,
                api_version=self.env_helper.AZURE_OPENAI_API_VERSION,
                azure_ad_token_provider=self.token_provider,
            )

        self.llm_model = self.env_helper.AZURE_OPENAI_MODEL
        self.llm_max_tokens = (
            int(self.env_helper.AZURE_OPENAI_MAX_TOKENS)
            if self.env_helper.AZURE_OPENAI_MAX_TOKENS != ""
            else None
        )
        self.embedding_model = self.env_helper.AZURE_OPENAI_EMBEDDING_MODEL
        self._last_embedding_request_started: float | None = None

        logger.info("Initializing LLMHelper completed")

    def get_embedding_model(self) -> _EmbeddingModelProxy:
        return _EmbeddingModelProxy(self)

    def generate_embeddings(self, input: Union[str, list[int]]) -> List[float]:
        # Only pass dimensions for models that support it (text-embedding-3-*)
        # text-embedding-ada-002 does NOT support the dimensions parameter
        supports_dimensions = "text-embedding-3" in self.embedding_model.lower()
        dimensions = None
        if supports_dimensions and self.env_helper.AZURE_SEARCH_DIMENSIONS:
            dimensions = int(self.env_helper.AZURE_SEARCH_DIMENSIONS)

        kwargs = {"input": [input], "model": self.embedding_model}
        if dimensions is not None:
            kwargs["dimensions"] = dimensions

        interval = getattr(
            self.env_helper, "AZURE_OPENAI_EMBEDDING_MIN_INTERVAL_SECONDS", 1.0
        )
        max_attempts = getattr(
            self.env_helper, "AZURE_OPENAI_EMBEDDING_RETRY_MAX_ATTEMPTS", 6
        )
        budget = getattr(
            self.env_helper, "AZURE_OPENAI_EMBEDDING_RETRY_BUDGET_SECONDS", 180.0
        )
        request_timeout = getattr(
            self.env_helper, "AZURE_OPENAI_EMBEDDING_REQUEST_TIMEOUT_SECONDS", 30.0
        )
        started = time.monotonic()
        deadline = started + budget
        for attempt in range(1, max_attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Embedding retry budget exhausted")
            previous = getattr(self, "_last_embedding_request_started", None)
            if previous is not None:
                pacing_delay = max(0.0, interval - (time.monotonic() - previous))
                if pacing_delay >= remaining:
                    raise TimeoutError("Embedding retry budget exhausted while pacing")
                if pacing_delay:
                    time.sleep(pacing_delay)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Embedding retry budget exhausted")
            client = self.openai_client.with_options(
                max_retries=0, timeout=min(request_timeout, remaining)
            )
            self._last_embedding_request_started = time.monotonic()
            try:
                response = client.embeddings.with_raw_response.create(**kwargs)
                logger.debug(
                    "Embedding request completed: deployment=%s attempt=%s",
                    self.embedding_model,
                    attempt,
                    extra=_rate_limit_metadata(response.headers),
                )
                return response.parse().data[0].embedding
            except (openai.APIStatusError, openai.APIConnectionError) as error:
                response = getattr(error, "response", None)
                headers = response.headers if response is not None else {}
                status = getattr(error, "status_code", None)
                retryable = isinstance(error, openai.APIConnectionError) or (
                    status in (408, 409, 429) or (status is not None and status >= 500)
                )
                if headers.get("x-should-retry", "").lower() == "false":
                    retryable = False
                if not retryable or attempt == max_attempts:
                    logger.warning(
                        "Embedding request failed: deployment=%s attempt=%s status=%s",
                        self.embedding_model,
                        attempt,
                        status,
                        extra=_rate_limit_metadata(headers),
                    )
                    raise
                delay = _retry_after_seconds(headers)
                if delay is None:
                    delay = random.uniform(0.0, min(60.0, 2 ** (attempt - 1)))
                if delay >= deadline - time.monotonic():
                    logger.warning(
                        "Embedding retry exceeds budget: deployment=%s attempt=%s status=%s delay=%.2f",
                        self.embedding_model,
                        attempt,
                        status,
                        delay,
                        extra=_rate_limit_metadata(headers),
                    )
                    raise
                logger.warning(
                    "Embedding request retry: deployment=%s attempt=%s status=%s delay=%.2f elapsed=%.2f",
                    self.embedding_model,
                    attempt,
                    status,
                    delay,
                    time.monotonic() - started,
                    extra=_rate_limit_metadata(headers),
                )
                time.sleep(delay)

    def get_chat_completion(
        self, messages: list[dict], model: str | None = None, **kwargs
    ):  # pragma: no cover - unreachable while image processing is gated off
        """Chat completion is excluded (DEC-001).

        Retained as an explicit ``NotImplementedError`` so that the image
        captioning path in ``PushEmbedder.__generate_image_caption`` -- which
        is itself unreachable while ``USE_ADVANCED_IMAGE_PROCESSING=False`` --
        fails loudly if someone enables the flag prematurely.
        """
        raise NotImplementedError(
            "Chat completion is out of scope for doc-ingest-pipeline "
            "(DEC-001). Image captioning / chat paths are deferred to "
            "Phase 4 -- see spec-0002 Out of Scope."
        )
