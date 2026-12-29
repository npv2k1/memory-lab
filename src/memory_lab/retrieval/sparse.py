from collections import Counter
import math
from memory_lab.core.models import Chunk, Evidence
from memory_lab.drive import access as drive_access
from memory_lab.documents.enrichment.extractor import tokenize
from memory_lab.storage.filesystem.store import FileStore


class BM25Scorer:
    """Pure-Python Okapi BM25 scorer over arbitrary (id, text) pairs."""

    def __init__(self, *, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b

    def score(self, query: str, documents: list[tuple[str, str]], limit: int = 10) -> list[tuple[str, float]]:
        query_terms = list(dict.fromkeys(tokenize(query)))
        if not query_terms or not documents:
            return []

        tokenized_docs: list[tuple[str, Counter[str], int]] = []
        doc_freq: Counter[str] = Counter()
        total_len = 0

        for doc_id, text in documents:
            tokens = tokenize(text)
            counts = Counter(tokens)
            length = len(tokens)
            total_len += length
            tokenized_docs.append((doc_id, counts, length))
            for term in counts:
                doc_freq[term] += 1

        n_docs = len(tokenized_docs)
        avgdl = total_len / n_docs if n_docs else 1.0
        if avgdl == 0:
            avgdl = 1.0

        scored: list[tuple[str, float]] = []
        for doc_id, counts, length in tokenized_docs:
            score = 0.0
            for term in query_terms:
                tf = counts.get(term, 0)
                if tf == 0:
                    continue
                df = doc_freq[term]
                idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
                denom = tf + self.k1 * (1.0 - self.b + self.b * (length / avgdl))
                score += idf * ((tf * (self.k1 + 1.0)) / denom)
            if score > 0.0:
                scored.append((doc_id, score))

        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:limit]


def _matches(payload: dict, field: str, value: str | list[str]) -> bool:
    """Same rules as the Qdrant filter: a list matches any of its values, on either side; chunks without a
    bank are in ``default``."""
    actual = payload.get(field, "default" if field == "bank_id" else None)
    if isinstance(value, list | set):
        return any(one in value for one in actual) if isinstance(actual, list) else actual in value
    return value in actual if isinstance(actual, list) else actual == value


def _as_sets(filters: dict | None) -> dict:
    """Lists of accepted values as sets, made once per request: a filtered search can name many documents."""
    return {field: set(value) if isinstance(value, list) else value for field, value in (filters or {}).items()}


def _selected(payload: dict, filters: dict) -> bool:
    """For changes and deletes: each field equals the value, or one of them when a list is given."""
    return all(
        payload.get(field) in value if isinstance(value, set) else payload.get(field) == value
        for field, value in filters.items()
    )


def _searchable(payload: dict, filters: dict[str, str] | None, excluded: frozenset[str]) -> bool:
    # ``excluded`` is left out before scoring: BM25 statistics must not hint at a hidden document.
    if payload.get("doc_status") == "trashed" or payload.get("document_id") in excluded:
        return False
    return all(_matches(payload, field, value) for field, value in (filters or {}).items() if value)


class BM25Index:
    """Filesystem-backed BM25 sparse index for document chunks."""

    def __init__(self, store: FileStore, *, k1: float = 1.5, b: float = 0.75):
        self.store = store
        self.scorer = BM25Scorer(k1=k1, b=b)

    def _key(self, namespace: str) -> str:
        return f"indexes/bm25/{namespace}.json"

    def _load(self, namespace: str) -> dict[str, dict]:
        key = self._key(namespace)
        if not self.store.path(key).exists():
            return {}
        return self.store.get(key)

    def upsert(self, chunks: list[Chunk], namespace: str) -> None:
        if not chunks:
            return
        with self.store.lock(f"bm25_{namespace}"):
            entries = self._load(namespace)
            for chunk in chunks:
                entries[chunk.id] = chunk.model_dump()
            self.store.put(self._key(namespace), entries)

    def get(self, chunk_id: str, namespace: str) -> Chunk | None:
        return next(iter(self.get_many([chunk_id], namespace)), None)

    def get_many(self, chunk_ids: list[str], namespace: str, filters: dict[str, str] | None = None) -> list[Chunk]:
        """The indexed chunks among ``chunk_ids`` that match ``filters``, in the given order."""
        entries = self._load(namespace)
        excluded = drive_access.current(self.store).excluded
        filters = _as_sets(filters)
        found = (entries[chunk_id] for chunk_id in chunk_ids if chunk_id in entries)
        return [Chunk.model_validate(p) for p in found if _searchable(p, filters, excluded)]

    def search(
        self, query: str, limit: int, namespace: str, filters: dict[str, str] | None = None
    ) -> list[Evidence]:
        entries = self._load(namespace)
        if not entries:
            return []

        excluded = drive_access.current(self.store).excluded
        filters = _as_sets(filters)
        filtered_chunks: dict[str, Chunk] = {}
        for chunk_id, payload in entries.items():
            if not _searchable(payload, filters, excluded):
                continue
            filtered_chunks[chunk_id] = Chunk.model_validate(payload)

        if not filtered_chunks:
            return []

        ranked = self.scorer.score(
            query,
            [(cid, chunk.text) for cid, chunk in filtered_chunks.items()],
            limit=limit,
        )
        results: list[Evidence] = []
        for chunk_id, score in ranked:
            chunk = filtered_chunks[chunk_id]
            results.append(
                Evidence(
                    chunk=chunk,
                    score=round(score, 6),
                    source_url=chunk.source_url,
                    score_breakdown={"sparse_bm25": round(score, 6)},
                )
            )
        return results

    def set_payload(self, payload: dict, filters: dict[str, str], namespace: str) -> None:
        with self.store.lock(f"bm25_{namespace}"):
            entries = self._load(namespace)
            wanted = {k: set(v) if isinstance(v, list) else v for k, v in filters.items()}
            matching = [e for e in entries.values() if _selected(e, wanted)]
            for entry in matching:
                entry.update(payload)
            if matching:
                self.store.put(self._key(namespace), entries)

    def delete_by_filter(self, filters: dict[str, str], namespace: str) -> int:
        active = {k: v for k, v in filters.items() if v}
        if not active:
            return 0
        with self.store.lock(f"bm25_{namespace}"):
            entries = self._load(namespace)
            if not entries:
                return 0
            kept: dict[str, dict] = {}
            removed = 0
            wanted = {k: set(v) if isinstance(v, list) else v for k, v in active.items()}
            for chunk_id, payload in entries.items():
                if _selected(payload, wanted):
                    removed += 1
                else:
                    kept[chunk_id] = payload
            if removed > 0:
                self.store.put(self._key(namespace), kept)
            return removed
