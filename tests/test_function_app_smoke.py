"""Smoke tests for the ingestion function-app surface.

These tests prove that:

* ``src.functions.function_app`` imports without side effects (no env vars
  required, no Application Insights connection attempted).
* The four blueprints the spin-off cares about are registered with the
  expected triggers and routes.
* The ported ``EnvHelper`` exposes the fields the function handlers need
  and defaults the document-processing queue name to ``doc-processing``.

These assertions cover the public ingestion contract (queue names, routes,
config field surface) rather than internal implementation details, so they
remain stable across future spec iterations.
"""

import importlib
import hashlib
import logging
from types import SimpleNamespace

import pytest  # noqa: F401 - kept for future raises-style assertions


def test_embedding_retry_honors_long_server_delay(mocker):
    import httpx
    import openai
    from src.utilities.helpers.llm_helper import LLMHelper

    helper = LLMHelper.__new__(LLMHelper)
    helper.env_helper = SimpleNamespace(
        AZURE_SEARCH_DIMENSIONS="1536", AZURE_OPENAI_EMBEDDING_MIN_INTERVAL_SECONDS=0
    )
    helper.embedding_model = "text-embedding-3-small"
    helper.openai_client = mocker.Mock()
    helper.openai_client.with_options.return_value = helper.openai_client
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://example.test/embeddings"),
        headers={"retry-after-ms": "61000"},
    )
    helper.openai_client.embeddings.with_raw_response.create.side_effect = [
        openai.RateLimitError("rate limited", response=response, body=None),
        SimpleNamespace(
            headers={},
            parse=lambda: SimpleNamespace(data=[SimpleNamespace(embedding=[0.1, 0.2])]),
        ),
    ]
    sleep = mocker.patch("time.sleep")
    mocker.patch("time.monotonic", return_value=0)

    assert helper.generate_embeddings("text") == [0.1, 0.2]
    sleep.assert_called_once_with(61.0)
    assert helper.openai_client.embeddings.with_raw_response.create.call_count == 2
    helper.openai_client.with_options.assert_called_with(max_retries=0, timeout=30.0)


def test_embedding_paces_successive_requests(mocker):
    from src.utilities.helpers import llm_helper

    clock = SimpleNamespace(now=0.0, delays=[])

    def sleep(delay):
        clock.delays.append(delay)
        clock.now += delay

    mocker.patch.object(
        llm_helper,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep),
    )
    helper = llm_helper.LLMHelper.__new__(llm_helper.LLMHelper)
    helper.env_helper = SimpleNamespace(
        AZURE_SEARCH_DIMENSIONS="1536", AZURE_OPENAI_EMBEDDING_MIN_INTERVAL_SECONDS=1
    )
    helper.embedding_model = "text-embedding-3-small"
    helper.openai_client = mocker.Mock()
    helper.openai_client.with_options.return_value = helper.openai_client
    helper.openai_client.embeddings.with_raw_response.create.return_value = (
        SimpleNamespace(
            headers={},
            parse=lambda: SimpleNamespace(data=[SimpleNamespace(embedding=[0.1])]),
        )
    )

    assert helper.generate_embeddings("first") == [0.1]
    assert helper.generate_embeddings("second") == [0.1]
    assert clock.delays == [1.0]


@pytest.mark.parametrize(
    "status,header,expected_attempts",
    [
        (400, None, 1),
        (404, None, 1),
        (408, None, 3),
        (409, None, 3),
        (429, "false", 1),
        (429, None, 3),
        (500, None, 3),
    ],
)
def test_embedding_retry_is_bounded_and_respects_failures(
    status, header, expected_attempts, mocker
):
    import httpx
    import openai
    from src.utilities.helpers.llm_helper import LLMHelper

    helper = LLMHelper.__new__(LLMHelper)
    helper.env_helper = SimpleNamespace(
        AZURE_SEARCH_DIMENSIONS="1536",
        AZURE_OPENAI_EMBEDDING_MIN_INTERVAL_SECONDS=0,
        AZURE_OPENAI_EMBEDDING_RETRY_MAX_ATTEMPTS=3,
    )
    helper.embedding_model = "text-embedding-3-small"
    helper.openai_client = mocker.Mock()
    helper.openai_client.with_options.return_value = helper.openai_client
    headers = {"x-should-retry": header} if header else {}
    response = httpx.Response(
        status,
        request=httpx.Request("POST", "https://example.test/embeddings"),
        headers=headers,
    )
    error = openai.APIStatusError("failure", response=response, body=None)
    helper.openai_client.embeddings.with_raw_response.create.side_effect = error
    mocker.patch("time.sleep")
    mocker.patch("time.monotonic", return_value=0)

    with pytest.raises(openai.APIStatusError):
        helper.generate_embeddings("text")
    assert (
        helper.openai_client.embeddings.with_raw_response.create.call_count
        == expected_attempts
    )


@pytest.mark.parametrize(
    "headers,expected",
    [
        ({"retry-after-ms": "1234"}, 1.234),
        ({"retry-after-ms": "bad", "retry-after": "3"}, 3.0),
        ({"retry-after-ms": "nan"}, None),
        ({"retry-after": "-1"}, None),
    ],
)
def test_embedding_retry_after_parsing(headers, expected):
    from src.utilities.helpers.llm_helper import _retry_after_seconds

    assert _retry_after_seconds(headers) == expected


def test_embedding_retry_after_http_date():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    from src.utilities.helpers.llm_helper import _retry_after_seconds

    retry_at = datetime.now(timezone.utc) + timedelta(seconds=30)
    delay = _retry_after_seconds({"retry-after": format_datetime(retry_at)})

    assert 28 <= delay <= 30


def test_embedding_retry_does_not_shorten_server_delay(mocker):
    import httpx
    import openai
    from src.utilities.helpers.llm_helper import LLMHelper

    helper = LLMHelper.__new__(LLMHelper)
    helper.env_helper = SimpleNamespace(AZURE_SEARCH_DIMENSIONS="1536")
    helper.embedding_model = "text-embedding-3-small"
    helper.openai_client = mocker.Mock()
    helper.openai_client.with_options.return_value = helper.openai_client
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://example.test/embeddings"),
        headers={"retry-after-ms": "200000"},
    )
    helper.openai_client.embeddings.with_raw_response.create.side_effect = (
        openai.RateLimitError("rate limited", response=response, body=None)
    )
    sleep = mocker.patch("time.sleep")
    mocker.patch("time.monotonic", return_value=0)

    with pytest.raises(openai.RateLimitError):
        helper.generate_embeddings("text")

    sleep.assert_not_called()
    assert helper.openai_client.embeddings.with_raw_response.create.call_count == 1


def test_embedding_retry_bounds_timeout_by_remaining_budget(mocker):
    import httpx
    import openai
    from src.utilities.helpers import llm_helper

    clock = SimpleNamespace(now=0.0)

    def sleep(delay):
        clock.now += delay

    mocker.patch.object(
        llm_helper, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)
    )
    helper = llm_helper.LLMHelper.__new__(llm_helper.LLMHelper)
    helper.env_helper = SimpleNamespace(
        AZURE_SEARCH_DIMENSIONS="1536",
        AZURE_OPENAI_EMBEDDING_MIN_INTERVAL_SECONDS=0,
        AZURE_OPENAI_EMBEDDING_RETRY_BUDGET_SECONDS=3,
    )
    helper.embedding_model = "text-embedding-3-small"
    helper.openai_client = mocker.Mock()
    helper.openai_client.with_options.return_value = helper.openai_client
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://example.test/embeddings"),
        headers={"retry-after": "2"},
    )
    helper.openai_client.embeddings.with_raw_response.create.side_effect = [
        openai.RateLimitError("rate limited", response=response, body=None),
        SimpleNamespace(
            headers={},
            parse=lambda: SimpleNamespace(data=[SimpleNamespace(embedding=[0.1])]),
        ),
    ]

    assert helper.generate_embeddings([1, 2]) == [0.1]
    assert helper.openai_client.with_options.call_args_list == [
        mocker.call(max_retries=0, timeout=3.0),
        mocker.call(max_retries=0, timeout=1.0),
    ]
    assert helper.openai_client.embeddings.with_raw_response.create.call_args.kwargs[
        "input"
    ] == [[1, 2]]


def test_embedding_diagnostics_ignore_unsafe_headers():
    from src.utilities.helpers.llm_helper import _rate_limit_metadata

    assert _rate_limit_metadata(
        {
            "x-request-id": "secret?sig=private",
            "x-ratelimit-remaining-tokens": "nan",
            "x-ratelimit-limit-requests": "60",
            "authorization": "secret",
        }
    ) == {"x_ratelimit_limit_requests": 60.0}


@pytest.mark.parametrize(
    "name,value",
    [
        ("AZURE_OPENAI_EMBEDDING_MIN_INTERVAL_SECONDS", "nan"),
        ("AZURE_OPENAI_EMBEDDING_MIN_INTERVAL_SECONDS", "-1"),
        ("AZURE_OPENAI_EMBEDDING_RETRY_MAX_ATTEMPTS", "0"),
        ("AZURE_OPENAI_EMBEDDING_RETRY_BUDGET_SECONDS", "inf"),
        ("AZURE_OPENAI_EMBEDDING_REQUEST_TIMEOUT_SECONDS", "301"),
    ],
)
def test_embedding_settings_reject_invalid_values(name, value, monkeypatch):
    from src.utilities.helpers.env_helper import EnvHelper

    monkeypatch.setenv("DATABASE_TYPE", "CosmosDB")
    monkeypatch.setenv(name, value)
    EnvHelper.clear_instance()
    try:
        with pytest.raises(ValueError, match=name):
            EnvHelper()
    finally:
        EnvHelper.clear_instance()


def test_push_embedding_failure_does_not_upload_or_mark_complete(mocker):
    from src.utilities.common.source_document import SourceDocument
    from src.utilities.document_loading.strategies import LoadingStrategy
    from src.utilities.helpers.embedders.push_embedder import PushEmbedder

    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    documents = [
        SourceDocument.from_metadata(
            content=f"chunk {index}", metadata={}, document_url=blob_url, idx=index
        )
        for index in range(2)
    ]
    embedder = PushEmbedder.__new__(PushEmbedder)
    embedder.env_helper = SimpleNamespace(
        AZURE_SEARCH_DOC_UPLOAD_BATCH_SIZE=100,
        AZURE_SEARCH_FIELDS_ID="id",
        AZURE_SEARCH_SOURCE_COLUMN="source",
        AZURE_SEARCH_TITLE_COLUMN="title",
        AZURE_SEARCH_CHUNK_COLUMN="chunk",
        AZURE_SEARCH_OFFSET_COLUMN="offset",
        AZURE_SEARCH_CONTENT_COLUMN="content",
        AZURE_SEARCH_CONTENT_VECTOR_COLUMN="content_vector",
        AZURE_SEARCH_FIELDS_METADATA="metadata",
    )
    embedder.document_loading = mocker.Mock()
    embedder.document_loading.load.return_value = documents
    embedder.document_chunking = mocker.Mock()
    embedder.document_chunking.chunk.return_value = documents
    embedder.llm_helper = mocker.Mock()
    embedder.llm_helper.generate_embeddings.side_effect = [[0.1], RuntimeError("429")]
    embedder.azure_search_helper = mocker.Mock()
    embedder.blob_client = mocker.Mock()
    embedder.embedding_configs = {
        "pdf": SimpleNamespace(
            use_advanced_image_processing=False,
            loading=SimpleNamespace(loading_strategy=LoadingStrategy.CONTRACT),
            chunking=object(),
        )
    }

    with pytest.raises(RuntimeError, match="429"):
        embedder.embed_file(f"{blob_url}?sas", "example.pdf")

    assert embedder.llm_helper.generate_embeddings.call_count == 2
    embedder.azure_search_helper.get_search_client.assert_not_called()
    embedder.azure_search_helper.get_contract_search_client.assert_not_called()
    embedder.blob_client.upsert_blob_metadata.assert_not_called()


def test_embedding_retry_uses_real_sdk_transport(mocker, caplog):
    import httpx
    from openai import AzureOpenAI
    from src.utilities.helpers import llm_helper

    clock = SimpleNamespace(now=0.0, delays=[])

    def sleep(delay):
        clock.delays.append(delay)
        clock.now += delay

    mocker.patch.object(
        llm_helper, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)
    )
    requests = []

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                429,
                headers={"retry-after-ms": "61000", "x-request-id": "request-1"},
                json={"error": {"message": "secret payload"}},
            )
        return httpx.Response(
            200,
            headers={"x-ratelimit-remaining-tokens": "42"},
            json={
                "data": [{"embedding": [0.1, 0.2], "index": 0, "object": "embedding"}],
                "model": "text-embedding-3-small",
                "object": "list",
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    helper = llm_helper.LLMHelper.__new__(llm_helper.LLMHelper)
    helper.env_helper = SimpleNamespace(AZURE_SEARCH_DIMENSIONS="1536")
    helper.embedding_model = "text-embedding-3-small"
    helper.openai_client = AzureOpenAI(
        azure_endpoint="https://example.test",
        api_key="test-key",
        api_version="2024-02-01",
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    caplog.set_level(logging.DEBUG, logger=llm_helper.__name__)

    assert helper.generate_embeddings("sensitive document") == [0.1, 0.2]
    assert len(requests) == 2
    assert clock.delays == [61.0]
    assert "secret payload" not in caplog.text
    assert "sensitive document" not in caplog.text
    assert any(
        getattr(record, "embedding_request_id", None) == "request-1"
        for record in caplog.records
    )
    assert any(
        getattr(record, "x_ratelimit_remaining_tokens", None) == 42
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "module_name",
    ["src.utilities.common.source_document", "utilities.common.source_document"],
)
def test_source_document_generation_scopes_chunk_identity(module_name):
    SourceDocument = importlib.import_module(module_name).SourceDocument

    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"

    def chunk(generation, index, sas):
        return SourceDocument.from_metadata(
            content="content",
            metadata={},
            document_url=f"{blob_url}?{sas}",
            idx=index,
            generation=generation,
        )

    first = chunk("generation-a", 0, "first-sas")
    assert first.id == chunk("generation-a", 0, "renewed-sas").id
    assert first.id != chunk("generation-b", 0, "first-sas").id
    assert first.id != chunk("generation-a", 1, "first-sas").id
    other_blob = SourceDocument.from_metadata(
        content="content",
        metadata={},
        document_url="https://example.blob.core.windows.net/documents/other.pdf",
        idx=0,
        generation="generation-a",
    )
    assert first.id != other_blob.id


@pytest.mark.parametrize(
    "module_name",
    ["src.utilities.common.source_document", "utilities.common.source_document"],
)
def test_source_document_legacy_identity_is_unchanged(module_name):
    SourceDocument = importlib.import_module(module_name).SourceDocument

    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    document = SourceDocument.from_metadata(
        content="content", metadata={}, document_url=f"{blob_url}?sas", idx=0
    )

    expected_hash = hashlib.sha1(f"{blob_url}_0".encode("utf-8")).hexdigest()
    assert document.id == f"doc_{expected_hash}"


@pytest.mark.parametrize("generation", ["", "  ", 42])
def test_source_document_rejects_invalid_generation(generation):
    from src.utilities.common.source_document import SourceDocument

    with pytest.raises(ValueError):
        SourceDocument.from_metadata(
            content="content",
            metadata={},
            document_url="https://example.blob.core.windows.net/documents/example.pdf",
            idx=0,
            generation=generation,
        )


@pytest.mark.parametrize("index", [None, -1, True, 1.5])
def test_source_document_rejects_invalid_generation_chunk_index(index):
    from src.utilities.common.source_document import SourceDocument

    with pytest.raises(ValueError):
        SourceDocument.from_metadata(
            content="content",
            metadata={},
            document_url="https://example.blob.core.windows.net/documents/example.pdf",
            idx=index,
            generation="generation-a",
        )


@pytest.mark.parametrize(
    "document_url", [None, "relative.pdf", "https://", "https://user@example.com/a"]
)
def test_source_document_rejects_invalid_generation_source(document_url):
    from src.utilities.common.source_document import SourceDocument

    with pytest.raises(ValueError):
        SourceDocument.from_metadata(
            content="content",
            metadata={},
            document_url=document_url,
            idx=0,
            generation="generation-a",
        )


def test_source_document_rejects_explicit_id_with_generation():
    from src.utilities.common.source_document import SourceDocument

    with pytest.raises(ValueError):
        SourceDocument.from_metadata(
            content="content",
            metadata={"id": "legacy-id"},
            document_url="https://example.blob.core.windows.net/documents/example.pdf",
            idx=0,
            generation="generation-a",
        )


@pytest.mark.parametrize(
    "metadata",
    [
        {"source": "https://example.blob.core.windows.net/documents/other.pdf"},
        {"chunk": 1},
        {"chunk": False},
    ],
)
def test_source_document_rejects_conflicting_generation_metadata(metadata):
    from src.utilities.common.source_document import SourceDocument

    with pytest.raises(ValueError):
        SourceDocument.from_metadata(
            content="content",
            metadata=metadata,
            document_url="https://example.blob.core.windows.net/documents/example.pdf",
            idx=0,
            generation="generation-a",
        )


def test_source_document_accepts_matching_generation_metadata():
    from src.utilities.common.source_document import SourceDocument

    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    expected_source = f"{blob_url}_SAS_TOKEN_PLACEHOLDER_"
    document = SourceDocument.from_metadata(
        content="content",
        metadata={"source": expected_source, "chunk": 0},
        document_url=f"{blob_url}?sas",
        idx=0,
        generation="generation-a",
    )

    assert document.source == expected_source
    assert document.chunk == 0


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
def test_source_document_generation_survives_serialization(package):
    import json

    SourceDocument = importlib.import_module(
        f"{package}.common.source_document"
    ).SourceDocument

    document = SourceDocument.from_metadata(
        content="content",
        metadata={},
        document_url="https://example.blob.core.windows.net/documents/example.pdf",
        idx=0,
        generation="generation-a",
    )

    serialized = document.to_json()
    for decoded in (
        SourceDocument.from_json(serialized),
        SourceDocument.from_dict(json.loads(serialized)),
    ):
        assert decoded.source_generation == "generation-a"
        assert decoded.id == document.id
        assert decoded.content == document.content
        assert decoded.source == document.source


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
def test_source_document_loads_legacy_serialized_data(package):
    import json

    SourceDocument = importlib.import_module(
        f"{package}.common.source_document"
    ).SourceDocument

    data = {
        "id": "legacy-id",
        "content": "content",
        "source": "https://example.blob.core.windows.net/documents/example.pdf",
        "title": "example.pdf",
        "chunk": 0,
        "offset": 0,
        "page_number": 1,
        "chunk_id": None,
    }

    for document in (
        SourceDocument.from_json(json.dumps(data)),
        SourceDocument.from_dict(data),
    ):
        assert document.id == data["id"]
        assert document.content == data["content"]
        assert document.source == data["source"]
        assert document.source_generation is None
        assert json.loads(document.to_json()) == data


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
@pytest.mark.parametrize("generation", [None, "generation-a"])
def test_push_document_metadata_preserves_generation(package, generation):
    import json

    SourceDocument = importlib.import_module(
        f"{package}.common.source_document"
    ).SourceDocument
    PushEmbedder = importlib.import_module(
        f"{package}.helpers.embedders.push_embedder"
    ).PushEmbedder
    document = SourceDocument.from_metadata(
        content="content",
        metadata={},
        document_url="https://example.blob.core.windows.net/documents/example.pdf",
        idx=0,
        generation=generation,
    )
    embedder = PushEmbedder.__new__(PushEmbedder)
    embedder.llm_helper = SimpleNamespace(generate_embeddings=lambda content: [0.1])
    embedder.env_helper = SimpleNamespace(
        AZURE_SEARCH_FIELDS_ID="id",
        AZURE_SEARCH_SOURCE_COLUMN="source",
        AZURE_SEARCH_TITLE_COLUMN="title",
        AZURE_SEARCH_CHUNK_COLUMN="chunk",
        AZURE_SEARCH_OFFSET_COLUMN="offset",
        AZURE_SEARCH_CONTENT_COLUMN="content",
        AZURE_SEARCH_CONTENT_VECTOR_COLUMN="content_vector",
        AZURE_SEARCH_FIELDS_METADATA="metadata",
    )

    search_document = embedder._PushEmbedder__convert_to_search_document(document)
    metadata = json.loads(search_document["metadata"])

    if generation is None:
        assert "source_generation" not in metadata
        assert "source_generation" not in search_document
    else:
        assert metadata["source_generation"] == generation
        assert search_document["source_generation"] == generation


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
@pytest.mark.parametrize("method", ["create_index", "create_contract_index"])
@pytest.mark.parametrize("include_generation", [False, True])
def test_push_index_generation_field_is_explicit_opt_in(
    package, method, include_generation, mocker
):
    module = importlib.import_module(f"{package}.helpers.azure_search_helper")
    helper = module.AzureSearchHelper.__new__(module.AzureSearchHelper)
    helper.env_helper = SimpleNamespace(
        AZURE_SEARCH_FIELDS_ID="id",
        AZURE_SEARCH_CONTENT_COLUMN="content",
        AZURE_SEARCH_CONTENT_VECTOR_COLUMN="content_vector",
        AZURE_SEARCH_FIELDS_METADATA="metadata",
        AZURE_SEARCH_TITLE_COLUMN="title",
        AZURE_SEARCH_SOURCE_COLUMN="source",
        AZURE_SEARCH_CHUNK_COLUMN="chunk",
        AZURE_SEARCH_OFFSET_COLUMN="offset",
        AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION=False,
        USE_ADVANCED_IMAGE_PROCESSING=False,
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="contracts",
        AZURE_SEARCH_SEMANTIC_SEARCH_CONFIG="default",
    )
    mocker.patch.object(module.AzureSearchHelper, "_search_dimension", 1536)
    helper._index_not_exists = mocker.Mock(return_value=True)
    helper.search_index_client = mocker.Mock()

    if include_generation:
        getattr(helper, method)(include_generation=True)
    else:
        getattr(helper, method)()

    index = helper.search_index_client.create_index.call_args.args[0]
    fields = [field for field in index.fields if field.name == "source_generation"]
    assert bool(fields) is include_generation
    if include_generation:
        assert len(fields) == 1
        assert fields[0].type == "Edm.String"
        assert fields[0].filterable is True


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
@pytest.mark.parametrize("method", ["create_index", "create_contract_index"])
@pytest.mark.parametrize(
    ("field_type", "filterable"),
    [(None, None), ("Edm.Int32", True), ("Edm.String", False)],
)
def test_push_generation_schema_rejects_incompatible_existing_index(
    package, method, field_type, filterable, mocker
):
    azure_search_helper = importlib.import_module(
        f"{package}.helpers.azure_search_helper"
    )
    helper = azure_search_helper.AzureSearchHelper.__new__(
        azure_search_helper.AzureSearchHelper
    )
    helper.env_helper = SimpleNamespace(
        AZURE_SEARCH_FIELDS_ID="id",
        AZURE_SEARCH_CONTENT_COLUMN="content",
        AZURE_SEARCH_CONTENT_VECTOR_COLUMN="content_vector",
        AZURE_SEARCH_FIELDS_METADATA="metadata",
        AZURE_SEARCH_TITLE_COLUMN="title",
        AZURE_SEARCH_SOURCE_COLUMN="source",
        AZURE_SEARCH_CHUNK_COLUMN="chunk",
        AZURE_SEARCH_OFFSET_COLUMN="offset",
        AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION=False,
        USE_ADVANCED_IMAGE_PROCESSING=False,
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="contracts",
        AZURE_SEARCH_SEMANTIC_SEARCH_CONFIG="default",
    )
    mocker.patch.object(
        azure_search_helper.AzureSearchHelper, "_search_dimension", 1536
    )
    helper._index_not_exists = mocker.Mock(return_value=False)
    helper.search_index_client = mocker.Mock()
    helper.search_index_client.get_index.return_value.fields = (
        []
        if field_type is None
        else [
            SimpleNamespace(
                name="source_generation", type=field_type, filterable=filterable
            )
        ]
    )

    with pytest.raises(ValueError, match="source_generation"):
        getattr(helper, method)(include_generation=True)

    helper.search_index_client.create_index.assert_not_called()
    helper.search_index_client.create_or_update_index.assert_not_called()


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
@pytest.mark.parametrize("method", ["create_index", "create_contract_index"])
def test_push_generation_schema_checks_existing_index_without_embeddings(
    package, method, mocker
):
    azure_search_helper = importlib.import_module(
        f"{package}.helpers.azure_search_helper"
    )
    helper = azure_search_helper.AzureSearchHelper.__new__(
        azure_search_helper.AzureSearchHelper
    )
    helper.env_helper = SimpleNamespace(
        AZURE_SEARCH_FIELDS_ID="id",
        AZURE_SEARCH_CONTENT_COLUMN="content",
        AZURE_SEARCH_CONTENT_VECTOR_COLUMN="content_vector",
        AZURE_SEARCH_FIELDS_METADATA="metadata",
        AZURE_SEARCH_TITLE_COLUMN="title",
        AZURE_SEARCH_SOURCE_COLUMN="source",
        AZURE_SEARCH_CHUNK_COLUMN="chunk",
        AZURE_SEARCH_OFFSET_COLUMN="offset",
        AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION=False,
        USE_ADVANCED_IMAGE_PROCESSING=False,
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="contracts",
        AZURE_SEARCH_SEMANTIC_SEARCH_CONFIG="default",
    )
    helper._index_not_exists = mocker.Mock(return_value=False)
    helper.search_index_client = mocker.Mock()
    helper.search_index_client.get_index.return_value.fields = [
        SimpleNamespace(name="source_generation", type="Edm.String", filterable=True)
    ]
    dimension = mocker.patch.object(
        azure_search_helper.AzureSearchHelper,
        "search_dimensions",
        new_callable=mocker.PropertyMock,
        side_effect=AssertionError("Unexpected embedding lookup"),
    )

    getattr(helper, method)(include_generation=True)

    dimension.assert_not_called()
    helper.search_index_client.create_index.assert_not_called()


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
def test_page_chunking_assigns_unique_generation_ordinals(package, mocker):
    SourceDocument = importlib.import_module(
        f"{package}.common.source_document"
    ).SourceDocument
    page = importlib.import_module(f"{package}.document_chunking.page")

    splitter = mocker.patch.object(page.MarkdownTextSplitter, "from_tiktoken_encoder")
    splitter.return_value.split_text.side_effect = [
        ["first", "second"],
        ["third"],
    ] * 3
    source = "https://example.blob.core.windows.net/documents/example.pdf?sas"
    documents = [
        SourceDocument(content="page one", source=source, page_number=1, offset=0),
        SourceDocument(content="page two", source=source, page_number=2, offset=10),
    ]
    settings = SimpleNamespace(chunk_size=10, chunk_overlap=0)

    chunks = page.PageDocumentChunking().chunk(
        documents, settings, generation="generation-a"
    )
    repeated = page.PageDocumentChunking().chunk(
        documents, settings, generation="generation-a"
    )
    replacement = page.PageDocumentChunking().chunk(
        documents, settings, generation="generation-b"
    )

    assert [chunk.chunk for chunk in chunks] == [0, 1, 2]
    assert [chunk.page_number for chunk in chunks] == [1, 1, 2]
    assert all(chunk.source_generation == "generation-a" for chunk in chunks)
    assert all(chunk.source_generation == "generation-b" for chunk in replacement)
    assert len({chunk.id for chunk in chunks}) == 3
    assert [chunk.id for chunk in chunks] == [chunk.id for chunk in repeated]
    assert {chunk.id for chunk in chunks}.isdisjoint(chunk.id for chunk in replacement)


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
def test_page_chunking_preserves_legacy_ordinals(package, mocker):
    SourceDocument = importlib.import_module(
        f"{package}.common.source_document"
    ).SourceDocument
    page = importlib.import_module(f"{package}.document_chunking.page")

    splitter = mocker.patch.object(page.MarkdownTextSplitter, "from_tiktoken_encoder")
    splitter.return_value.split_text.return_value = ["first", "second"]
    source = "https://example.blob.core.windows.net/documents/example.pdf?sas"
    documents = [SourceDocument(content="page", source=source, page_number=1)]
    settings = SimpleNamespace(chunk_size=10, chunk_overlap=0)

    chunks = page.PageDocumentChunking().chunk(documents, settings)

    assert [chunk.chunk for chunk in chunks] == [0, 0]
    assert chunks[0].id == chunks[1].id


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
@pytest.mark.parametrize(
    ("module_name", "class_name", "splitter_name", "is_json"),
    [
        ("layout", "LayoutDocumentChunking", "MarkdownTextSplitter", False),
        (
            "fixed_size_overlap",
            "FixedSizeOverlapDocumentChunking",
            "TokenTextSplitter",
            False,
        ),
        ("json", "JSONDocumentChunking", "RecursiveJsonSplitter", True),
    ],
)
def test_chunkers_scope_ids_by_generation(
    package, module_name, class_name, splitter_name, is_json, mocker
):
    SourceDocument = importlib.import_module(
        f"{package}.common.source_document"
    ).SourceDocument
    module = importlib.import_module(f"{package}.document_chunking.{module_name}")
    splitter_type = getattr(module, splitter_name)
    if is_json:
        splitter = mocker.patch.object(module, splitter_name).return_value
        splitter.split_json.return_value = [{"part": 1}, {"part": 2}]
    else:
        splitter = mocker.patch.object(
            splitter_type, "from_tiktoken_encoder"
        ).return_value
        splitter.split_text.return_value = ["first", "second"]
    source = "https://example.blob.core.windows.net/documents/example.pdf?sas"
    documents = [SourceDocument(content='{"part": 1}', source=source)]
    settings = SimpleNamespace(chunk_size=10, chunk_overlap=0)
    chunker = getattr(module, class_name)()

    first = chunker.chunk(documents, settings, generation="generation-a")
    repeated = chunker.chunk(documents, settings, generation="generation-a")
    replacement = chunker.chunk(documents, settings, generation="generation-b")
    legacy = chunker.chunk(documents, settings)

    assert [chunk.chunk for chunk in first] == [0, 1]
    assert all(chunk.source_generation == "generation-a" for chunk in first)
    assert all(chunk.source_generation == "generation-b" for chunk in replacement)
    assert all(chunk.source_generation is None for chunk in legacy)
    assert [chunk.id for chunk in first] == [chunk.id for chunk in repeated]
    assert {chunk.id for chunk in first}.isdisjoint(chunk.id for chunk in replacement)
    expected = SourceDocument.from_metadata(
        content="ignored", metadata={}, document_url=source, idx=0
    )
    assert legacy[0].id == expected.id


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
def test_chunking_helper_passes_generation_only_when_requested(package, mocker):
    document_chunking_helper = importlib.import_module(
        f"{package}.helpers.document_chunking_helper"
    )

    chunker = mocker.Mock()
    mocker.patch.object(
        document_chunking_helper, "get_document_chunker", return_value=chunker
    )
    documents = [object()]
    settings = SimpleNamespace(chunking_strategy=SimpleNamespace(value="page"))
    helper = document_chunking_helper.DocumentChunking()

    helper.chunk(documents, settings)
    chunker.chunk.assert_called_once_with(documents, settings)
    chunker.chunk.reset_mock()

    helper.chunk(documents, settings, generation="generation-a")
    chunker.chunk.assert_called_once_with(
        documents, settings, generation="generation-a"
    )


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
def test_chunking_helper_uses_generation_aware_page_chunker(package, mocker):
    SourceDocument = importlib.import_module(
        f"{package}.common.source_document"
    ).SourceDocument
    page = importlib.import_module(f"{package}.document_chunking.page")
    document_chunking_helper = importlib.import_module(
        f"{package}.helpers.document_chunking_helper"
    )
    splitter = mocker.patch.object(page.MarkdownTextSplitter, "from_tiktoken_encoder")
    splitter.return_value.split_text.return_value = ["first", "second"]
    source = "https://example.blob.core.windows.net/documents/example.pdf?sas"
    documents = [SourceDocument(content="page", source=source, page_number=1)]
    settings = SimpleNamespace(
        chunking_strategy=SimpleNamespace(value="page"), chunk_size=10, chunk_overlap=0
    )

    chunks = document_chunking_helper.DocumentChunking().chunk(
        documents, settings, generation="generation-a"
    )

    assert [chunk.chunk for chunk in chunks] == [0, 1]
    assert len({chunk.id for chunk in chunks}) == 2


@pytest.mark.parametrize("mode", ["push", "integrated"])
def test_embed_file_does_not_log_sas(mode, mocker, caplog):
    source_url = (
        "https://example.blob.core.windows.net/documents/example.pdf?sig=secret"
    )
    if mode == "push":
        from src.utilities.helpers.embedders.push_embedder import PushEmbedder

        embedder = PushEmbedder.__new__(PushEmbedder)
        embedder.embedding_configs = {"pdf": object()}
        embedder.blob_client = mocker.Mock()
        mocker.patch.object(embedder, "_PushEmbedder__embed")
    else:
        from src.utilities.helpers.embedders.integrated_vectorization_embedder import (
            IntegratedVectorizationEmbedder,
        )

        embedder = IntegratedVectorizationEmbedder.__new__(
            IntegratedVectorizationEmbedder
        )
        mocker.patch.object(embedder, "process_using_integrated_vectorization")

    with caplog.at_level(logging.INFO):
        embedder.embed_file(source_url, "example.pdf")

    assert "sig=secret" not in caplog.text


def test_push_processing_does_not_log_sas(mocker, caplog):
    from src.utilities.helpers.embedders.push_embedder import PushEmbedder

    embedder = PushEmbedder.__new__(PushEmbedder)
    embedder.document_loading = mocker.Mock()
    embedder.document_loading.load.return_value = []
    embedder.document_chunking = mocker.Mock()
    embedder.document_chunking.chunk.return_value = []
    config = SimpleNamespace(
        use_advanced_image_processing=False, loading=object(), chunking=object()
    )

    with caplog.at_level(logging.INFO):
        embedder._PushEmbedder__embed(
            "https://example.blob.core.windows.net/documents/example.pdf?sig=secret",
            "pdf",
            config,
        )

    assert "sig=secret" not in caplog.text


def test_integrated_processing_does_not_log_sas_on_failure(mocker, caplog):
    from src.utilities.helpers.embedders import integrated_vectorization_embedder

    embedder = (
        integrated_vectorization_embedder.IntegratedVectorizationEmbedder.__new__(
            integrated_vectorization_embedder.IntegratedVectorizationEmbedder
        )
    )
    embedder.env_helper = object()
    mocker.patch.object(
        integrated_vectorization_embedder.ConfigHelper, "get_active_config_or_default"
    )
    mocker.patch.object(
        integrated_vectorization_embedder,
        "AzureSearchDatasource",
        side_effect=ValueError("sig=secret"),
    )

    with caplog.at_level(logging.INFO), pytest.raises(ValueError):
        embedder.process_using_integrated_vectorization(
            "https://example.blob.core.windows.net/documents/example.pdf?sig=secret"
        )

    assert "sig=secret" not in caplog.text


@pytest.mark.parametrize(
    ("module_name", "handler_name"),
    [
        ("azure_search_handler", "AzureSearchHandler"),
        (
            "integrated_vectorization_search_handler",
            "IntegratedVectorizationSearchHandler",
        ),
    ],
)
def test_delete_files_raises_on_partial_search_failure(module_name, handler_name):
    module = importlib.import_module(f"src.utilities.search.{module_name}")
    handler = getattr(module, handler_name).__new__(getattr(module, handler_name))
    handler.search_client = SimpleNamespace(
        delete_documents=lambda documents: [
            SimpleNamespace(succeeded=True),
            SimpleNamespace(succeeded=False),
        ]
    )

    with pytest.raises(RuntimeError):
        handler.delete_files({"example.pdf": ["first", "second"]})


@pytest.mark.parametrize(
    ("module_name", "handler_name", "key"),
    [
        ("azure_search_handler", "AzureSearchHandler", "id"),
        (
            "integrated_vectorization_search_handler",
            "IntegratedVectorizationSearchHandler",
            "chunk_id",
        ),
    ],
)
def test_delete_files_checks_success_and_uses_index_key(
    module_name, handler_name, key, mocker
):
    module = importlib.import_module(f"src.utilities.search.{module_name}")
    handler = getattr(module, handler_name).__new__(getattr(module, handler_name))
    handler.search_client = SimpleNamespace(
        delete_documents=mocker.Mock(return_value=[SimpleNamespace(succeeded=True)])
    )

    assert handler.delete_files({"example.pdf": ["first"]}) == "example.pdf"
    handler.search_client.delete_documents.assert_called_once_with([{key: "first"}])


def test_delete_documents_rejects_missing_results(mocker):
    from src.utilities.search.azure_search_handler import AzureSearchHandler

    handler = AzureSearchHandler.__new__(AzureSearchHandler)
    handler.search_client = SimpleNamespace(
        delete_documents=mocker.Mock(return_value=[])
    )

    with pytest.raises(RuntimeError):
        handler.delete_files({"example.pdf": ["first"]})


def test_delete_documents_splits_large_batches(mocker):
    from src.utilities.search.azure_search_handler import AzureSearchHandler

    handler = AzureSearchHandler.__new__(AzureSearchHandler)
    delete_documents = mocker.Mock(
        side_effect=lambda documents: [
            SimpleNamespace(succeeded=True) for _ in documents
        ]
    )
    handler.search_client = SimpleNamespace(delete_documents=delete_documents)
    documents = [{"id": str(index)} for index in range(1001)]

    handler._delete_documents(documents)

    assert delete_documents.call_count == 2
    assert len(delete_documents.call_args_list[0].args[0]) == 1000
    assert len(delete_documents.call_args_list[1].args[0]) == 1


def test_delete_documents_propagates_later_batch_failure(mocker):
    from src.utilities.search.azure_search_handler import AzureSearchHandler

    handler = AzureSearchHandler.__new__(AzureSearchHandler)
    delete_documents = mocker.Mock(
        side_effect=[
            [SimpleNamespace(succeeded=True) for _ in range(1000)],
            [SimpleNamespace(succeeded=False)],
        ]
    )
    handler.search_client = SimpleNamespace(delete_documents=delete_documents)
    documents = [{"id": str(index)} for index in range(1001)]

    with pytest.raises(RuntimeError):
        handler._delete_documents(documents)


@pytest.mark.parametrize(
    ("module_name", "handler_name", "key"),
    [
        ("azure_search_handler", "AzureSearchHandler", "id"),
        (
            "integrated_vectorization_search_handler",
            "IntegratedVectorizationSearchHandler",
            "chunk_id",
        ),
    ],
)
def test_delete_from_index_processes_all_matching_chunks(
    module_name, handler_name, key, mocker
):
    module = importlib.import_module(f"src.utilities.search.{module_name}")
    handler = getattr(module, handler_name).__new__(getattr(module, handler_name))
    results = mocker.MagicMock()
    results.get_count.return_value = 1001
    results.__iter__.return_value = iter(
        {key: str(index), "title": "example.pdf"} for index in range(1001)
    )
    handler.search_by_blob_url = mocker.Mock(return_value=results)
    delete_documents = mocker.Mock(
        side_effect=lambda documents: [
            SimpleNamespace(succeeded=True) for _ in documents
        ]
    )
    handler.search_client = SimpleNamespace(delete_documents=delete_documents)
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"

    handler.delete_from_index(blob_url)

    handler.search_by_blob_url.assert_called_once_with(blob_url)
    assert delete_documents.call_count == 2
    assert delete_documents.call_args_list[0].args[0][0] == {key: "0"}
    assert delete_documents.call_args_list[1].args[0] == [{key: "1000"}]


def _generation_delete_handler(package, mocker):
    module = importlib.import_module(f"{package}.search.azure_search_handler")
    handler = module.AzureSearchHandler.__new__(module.AzureSearchHandler)
    handler.create_if_missing = False
    handler.env_helper = SimpleNamespace(
        AZURE_SEARCH_INDEX="contracts",
        AZURE_STORAGE_ACCOUNT_ENDPOINT="https://example.blob.core.windows.net/",
        AZURE_BLOB_CONTAINER_NAME="documents",
    )
    handler.search_index_client = mocker.Mock()
    handler.search_index_client.get_index.return_value.fields = [
        SimpleNamespace(name="id", type="Edm.String", key=True, filterable=True),
        SimpleNamespace(name="source", type="Edm.String", key=False, filterable=True),
        SimpleNamespace(name="chunk", type="Edm.Int32", key=False, filterable=True),
        SimpleNamespace(
            name="source_generation", type="Edm.String", key=False, filterable=True
        ),
    ]
    handler.search_client = mocker.Mock()
    handler.search_client.delete_documents.side_effect = lambda documents: [
        SimpleNamespace(succeeded=True) for document in documents
    ]
    return handler


def _generation_chunk_id(package, blob_url, generation, index):
    SourceDocument = importlib.import_module(
        f"{package}.common.source_document"
    ).SourceDocument
    return SourceDocument.from_metadata(
        content="", metadata={}, document_url=blob_url, idx=index, generation=generation
    ).id


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
def test_push_generation_delete_targets_only_matching_generation(package, mocker):
    handler = _generation_delete_handler(package, mocker)
    blob_url = "https://example.blob.core.windows.net/documents/O'Brien.pdf"
    source = f"{blob_url}_SAS_TOKEN_PLACEHOLDER_"
    chunk_id = _generation_chunk_id(package, blob_url, "old'gen", 0)
    handler.search_client.search.return_value = [
        {"id": chunk_id, "source": source, "source_generation": "old'gen", "chunk": 0}
    ]

    handler.delete_generation_from_index(blob_url, "old'gen")

    assert handler.search_client.search.call_args.kwargs["filter"] == (
        "source eq 'https://example.blob.core.windows.net/documents/O''Brien.pdf"
        "_SAS_TOKEN_PLACEHOLDER_' and source_generation eq 'old''gen'"
    )
    handler.search_client.delete_documents.assert_called_once_with([{"id": chunk_id}])


@pytest.mark.parametrize("generation", [None, "", "  ", 42])
def test_push_generation_delete_rejects_invalid_generation(generation, mocker):
    handler = _generation_delete_handler("src.utilities", mocker)

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(
            "https://example.blob.core.windows.net/documents/example.pdf", generation
        )

    handler.search_index_client.get_index.assert_not_called()
    handler.search_client.search.assert_not_called()
    handler.search_client.delete_documents.assert_not_called()


@pytest.mark.parametrize(
    "row",
    [
        {"id": "old-id", "source": "wrong", "source_generation": "old"},
        {"id": "new-id", "source": "expected", "source_generation": "new"},
        {"id": None, "source": "expected", "source_generation": "old"},
    ],
)
def test_push_generation_delete_rejects_inconsistent_results(row, mocker):
    handler = _generation_delete_handler("src.utilities", mocker)
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    row["source"] = (
        f"{blob_url}_SAS_TOKEN_PLACEHOLDER_"
        if row["source"] == "expected"
        else row["source"]
    )
    handler.search_client.search.return_value = [row]

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(blob_url, "old")

    handler.search_client.delete_documents.assert_not_called()


def test_push_generation_delete_rejects_incompatible_schema(mocker):
    handler = _generation_delete_handler("src.utilities", mocker)
    handler.search_index_client.get_index.return_value.fields = []

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(
            "https://example.blob.core.windows.net/documents/example.pdf", "old"
        )

    handler.search_client.search.assert_not_called()
    handler.search_client.delete_documents.assert_not_called()


def test_push_generation_delete_rejects_noncanonical_chunk_id(mocker):
    handler = _generation_delete_handler("src.utilities", mocker)
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    handler.search_client.search.return_value = [
        {
            "id": "not-generation-scoped",
            "source": f"{blob_url}_SAS_TOKEN_PLACEHOLDER_",
            "source_generation": "old",
            "chunk": 0,
        }
    ]

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(blob_url, "old")

    handler.search_client.delete_documents.assert_not_called()


def test_push_generation_delete_checks_all_chunk_ids_before_deleting(mocker):
    handler = _generation_delete_handler("src.utilities", mocker)
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    source = f"{blob_url}_SAS_TOKEN_PLACEHOLDER_"
    handler.search_client.search.return_value = [
        {
            "id": _generation_chunk_id("src.utilities", blob_url, "old", 0),
            "source": source,
            "source_generation": "old",
            "chunk": 0,
        },
        {"id": "invalid", "source": source, "source_generation": "old", "chunk": 1},
    ]

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(blob_url, "old")

    handler.search_client.delete_documents.assert_not_called()


@pytest.mark.parametrize(
    ("field_name", "attribute", "value"),
    [
        ("id", "key", False),
        ("source", "filterable", False),
        ("chunk", "type", "Edm.String"),
        ("source_generation", "filterable", False),
    ],
)
def test_push_generation_delete_rejects_invalid_schema_fields(
    field_name, attribute, value, mocker
):
    handler = _generation_delete_handler("src.utilities", mocker)
    fields = handler.search_index_client.get_index.return_value.fields
    field = next(field for field in fields if field.name == field_name)
    setattr(field, attribute, value)

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(
            "https://example.blob.core.windows.net/documents/example.pdf", "old"
        )

    handler.search_client.search.assert_not_called()
    handler.search_client.delete_documents.assert_not_called()


@pytest.mark.parametrize(
    "blob_url",
    [
        "",
        "http://example.blob.core.windows.net/documents/example.pdf",
        "https://other.blob.core.windows.net/documents/example.pdf",
        "https://example.blob.core.windows.net/other/example.pdf",
        "https://example.blob.core.windows.net/documents/",
        "https://example.blob.core.windows.net/documents/example.pdf?sig=secret",
        "https://example.blob.core.windows.net/documents/example.pdf#fragment",
    ],
)
def test_push_generation_delete_rejects_untrusted_source(blob_url, mocker):
    handler = _generation_delete_handler("src.utilities", mocker)

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(blob_url, "old")

    handler.search_index_client.get_index.assert_not_called()
    handler.search_client.search.assert_not_called()
    handler.search_client.delete_documents.assert_not_called()


def test_push_generation_delete_checks_all_rows_before_deleting(mocker):
    handler = _generation_delete_handler("src.utilities", mocker)
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    source = f"{blob_url}_SAS_TOKEN_PLACEHOLDER_"
    handler.search_client.search.return_value = [
        {"id": "old-id", "source": source, "source_generation": "old"},
        {"id": "new-id", "source": source, "source_generation": "new"},
    ]

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(blob_url, "old")

    handler.search_client.delete_documents.assert_not_called()


def test_push_generation_delete_batches_all_matching_rows(mocker):
    handler = _generation_delete_handler("src.utilities", mocker)
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    source = f"{blob_url}_SAS_TOKEN_PLACEHOLDER_"
    handler.search_client.search.return_value = iter(
        {
            "id": _generation_chunk_id("src.utilities", blob_url, "old", index),
            "source": source,
            "source_generation": "old",
            "chunk": index,
        }
        for index in range(1001)
    )

    handler.delete_generation_from_index(blob_url, "old")

    assert handler.search_client.delete_documents.call_count == 2
    assert len(handler.search_client.delete_documents.call_args_list[0].args[0]) == 1000
    assert handler.search_client.delete_documents.call_args_list[1].args[0] == [
        {"id": _generation_chunk_id("src.utilities", blob_url, "old", 1000)}
    ]


def test_push_generation_delete_is_idempotent_when_no_chunks_match(mocker):
    handler = _generation_delete_handler("src.utilities", mocker)
    handler.search_client.search.return_value = []

    handler.delete_generation_from_index(
        "https://example.blob.core.windows.net/documents/example.pdf", "old"
    )

    handler.search_client.delete_documents.assert_not_called()


def test_push_generation_delete_does_not_create_missing_index(mocker):
    from azure.core.exceptions import ResourceNotFoundError

    handler = _generation_delete_handler("src.utilities", mocker)
    handler.search_index_client.get_index.side_effect = ResourceNotFoundError("missing")

    handler.delete_generation_from_index(
        "https://example.blob.core.windows.net/documents/example.pdf", "old"
    )

    handler.search_client.search.assert_not_called()
    handler.search_client.delete_documents.assert_not_called()
    handler.search_index_client.create_index.assert_not_called()


def test_push_generation_delete_propagates_schema_access_error(mocker):
    from azure.core.exceptions import HttpResponseError

    handler = _generation_delete_handler("src.utilities", mocker)
    handler.search_index_client.get_index.side_effect = HttpResponseError("denied")

    with pytest.raises(HttpResponseError):
        handler.delete_generation_from_index(
            "https://example.blob.core.windows.net/documents/example.pdf", "old"
        )

    handler.search_client.search.assert_not_called()
    handler.search_client.delete_documents.assert_not_called()


def test_push_generation_delete_requires_existing_index_client(mocker):
    handler = _generation_delete_handler("src.utilities", mocker)
    handler.create_if_missing = True

    with pytest.raises(ValueError):
        handler.delete_generation_from_index(
            "https://example.blob.core.windows.net/documents/example.pdf", "old"
        )

    handler.search_index_client.get_index.assert_not_called()
    handler.search_client.delete_documents.assert_not_called()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Deletion does not distinguish an old blob from its replacement",
)
@pytest.mark.parametrize(
    ("module_name", "handler_name", "key"),
    [
        ("azure_search_handler", "AzureSearchHandler", "id"),
        (
            "integrated_vectorization_search_handler",
            "IntegratedVectorizationSearchHandler",
            "chunk_id",
        ),
    ],
)
def test_delayed_delete_preserves_recreated_blob_chunks(
    module_name, handler_name, key, mocker
):
    from src.utilities.common.source_document import SourceDocument

    module = importlib.import_module(f"src.utilities.search.{module_name}")
    handler = getattr(module, handler_name).__new__(getattr(module, handler_name))
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    replacement = SourceDocument.from_metadata(
        content="replacement",
        metadata={},
        document_url=f"{blob_url}?replacement-sas",
        idx=0,
    )
    indexed = {replacement.id: replacement.content}
    results = mocker.MagicMock()
    results.get_count.return_value = 1
    results.__iter__.return_value = iter(
        [{key: replacement.id, "title": replacement.title}]
    )
    handler.search_by_blob_url = mocker.Mock(return_value=results)

    def delete_documents(documents):
        for document in documents:
            indexed.pop(document[key], None)
        return [SimpleNamespace(succeeded=True) for document in documents]

    handler.search_client = SimpleNamespace(delete_documents=delete_documents)
    handler.delete_from_index(blob_url)

    assert indexed.get(replacement.id) == "replacement"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="An in-flight Push write can restore a chunk after deletion",
)
def test_inflight_push_does_not_restore_deleted_chunks(mocker):
    from src.utilities.common.source_document import SourceDocument
    from src.utilities.document_loading.strategies import LoadingStrategy
    from src.utilities.helpers.embedders.push_embedder import PushEmbedder
    from src.utilities.search.azure_search_handler import AzureSearchHandler

    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    document = SourceDocument.from_metadata(
        content="old content", metadata={}, document_url=f"{blob_url}?sas", idx=0
    )
    indexed = {document.id: {"id": document.id, "title": document.title}}

    def delete_documents(documents):
        for item in documents:
            indexed.pop(item["id"], None)
        return [SimpleNamespace(succeeded=True) for item in documents]

    def upload_documents(documents):
        for item in documents:
            indexed[item["id"]] = item
        return [SimpleNamespace(succeeded=True) for item in documents]

    search_client = SimpleNamespace(
        delete_documents=delete_documents, upload_documents=upload_documents
    )
    results = mocker.MagicMock()
    results.get_count.return_value = 1
    results.__iter__.return_value = iter(list(indexed.values()))
    handler = AzureSearchHandler.__new__(AzureSearchHandler)
    handler.search_client = search_client
    handler.search_by_blob_url = mocker.Mock(return_value=results)

    def generate_embeddings(content):
        handler.delete_from_index(blob_url)
        return [0.1]

    embedder = PushEmbedder.__new__(PushEmbedder)
    embedder.env_helper = SimpleNamespace(
        AZURE_SEARCH_DOC_UPLOAD_BATCH_SIZE=1000,
        AZURE_SEARCH_FIELDS_ID="id",
        AZURE_SEARCH_SOURCE_COLUMN="source",
        AZURE_SEARCH_TITLE_COLUMN="title",
        AZURE_SEARCH_CHUNK_COLUMN="chunk",
        AZURE_SEARCH_OFFSET_COLUMN="offset",
        AZURE_SEARCH_CONTENT_COLUMN="content",
        AZURE_SEARCH_CONTENT_VECTOR_COLUMN="content_vector",
        AZURE_SEARCH_FIELDS_METADATA="metadata",
    )
    embedder.document_loading = mocker.Mock()
    embedder.document_loading.load.return_value = [document]
    embedder.document_chunking = mocker.Mock()
    embedder.document_chunking.chunk.return_value = [document]
    embedder.llm_helper = SimpleNamespace(generate_embeddings=generate_embeddings)
    embedder.azure_search_helper = mocker.Mock()
    embedder.azure_search_helper.get_search_client.return_value = search_client
    config = SimpleNamespace(
        use_advanced_image_processing=False,
        loading=SimpleNamespace(loading_strategy=LoadingStrategy.READ),
        chunking=object(),
    )

    embedder._PushEmbedder__embed(f"{blob_url}?sas", "pdf", config)

    assert indexed == {}


@pytest.mark.parametrize(
    ("module_name", "handler_name", "suffix"),
    [
        ("azure_search_handler", "AzureSearchHandler", "_SAS_TOKEN_PLACEHOLDER_"),
        (
            "integrated_vectorization_search_handler",
            "IntegratedVectorizationSearchHandler",
            "",
        ),
    ],
)
def test_search_by_blob_url_matches_full_source_and_escapes_quotes(
    module_name, handler_name, suffix, mocker
):
    module = importlib.import_module(f"src.utilities.search.{module_name}")
    handler = getattr(module, handler_name).__new__(getattr(module, handler_name))
    handler.search_client = SimpleNamespace(search=mocker.Mock())
    if module_name == "integrated_vectorization_search_handler":
        handler._check_index_exists = mocker.Mock(return_value=True)
        handler.env_helper = SimpleNamespace(AZURE_BLOB_CONTAINER_NAME="documents")
    else:
        handler.create_if_missing = True

    handler.search_by_blob_url(
        "https://example.blob.core.windows.net/documents/a/O'Brien.pdf"
    )

    assert handler.search_client.search.call_args.kwargs["filter"] == (
        "source eq 'https://example.blob.core.windows.net/documents/a/O''Brien.pdf"
        f"{suffix}'"
    )


@pytest.mark.parametrize(
    "name",
    [
        "a%20file.pdf",
        "a%2520file.pdf",
        "a%2Fb.pdf",
        "a%3Fb.pdf",
        "a%23b.pdf",
        "a%3Bb.pdf",
    ],
)
def test_push_blob_search_rejects_ambiguous_encoded_paths(name, mocker):
    from src.utilities.search.azure_search_handler import AzureSearchHandler

    handler = AzureSearchHandler.__new__(AzureSearchHandler)
    handler.create_if_missing = True
    handler.search_client = SimpleNamespace(search=mocker.Mock())
    blob_url = f"https://example.blob.core.windows.net/documents/{name}"

    with pytest.raises(ValueError, match="percent-encoded"):
        handler.search_by_blob_url(blob_url)

    handler.search_client.search.assert_not_called()


@pytest.mark.parametrize(
    "blob_url",
    [
        "",
        "https://other.blob.core.windows.net/documents/example.pdf",
        "https://example.blob.core.windows.net/other/example.pdf",
        "https://example.blob.core.windows.net/documents/",
        "https://example.blob.core.windows.net/documents/example.pdf?sig=secret",
        "https://example.blob.core.windows.net/documents/example.pdf#fragment",
        "https://user@example.blob.core.windows.net/documents/example.pdf",
        "http://example.blob.core.windows.net/documents/example.pdf",
        None,
    ],
)
def test_delete_event_rejects_untrusted_blob_url(blob_url, mocker):
    from src.functions import batch_push_results

    env = SimpleNamespace(
        AZURE_STORAGE_ACCOUNT_ENDPOINT="https://example.blob.core.windows.net/",
        AZURE_BLOB_CONTAINER_NAME="documents",
    )
    mocker.patch.object(batch_push_results, "EnvHelper", return_value=env)
    get_handler = mocker.patch.object(batch_push_results, "AzureSearchHandler")

    with pytest.raises(ValueError):
        batch_push_results._process_document_deleted_event({"data": {"url": blob_url}})

    get_handler.assert_not_called()


@pytest.mark.parametrize("name", ["a/example.pdf", "a%20b/O%27Brien.pdf"])
def test_delete_event_accepts_configured_blob_url(name, mocker):
    from src.functions import batch_push_results

    env = SimpleNamespace(
        AZURE_STORAGE_ACCOUNT_ENDPOINT="https://example.blob.core.windows.net/",
        AZURE_BLOB_CONTAINER_NAME="documents",
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="contracts",
    )
    mocker.patch.object(batch_push_results, "EnvHelper", return_value=env)
    get_handler = mocker.patch.object(batch_push_results, "AzureSearchHandler")
    blob_url = f"https://example.blob.core.windows.net/documents/{name}"

    batch_push_results._process_document_deleted_event({"data": {"url": blob_url}})

    assert get_handler.call_args_list == [
        mocker.call(env, create_if_missing=False, index_name="documents"),
        mocker.call(env, create_if_missing=False, index_name="contracts"),
    ]
    assert get_handler.return_value.delete_from_index.call_count == 2
    get_handler.return_value.delete_from_index.assert_called_with(blob_url)


def test_delete_event_targets_general_and_contract_indexes(mocker):
    from src.functions import batch_push_results

    env = SimpleNamespace(
        AZURE_STORAGE_ACCOUNT_ENDPOINT="https://example.blob.core.windows.net/",
        AZURE_BLOB_CONTAINER_NAME="documents",
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="contracts",
    )
    mocker.patch.object(batch_push_results, "EnvHelper", return_value=env)
    handler = mocker.patch.object(batch_push_results, "AzureSearchHandler")
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"

    batch_push_results._process_document_deleted_event({"data": {"url": blob_url}})

    assert handler.call_args_list == [
        mocker.call(env, create_if_missing=False, index_name="documents"),
        mocker.call(env, create_if_missing=False, index_name="contracts"),
    ]
    assert handler.return_value.delete_from_index.call_args_list == [
        mocker.call(blob_url),
        mocker.call(blob_url),
    ]


def test_delete_event_deduplicates_index_names(mocker):
    from src.functions import batch_push_results

    env = SimpleNamespace(
        AZURE_STORAGE_ACCOUNT_ENDPOINT="https://example.blob.core.windows.net/",
        AZURE_BLOB_CONTAINER_NAME="documents",
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="documents",
    )
    mocker.patch.object(batch_push_results, "EnvHelper", return_value=env)
    handler = mocker.patch.object(batch_push_results, "AzureSearchHandler")
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"

    batch_push_results._process_document_deleted_event({"data": {"url": blob_url}})

    handler.assert_called_once_with(
        env, create_if_missing=False, index_name="documents"
    )
    handler.return_value.delete_from_index.assert_called_once_with(blob_url)


def test_layout_pdf_loads_layout_and_uses_general_index(mocker):
    from src.utilities.document_loading import layout
    from src.utilities.document_loading.strategies import LoadingStrategy
    from src.utilities.helpers.embedders.push_embedder import PushEmbedder

    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"
    recognizer = mocker.patch.object(layout, "AzureFormRecognizerClient").return_value
    recognizer.begin_analyze_document_from_url.return_value = [
        {"page_text": "example text", "offset": 0, "page_number": 0}
    ]
    documents = layout.LayoutDocumentLoading().load(blob_url)
    recognizer.begin_analyze_document_from_url.assert_called_once_with(
        blob_url, use_layout=True
    )

    embedder = PushEmbedder.__new__(PushEmbedder)
    embedder.env_helper = SimpleNamespace(
        AZURE_SEARCH_DOC_UPLOAD_BATCH_SIZE=100,
        AZURE_SEARCH_FIELDS_ID="id",
        AZURE_SEARCH_SOURCE_COLUMN="source",
        AZURE_SEARCH_TITLE_COLUMN="title",
        AZURE_SEARCH_CHUNK_COLUMN="chunk",
        AZURE_SEARCH_OFFSET_COLUMN="offset",
        AZURE_SEARCH_CONTENT_COLUMN="content",
        AZURE_SEARCH_CONTENT_VECTOR_COLUMN="content_vector",
        AZURE_SEARCH_FIELDS_METADATA="metadata",
    )
    embedder.document_loading = mocker.Mock()
    embedder.document_loading.load.return_value = documents
    embedder.document_chunking = mocker.Mock()
    embedder.document_chunking.chunk.return_value = documents
    embedder.llm_helper = mocker.Mock()
    embedder.llm_helper.generate_embeddings.return_value = [0.1]
    embedder.azure_search_helper = mocker.Mock()
    client = embedder.azure_search_helper.get_search_client.return_value
    client.upload_documents.return_value = [SimpleNamespace(succeeded=True)]
    config = SimpleNamespace(
        use_advanced_image_processing=False,
        loading=SimpleNamespace(loading_strategy=LoadingStrategy.LAYOUT),
        chunking=object(),
    )

    embedder._PushEmbedder__embed(blob_url, "pdf", config)

    embedder.azure_search_helper.get_search_client.assert_called_once_with()
    embedder.azure_search_helper.get_contract_search_client.assert_not_called()
    assert client.upload_documents.call_count == 1


@pytest.mark.parametrize("package", ["src.utilities", "utilities"])
def test_existing_search_client_uses_requested_index(package, mocker):
    module = importlib.import_module(f"{package}.helpers.azure_search_helper")
    helper = module.AzureSearchHelper.__new__(module.AzureSearchHelper)
    helper.env_helper = SimpleNamespace(AZURE_SEARCH_SERVICE="https://search.example")
    credential = object()
    helper._search_credential = mocker.Mock(return_value=credential)
    client = mocker.patch.object(module, "SearchClient")

    assert helper.get_existing_search_client("contracts") is client.return_value
    client.assert_called_once_with(
        endpoint="https://search.example", index_name="contracts", credential=credential
    )


@pytest.mark.parametrize("index_name", ["", " ", 42])
def test_push_handler_rejects_invalid_explicit_index(index_name):
    from src.utilities.search.azure_search_handler import AzureSearchHandler

    with pytest.raises(ValueError):
        AzureSearchHandler(object(), create_if_missing=False, index_name=index_name)


@pytest.mark.parametrize("create_if_missing", [True, False])
def test_push_search_handler_respects_index_creation_option(create_if_missing, mocker):
    from src.utilities.search import azure_search_handler

    helper = mocker.patch.object(azure_search_handler, "AzureSearchHelper").return_value
    mocker.patch.object(azure_search_handler, "LLMHelper")
    mocker.patch.object(azure_search_handler, "AzureComputerVisionClient")

    handler = azure_search_handler.AzureSearchHandler(
        object(), create_if_missing=create_if_missing
    )

    if create_if_missing:
        helper.get_search_client.assert_called_once_with()
        assert handler.search_client is helper.get_search_client.return_value
    else:
        helper.get_search_client.assert_not_called()
        assert handler.search_client is helper.search_client


def test_delete_from_missing_index_is_a_noop(mocker):
    from azure.core.exceptions import ResourceNotFoundError
    from src.utilities.search import azure_search_handler

    helper = mocker.patch.object(azure_search_handler, "AzureSearchHelper").return_value
    helper.search_index_client.get_index.side_effect = ResourceNotFoundError("missing")
    mocker.patch.object(azure_search_handler, "LLMHelper")
    mocker.patch.object(azure_search_handler, "AzureComputerVisionClient")
    env = SimpleNamespace(AZURE_SEARCH_INDEX="documents")
    handler = azure_search_handler.AzureSearchHandler(env, create_if_missing=False)

    handler.delete_from_index("https://example.blob.core.windows.net/documents/a.pdf")

    helper.search_index_client.get_index.assert_called_once_with("documents")
    helper.get_search_client.assert_not_called()
    helper.search_client.search.assert_not_called()


def test_delete_from_index_propagates_access_failure(mocker):
    from azure.core.exceptions import HttpResponseError
    from src.utilities.search import azure_search_handler

    helper = mocker.patch.object(azure_search_handler, "AzureSearchHelper").return_value
    helper.search_index_client.get_index.side_effect = HttpResponseError("denied")
    mocker.patch.object(azure_search_handler, "LLMHelper")
    mocker.patch.object(azure_search_handler, "AzureComputerVisionClient")
    env = SimpleNamespace(AZURE_SEARCH_INDEX="documents")
    handler = azure_search_handler.AzureSearchHandler(env, create_if_missing=False)

    with pytest.raises(HttpResponseError):
        handler.delete_from_index(
            "https://example.blob.core.windows.net/documents/a.pdf"
        )

    helper.search_client.search.assert_not_called()


def test_delete_event_uses_existing_index_in_functions_package(mocker):
    from azure.core.exceptions import ResourceNotFoundError
    from src.functions import batch_push_results
    from utilities.search import azure_search_handler

    helper = mocker.patch.object(azure_search_handler, "AzureSearchHelper").return_value
    helper.search_index_client.get_index.side_effect = ResourceNotFoundError("missing")
    mocker.patch.object(azure_search_handler, "LLMHelper")
    mocker.patch.object(azure_search_handler, "AzureComputerVisionClient")
    env = SimpleNamespace(
        AZURE_STORAGE_ACCOUNT_ENDPOINT="https://example.blob.core.windows.net/",
        AZURE_BLOB_CONTAINER_NAME="documents",
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="contracts",
        AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION=False,
    )
    mocker.patch.object(batch_push_results, "EnvHelper", return_value=env)

    batch_push_results._process_document_deleted_event(
        {"data": {"url": "https://example.blob.core.windows.net/documents/a.pdf"}}
    )

    assert helper.search_index_client.get_index.call_args_list == [
        mocker.call("documents"),
        mocker.call("contracts"),
    ]
    assert helper.get_existing_search_client.call_args_list == [
        mocker.call("documents"),
        mocker.call("contracts"),
    ]
    helper.get_search_client.assert_not_called()
    helper.get_existing_search_client.return_value.search.assert_not_called()


@pytest.mark.parametrize("populated_index", ["documents", "contracts"])
def test_delete_event_removes_matching_index_chunks(populated_index, mocker):
    from src.functions import batch_push_results
    from utilities.search import azure_search_handler

    helper = mocker.patch.object(azure_search_handler, "AzureSearchHelper").return_value
    mocker.patch.object(azure_search_handler, "LLMHelper")
    mocker.patch.object(azure_search_handler, "AzureComputerVisionClient")
    clients = {"documents": mocker.Mock(), "contracts": mocker.Mock()}
    helper.get_existing_search_client.side_effect = clients.__getitem__
    client = clients[populated_index]
    general_results = mocker.MagicMock()
    general_results.get_count.return_value = 0
    for candidate in clients.values():
        candidate.search.return_value = general_results
    results = mocker.MagicMock()
    results.get_count.return_value = 2
    results.__iter__.return_value = iter(
        [
            {"id": "first", "title": "example.pdf"},
            {"id": "second", "title": "example.pdf"},
        ]
    )
    client.search.return_value = results
    client.delete_documents.return_value = [
        SimpleNamespace(succeeded=True),
        SimpleNamespace(succeeded=True),
    ]
    env = SimpleNamespace(
        AZURE_STORAGE_ACCOUNT_ENDPOINT="https://example.blob.core.windows.net/",
        AZURE_BLOB_CONTAINER_NAME="documents",
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="contracts",
    )
    mocker.patch.object(batch_push_results, "EnvHelper", return_value=env)
    blob_url = "https://example.blob.core.windows.net/documents/example.pdf"

    batch_push_results._process_document_deleted_event({"data": {"url": blob_url}})

    assert helper.get_existing_search_client.call_args_list == [
        mocker.call("documents"),
        mocker.call("contracts"),
    ]
    assert helper.search_index_client.get_index.call_args_list == [
        mocker.call("documents"),
        mocker.call("contracts"),
    ]
    assert client.search.call_args.kwargs["filter"] == (
        f"source eq '{blob_url}_SAS_TOKEN_PLACEHOLDER_'"
    )
    client.delete_documents.assert_called_once_with([{"id": "first"}, {"id": "second"}])
    other_index = "contracts" if populated_index == "documents" else "documents"
    clients[other_index].delete_documents.assert_not_called()


@pytest.mark.parametrize("failed_index", ["documents", "contracts"])
def test_delete_event_propagates_index_delete_failure(failed_index, mocker):
    from src.functions import batch_push_results
    from utilities.search import azure_search_handler

    helper = mocker.patch.object(azure_search_handler, "AzureSearchHelper").return_value
    mocker.patch.object(azure_search_handler, "LLMHelper")
    mocker.patch.object(azure_search_handler, "AzureComputerVisionClient")
    clients = {"documents": mocker.Mock(), "contracts": mocker.Mock()}
    helper.get_existing_search_client.side_effect = clients.__getitem__
    client = clients[failed_index]
    empty_results = mocker.MagicMock()
    empty_results.get_count.return_value = 0
    for candidate in clients.values():
        candidate.search.return_value = empty_results
    results = mocker.MagicMock()
    results.get_count.return_value = 1
    results.__iter__.return_value = iter([{"id": "first", "title": "example.pdf"}])
    client.search.return_value = results
    client.delete_documents.return_value = [SimpleNamespace(succeeded=False)]
    env = SimpleNamespace(
        AZURE_STORAGE_ACCOUNT_ENDPOINT="https://example.blob.core.windows.net/",
        AZURE_BLOB_CONTAINER_NAME="documents",
        AZURE_SEARCH_INDEX="documents",
        AZURE_SEARCH_CONTRACT_INDEX="contracts",
    )
    mocker.patch.object(batch_push_results, "EnvHelper", return_value=env)

    with pytest.raises(RuntimeError):
        batch_push_results._process_document_deleted_event(
            {
                "data": {
                    "url": "https://example.blob.core.windows.net/documents/example.pdf"
                }
            }
        )


def test_blob_deleted_queue_message_dispatches(mocker):
    import json

    from src.functions import batch_push_results

    delete = mocker.patch.object(batch_push_results, "_process_document_deleted_event")
    message = {
        "eventType": "Microsoft.Storage.BlobDeleted",
        "data": {"url": "https://example.blob.core.windows.net/documents/example.pdf"},
    }
    queue_message = SimpleNamespace(
        get_body=lambda: json.dumps(message).encode("utf-8")
    )

    batch_push_results.batch_push_results(queue_message)

    delete.assert_called_once_with(message)


# ---------------------------------------------------------------------------
# function_app
# ---------------------------------------------------------------------------


def test_function_app_imports_without_side_effects():
    module = importlib.import_module("src.functions.function_app")
    assert hasattr(module, "app"), "function_app must expose `app`"
    # Re-importing must be a no-op.
    importlib.reload(module)
    assert hasattr(module, "app")


def _find_function(functions, name: str):
    matches = [f for f in functions if f.get_function_name() == name]
    assert len(matches) == 1, (
        f"expected exactly one function named {name!r}, "
        f"got {[f.get_function_name() for f in functions]}"
    )
    return matches[0]


def _trigger_dict(function) -> dict:
    for binding in function.get_bindings():
        binding_type = str(binding.type).lower()
        if "trigger" in binding_type:
            return binding.get_dict_repr()
    pytest.fail(f"no trigger binding found for {function.get_function_name()!r}")


def test_function_app_registers_batch_push_results_queue_trigger(registered_functions):
    fn = _find_function(registered_functions, "batch_push_results")
    trigger = _trigger_dict(fn)

    assert str(trigger.get("type", "")).lower() == "queuetrigger"
    assert trigger.get("queueName") == "doc-processing"
    assert trigger.get("connection") == "AzureWebJobsStorage"


def test_function_app_registers_batch_start_processing_http_route(registered_functions):
    fn = _find_function(registered_functions, "batch_start_processing")
    trigger = _trigger_dict(fn)

    assert str(trigger.get("type", "")).lower() == "httptrigger"
    assert trigger.get("route") == "BatchStartProcessing"


def test_function_app_registers_add_url_embeddings_http_route(registered_functions):
    fn = _find_function(registered_functions, "add_url_embeddings")
    trigger = _trigger_dict(fn)

    assert str(trigger.get("type", "")).lower() == "httptrigger"
    assert trigger.get("route") == "AddURLEmbeddings"


# ---------------------------------------------------------------------------
# EnvHelper -- spec-0002 full port
# ---------------------------------------------------------------------------


REQUIRED_FIELDS = {
    "DOCUMENT_PROCESSING_QUEUE_NAME",
    "AZURE_BLOB_CONTAINER_NAME",
    "AZURE_BLOB_ACCOUNT_NAME",
    "AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION",
    "MANAGED_IDENTITY_CLIENT_ID",
    # Spec-0002 added fields used by the ported helpers:
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_EMBEDDING_MODEL",
    "AZURE_SEARCH_SERVICE",
    "AZURE_SEARCH_INDEX",
    "AZURE_FORM_RECOGNIZER_ENDPOINT",
}


def test_env_helper_exposes_required_fields(monkeypatch):
    # Pin DATABASE_TYPE so the EnvHelper takes the supported (CosmosDB-shaped)
    # branch and is independent of any host-environment leakage.
    monkeypatch.setenv("DATABASE_TYPE", "CosmosDB")

    from src.utilities.helpers import env_helper as env_helper_module

    env_helper_module.EnvHelper.clear_instance()
    helper = env_helper_module.EnvHelper()

    for field in REQUIRED_FIELDS:
        # Must resolve without raising.
        getattr(helper, field)

    assert isinstance(helper.is_auth_type_keys(), bool)


def test_env_helper_default_queue_name(monkeypatch):
    monkeypatch.delenv("DOCUMENT_PROCESSING_QUEUE_NAME", raising=False)
    monkeypatch.setenv("DATABASE_TYPE", "CosmosDB")

    from src.utilities.helpers import env_helper as env_helper_module

    env_helper_module.EnvHelper.clear_instance()
    helper = env_helper_module.EnvHelper()

    assert helper.DOCUMENT_PROCESSING_QUEUE_NAME == "doc-processing"


def test_env_helper_rejects_unsupported_database_type(monkeypatch):
    """DEC-002: PostgreSQL is not a supported DATABASE_TYPE for this product."""
    monkeypatch.setenv("DATABASE_TYPE", "PostgreSQL")

    from src.utilities.helpers import env_helper as env_helper_module

    env_helper_module.EnvHelper.clear_instance()

    with pytest.raises(ValueError, match="DEC-002"):
        env_helper_module.EnvHelper()


# ---------------------------------------------------------------------------
# Excluded-surface guardrails (spec-0002 trim verification)
# ---------------------------------------------------------------------------


def test_postgres_paths_are_not_importable():
    """DEC-002: PostgreSQL embedder/search handler must not ship."""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("src.utilities.helpers.embedders.postgres_embedder")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("src.utilities.search.postgres_search_handler")


def test_chat_orchestrator_full_surface_is_not_importable():
    """DEC-001: only the inert OrchestrationSettings/Strategy stubs are ported."""
    from src.utilities.orchestrator import (  # noqa: F401
        OrchestrationSettings,
        OrchestrationStrategy,
    )

    for excluded in (
        "src.utilities.orchestrator.lang_chain_agent",
        "src.utilities.orchestrator.open_ai_functions",
        "src.utilities.orchestrator.prompt_flow",
        "src.utilities.orchestrator.semantic_kernel",
        "src.utilities.orchestrator.orchestrator_base",
        "src.utilities.orchestrator.strategies",
        "src.utilities.chat_history.cosmosdb",
        "src.utilities.parser.output_parser_tool",
        "src.utilities.plugins.chat_plugin",
        "src.utilities.tools.content_safety_checker",
        "src.utilities.helpers.orchestrator_helper",
        "src.utilities.helpers.prompt_utils",
    ):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(excluded)


def test_image_processing_client_is_stub_only():
    """DEC: image vectorization is deferred to Phase 4."""
    from src.utilities.helpers.azure_computer_vision_client import (
        AzureComputerVisionClient,
    )

    client = AzureComputerVisionClient(env_helper=None)
    with pytest.raises(NotImplementedError, match="image"):
        client.vectorize_text("anything")
    with pytest.raises(NotImplementedError, match="image"):
        client.vectorize_image("https://example.com/x.png")


def test_llm_helper_chat_completion_raises_not_implemented(monkeypatch):
    """DEC-001: chat completion paths are excluded; they fail loudly."""
    monkeypatch.setenv("DATABASE_TYPE", "CosmosDB")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example-aoai.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")

    from src.utilities.helpers import env_helper as env_helper_module

    env_helper_module.EnvHelper.clear_instance()

    from src.utilities.helpers.llm_helper import LLMHelper

    helper = LLMHelper()
    with pytest.raises(NotImplementedError, match="Chat completion"):
        helper.get_chat_completion(messages=[{"role": "user", "content": "hi"}])
