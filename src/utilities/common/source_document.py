from typing import Optional, Type
import hashlib
import json
from urllib.parse import urlparse, quote
from ..helpers.azure_blob_storage_client import AzureBlobStorageClient


class SourceDocument:
    def __init__(
        self,
        content: str,
        source: str,
        id: Optional[str] = None,
        title: Optional[str] = None,
        chunk: Optional[int] = None,
        offset: Optional[int] = None,
        page_number: Optional[int] = None,
        chunk_id: Optional[str] = None,
        contract_metadata: Optional[dict] = None,
        source_generation: Optional[str] = None,
    ):
        self.id = id
        self.content = content
        self.source = source
        self.title = title
        self.chunk = chunk
        self.offset = offset
        self.page_number = page_number
        self.chunk_id = chunk_id
        self.source_generation = source_generation
        # Document-level contract entities (parties, dates, clauses, etc.) extracted
        # by the prebuilt-contract model. None for non-contract documents.
        self.contract_metadata = contract_metadata

    def __str__(self):
        return f"SourceDocument(id={self.id}, title={self.title}, source={self.source}, chunk={self.chunk}, offset={self.offset}, page_number={self.page_number}, chunk_id={self.chunk_id})"

    def __eq__(self, other):
        if isinstance(self, other.__class__):
            return (
                self.id == other.id
                and self.content == other.content
                and self.source == other.source
                and self.title == other.title
                and self.chunk == other.chunk
                and self.offset == other.offset
                and self.page_number == other.page_number
                and self.chunk_id == other.chunk_id
                and self.source_generation == other.source_generation
            )
        return False

    def to_json(self):
        return json.dumps(self, cls=SourceDocumentEncoder)

    @classmethod
    def from_json(cls, json_string):
        return json.loads(json_string, cls=SourceDocumentDecoder)

    @classmethod
    def from_dict(cls, dict_obj):
        return cls(
            id=dict_obj["id"],
            content=dict_obj["content"],
            source=dict_obj["source"],
            title=dict_obj["title"],
            chunk=dict_obj["chunk"],
            offset=dict_obj["offset"],
            page_number=dict_obj["page_number"],
            chunk_id=dict_obj["chunk_id"],
            source_generation=dict_obj.get("source_generation"),
        )

    @classmethod
    def from_metadata(
        cls: Type["SourceDocument"],
        content: str,
        metadata: dict,
        document_url: Optional[str],
        idx: Optional[int],
        generation: Optional[str] = None,
    ) -> "SourceDocument":
        """Optionally scope the ID by generation and a document-wide chunk index.

        Generation-scoped IDs do not fence stale writes or validate blob versions.
        """
        if generation is not None and not isinstance(document_url, str):
            raise ValueError("Generation-scoped chunks require an absolute URL")
        parsed_url = urlparse(document_url)
        if generation is not None and (
            parsed_url.scheme not in ("http", "https")
            or not parsed_url.netloc
            or parsed_url.username is not None
            or parsed_url.password is not None
            or not parsed_url.path
            or parsed_url.path == "/"
        ):
            raise ValueError("Generation-scoped chunks require an absolute URL")
        file_url = parsed_url.scheme + "://" + parsed_url.netloc + parsed_url.path
        filename = parsed_url.path
        if generation is None:
            hash_key = hashlib.sha1(f"{file_url}_{idx}".encode("utf-8")).hexdigest()
        else:
            if not isinstance(generation, str) or not generation.strip():
                raise ValueError("Generation must be a non-empty string")
            if "id" in metadata:
                raise ValueError("An explicit ID cannot be combined with a generation")
            if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
                raise ValueError(
                    "Generation-scoped chunks require a non-negative index"
                )
            if "chunk" in metadata and (
                type(metadata["chunk"]) is not int or metadata["chunk"] != idx
            ):
                raise ValueError("Chunk metadata must match the generation index")
            identity = json.dumps(
                [file_url, generation, idx], ensure_ascii=True, separators=(",", ":")
            )
            hash_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        hash_key = f"doc_{hash_key}"
        sas_placeholder = (
            "_SAS_TOKEN_PLACEHOLDER_"
            if parsed_url.netloc
            and parsed_url.netloc.endswith(".blob.core.windows.net")
            else ""
        )
        expected_source = f"{file_url}{sas_placeholder}"
        if (
            generation is not None
            and "source" in metadata
            and metadata["source"] != expected_source
        ):
            raise ValueError("Source metadata must match the generation source")
        return cls(
            id=metadata.get("id", hash_key),
            content=content,
            source=metadata.get("source", expected_source),
            title=metadata.get("title", filename),
            chunk=metadata.get("chunk", idx),
            offset=metadata.get("offset"),
            page_number=metadata.get("page_number"),
            chunk_id=metadata.get("chunk_id"),
            source_generation=generation,
        )

    def get_filename(self, include_path=False):
        filename = self.source.replace("_SAS_TOKEN_PLACEHOLDER_", "").replace(
            "http://", ""
        )
        if include_path:
            filename = filename.split("/")[-1]
        else:
            filename = filename.split("/")[-1].split(".")[0]
        return filename

    def get_markdown_url(self):
        url = quote(self.source, safe=":/")
        if "_SAS_TOKEN_PLACEHOLDER_" in url:
            blob_client = AzureBlobStorageClient()
            container_sas = blob_client.get_container_sas()
            url = url.replace("_SAS_TOKEN_PLACEHOLDER_", container_sas)
        return f"[{self.title}]({url})"


class SourceDocumentEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, SourceDocument):
            data = {
                "id": obj.id,
                "content": obj.content,
                "source": obj.source,
                "title": obj.title,
                "chunk": obj.chunk,
                "offset": obj.offset,
                "page_number": obj.page_number,
                "chunk_id": obj.chunk_id,
            }
            if obj.source_generation is not None:
                data["source_generation"] = obj.source_generation
            return data
        return super().default(obj)


class SourceDocumentDecoder(json.JSONDecoder):
    def decode(self, s, **kwargs):
        obj = super().decode(s, **kwargs)
        return SourceDocument(
            id=obj["id"],
            content=obj["content"],
            source=obj["source"],
            title=obj["title"],
            chunk=obj["chunk"],
            offset=obj["offset"],
            page_number=obj["page_number"],
            chunk_id=obj["chunk_id"],
            source_generation=obj.get("source_generation"),
        )
