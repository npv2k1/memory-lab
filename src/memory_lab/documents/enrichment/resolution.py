"""Merge different spellings of one entity ("Postgres" and "PostgreSQL") into one node."""

from memory_lab.core.models import Entity, Relation


def canonical_name(name: str) -> str:
    """The normalized id every spelling of an entity maps to."""
    raise NotImplementedError


def resolve(entities: list[Entity], relations: list[Relation]) -> tuple[list[Entity], list[Relation]]:
    """Merge duplicate entities and point relations at the merged ids."""
    raise NotImplementedError
