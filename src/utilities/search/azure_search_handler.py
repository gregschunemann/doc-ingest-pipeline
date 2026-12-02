import logging
from typing import List
from urllib.parse import urlparse, urlsplit

from .search_handler_base import SearchHandlerBase
from ..helpers.llm_helper import LLMHelper
from ..helpers.azure_computer_vision_client import AzureComputerVisionClient
from ..helpers.azure_search_helper import AzureSearchHelper
from ..common.source_document import SourceDocument
import json
from azure.core.exceptions import ResourceNotFoundError
from azure.search.documents.models import VectorizedQuery
import tiktoken

logger = logging.getLogger(__name__)


class AzureSearchHandler(SearchHandlerBase):
    _ENCODER_NAME = "cl100k_base"

    def __init__(self, env_helper, create_if_missing: bool = True, index_name=None):
        if index_name is not None and (
            not isinstance(index_name, str) or not index_name.strip()
        ):
            raise ValueError("An explicit index name must be a non-empty string")
        if index_name is not None and create_if_missing:
            raise ValueError("An explicit index requires an existing-index client")
        self.create_if_missing = create_if_missing
        self.index_name = index_name
        super().__init__(env_helper)
        self.llm_helper = LLMHelper()
        self.azure_computer_vision_client = AzureComputerVisionClient(env_helper)

    def create_search_client(self):
        helper = AzureSearchHelper()
        if self.create_if_missing:
            return helper.get_search_client()
        self.search_index_client = helper.search_index_client
        if self.index_name is not None:
            return helper.get_existing_search_client(self.index_name)
        return helper.search_client

    def perform_search(self, filename):
        return self.search_client.search(
            "*", select="title, content, metadata", filter=f"title eq '{filename}'"
        )

    def process_results(self, results):
        logger.info("Processing search results")
        if results is None:
            logger.warning("No results found")
            return []
        data = [
            # Note that images uploaded with advanced image processing do not have a chunk ID
            [json.loads(result["metadata"]).get("chunk", i), result["content"]]
            for i, result in enumerate(results)
        ]
        logger.info("Processed results")
        return data

    def get_files(self):
        return self.search_client.search(
            "*", select="id, title", include_total_count=True
        )

    def output_results(self, results):
        files = {}
        for result in results:
            id = result["id"]
            filename = result["title"]
            if filename in files:
                files[filename].append(id)
            else:
                files[filename] = [id]

        return files

    def delete_files(self, files):
        ids_to_delete = []
        files_to_delete = []

        for filename, ids in files.items():
            files_to_delete.append(filename)
            ids_to_delete += [{"id": id} for id in ids]
        self._delete_documents(ids_to_delete)

        return ", ".join(files_to_delete)

    def delete_generation_from_index(self, blob_url: str, generation: str) -> None:
        """Delete matching Push chunks; this does not fence concurrent writers."""
        if not isinstance(generation, str) or not generation.strip():
            raise ValueError("Generation must be a non-empty string")
        if not isinstance(blob_url, str) or self.create_if_missing:
            raise ValueError("Generation deletion requires an existing-index client")

        endpoint = urlparse(self.env_helper.AZURE_STORAGE_ACCOUNT_ENDPOINT)
        blob = urlparse(blob_url)
        container = self.env_helper.AZURE_BLOB_CONTAINER_NAME
        prefix = f"{endpoint.path.rstrip('/')}/{container}/"
        if (
            not endpoint.scheme
            or not endpoint.netloc
            or not container
            or blob.scheme != endpoint.scheme
            or blob.netloc != endpoint.netloc
            or blob.query
            or blob.fragment
            or not blob.path.startswith(prefix)
            or len(blob.path) <= len(prefix)
        ):
            raise ValueError("Invalid blob deletion URL")

        try:
            index = self.search_index_client.get_index(
                self.env_helper.AZURE_SEARCH_INDEX
            )
        except ResourceNotFoundError:
            return
        fields = {field.name: field for field in index.fields}
        if not (
            "id" in fields
            and fields["id"].type == "Edm.String"
            and fields["id"].key is True
            and "source" in fields
            and fields["source"].type == "Edm.String"
            and fields["source"].filterable is True
            and "chunk" in fields
            and fields["chunk"].type == "Edm.Int32"
            and "source_generation" in fields
            and fields["source_generation"].type == "Edm.String"
            and fields["source_generation"].filterable is True
        ):
            raise ValueError("Index lacks the required generation deletion schema")

        suffix = (
            "_SAS_TOKEN_PLACEHOLDER_"
            if blob.netloc.endswith(".blob.core.windows.net")
            else ""
        )
        source = f"{blob_url}{suffix}"
        escaped_source = source.replace("'", "''")
        escaped_generation = generation.replace("'", "''")
        results = list(
            self.search_client.search(
                "*",
                select="id,source,source_generation,chunk",
                filter=(
                    f"source eq '{escaped_source}' and "
                    f"source_generation eq '{escaped_generation}'"
                ),
            )
        )
        if any(
            not isinstance(result.get("id"), str)
            or not result["id"]
            or result.get("source") != source
            or result.get("source_generation") != generation
            for result in results
        ):
            raise ValueError("Search returned inconsistent generation records")
        for result in results:
            expected_id = SourceDocument.from_metadata(
                content="",
                metadata={},
                document_url=blob_url,
                idx=result.get("chunk"),
                generation=generation,
            ).id
            if result["id"] != expected_id:
                raise ValueError("Search returned a non-generation-scoped chunk ID")
        self._delete_documents([{"id": result["id"]} for result in results])

    def search_by_blob_url(self, blob_url):
        if "%" in urlsplit(blob_url).path:
            raise ValueError("Cannot safely delete a percent-encoded blob URL")
        if not self.create_if_missing:
            try:
                self.search_index_client.get_index(
                    self.index_name or self.env_helper.AZURE_SEARCH_INDEX
                )
            except ResourceNotFoundError:
                return None
        escaped_source = blob_url.replace("'", "''")
        return self.search_client.search(
            "*",
            select="id, title",
            include_total_count=True,
            filter=f"source eq '{escaped_source}_SAS_TOKEN_PLACEHOLDER_'",
        )

    def query_search(self, question) -> List[SourceDocument]:
        logger.info(f"Performing query search for question: {question}")
        encoding = tiktoken.get_encoding(self._ENCODER_NAME)
        tokenised_question = encoding.encode(question)

        if self.env_helper.USE_ADVANCED_IMAGE_PROCESSING:
            logger.info("Using advanced image processing for vectorization")
            vectorized_question = self.azure_computer_vision_client.vectorize_text(
                question
            )
        else:
            logger.info("Skipping advanced image processing")
            vectorized_question = None

        if self.env_helper.AZURE_SEARCH_USE_SEMANTIC_SEARCH:
            logger.info("Performing semantic search")
            results = self._semantic_search(
                question, tokenised_question, vectorized_question
            )
        else:
            logger.info("Performing hybrid search")
            results = self._hybrid_search(
                question, tokenised_question, vectorized_question
            )

        logger.info("Converting search results to SourceDocument list")
        return self._convert_to_source_documents(results)

    def _semantic_search(
        self,
        question: str,
        tokenised_question: list[int],
        vectorized_question: list[float] | None,
    ):
        return self.search_client.search(
            search_text=question,
            vector_queries=[
                VectorizedQuery(
                    vector=self.llm_helper.generate_embeddings(tokenised_question),
                    k_nearest_neighbors=self.env_helper.AZURE_SEARCH_TOP_K,
                    fields=self._VECTOR_FIELD,
                ),
                *(
                    [
                        VectorizedQuery(
                            vector=vectorized_question,
                            k_nearest_neighbors=self.env_helper.AZURE_SEARCH_TOP_K,
                            fields=self._IMAGE_VECTOR_FIELD,
                        )
                    ]
                    if vectorized_question is not None
                    else []
                ),
            ],
            filter=self.env_helper.AZURE_SEARCH_FILTER,
            query_type="semantic",
            semantic_configuration_name=self.env_helper.AZURE_SEARCH_SEMANTIC_SEARCH_CONFIG,
            query_caption="extractive",
            query_answer="extractive",
            top=self.env_helper.AZURE_SEARCH_TOP_K,
        )

    def _hybrid_search(
        self,
        question: str,
        tokenised_question: list[int],
        vectorized_question: list[float] | None,
    ):
        return self.search_client.search(
            search_text=question,
            vector_queries=[
                VectorizedQuery(
                    vector=self.llm_helper.generate_embeddings(tokenised_question),
                    k_nearest_neighbors=self.env_helper.AZURE_SEARCH_TOP_K,
                    filter=self.env_helper.AZURE_SEARCH_FILTER,
                    fields=self._VECTOR_FIELD,
                ),
                *(
                    [
                        VectorizedQuery(
                            vector=vectorized_question,
                            k_nearest_neighbors=self.env_helper.AZURE_SEARCH_TOP_K,
                            fields=self._IMAGE_VECTOR_FIELD,
                        )
                    ]
                    if vectorized_question is not None
                    else []
                ),
            ],
            query_type="simple",  # this is the default value
            filter=self.env_helper.AZURE_SEARCH_FILTER,
            top=self.env_helper.AZURE_SEARCH_TOP_K,
        )

    def _convert_to_source_documents(self, search_results) -> List[SourceDocument]:
        source_documents = []
        for source in search_results:
            source_documents.append(
                SourceDocument(
                    id=source.get("id"),
                    content=source.get("content"),
                    title=source.get("title"),
                    source=source.get("source"),
                    chunk=source.get("chunk"),
                    offset=source.get("offset"),
                    page_number=source.get("page_number"),
                )
            )
        return source_documents
