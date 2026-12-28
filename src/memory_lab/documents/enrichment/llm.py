"""Extract entities and typed relations with a chat model."""

from memory_lab.core.models import Entity, Relation
from memory_lab.providers.og import OGClient


class LLMGraphExtractor:
    def __init__(self, client: OGClient, model: str):
        self.client = client
        self.model = model

    def extract(self, text: str) -> tuple[list[Entity], list[Relation]]:
        """Only facts stated in ``text``. Raises OGProviderError on any unusable answer."""
        raise NotImplementedError
