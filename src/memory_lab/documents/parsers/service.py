from memory_lab.core.contracts import DocumentParser
from memory_lab.core.models import Document, ParsedDocument
from memory_lab.documents.parsers.adapters import DoclingParser, TextParser
from memory_lab.documents.parsers.apple import AppleParser
from memory_lab.drive import video
from memory_lab.providers.swift_ml import SwiftMLClient
from memory_lab.storage.filesystem.store import FileStore


class ParsingService:
    def __init__(
        self,
        store: FileStore,
        parsers: dict[str, DocumentParser] | None = None,
        *,
        swift_ml: SwiftMLClient | None = None,
    ):
        self.store = store
        self.parsers = parsers if parsers is not None else {
            "text": TextParser(), "docling": DoclingParser(), "apple": AppleParser(swift_ml or SwiftMLClient("")),
        }

    def version(self, name: str) -> str:
        return self.parsers[name].version

    def parse(self, document: Document, parser_name: str, prefix: str) -> ParsedDocument:
        key = f"{prefix}/parsed_blocks.json"
        if self.store.path(key).exists():
            return ParsedDocument.model_validate(self.store.get(key))
        # A video was read by its own job; processing it takes what that job kept.
        result = video.parsed(self.store, document) or self.parsers[parser_name].parse(
            self.store.raw_path(document)
        )
        self.store.put(f"{prefix}/parsed.json", result.artifact)
        self.store.put(key, result.model_dump())
        return result
