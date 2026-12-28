"""Clean rule-based entities and relations with the provider's Decisions model."""

from memory_lab.core.models import Entity, Relation


class DecisionRefiner:
    def __init__(self, backend):  # memory_lab.memory.classifier.DecisionBackend
        self.backend = backend

    def refine(
        self, text: str, entities: list[Entity], relations: list[Relation]
    ) -> tuple[list[Entity], list[Relation]]:
        """Drop noise, correct types, replace co-occurrence with a real predicate. Raises OGProviderError."""
        raise NotImplementedError
