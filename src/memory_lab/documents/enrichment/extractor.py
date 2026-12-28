from collections import Counter
from datetime import datetime, timedelta, timezone
import re
import unicodedata
from memory_lab.core.models import (
    Chunk,
    EnrichedChunk,
    EnrichmentArtifact,
    Entity,
    Relation,
    TemporalAnchor,
)

STOPWORDS = frozenset({
    # English
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "by", "can", "could",
    "did", "do", "does", "for", "from", "had", "has", "have", "he", "her", "here",
    "hers", "him", "his", "how", "i", "if", "in", "into", "is", "it", "its", "just",
    "may", "me", "more", "most", "my", "no", "not", "of", "on", "or", "our", "out",
    "over", "she", "should", "so", "some", "such", "than", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "those", "through", "to", "too",
    "under", "up", "us", "very", "was", "we", "were", "what", "when", "where", "which",
    "who", "whom", "whose", "why", "will", "with", "would", "you", "your", "about",
    "also", "into", "only", "still", "well", "such", "then", "than", "both", "each",
    # Vietnamese (accented + folded)
    "va", "cua", "la", "cac", "co", "duoc", "cho", "trong", "mot", "nhung", "nay",
    "khi", "voi", "tu", "den", "tai", "ve", "nhu", "khong", "da", "se", "dang", "theo",
    "qua", "sau", "truoc", "de", "neu", "thi", "hay", "hoac", "boi", "vi", "nen",
    "và", "của", "là", "các", "có", "được", "cho", "trong", "một", "những", "này",
    "với", "từ", "đến", "tại", "về", "như", "không", "đã", "sẽ", "đang", "để", "nếu",
    "thì", "hoặc", "bởi", "vì", "nên", "trên", "dưới", "giữa", "cùng", "cũng", "vẫn",
    "tôi", "toi", "mình", "minh", "bạn", "ban", "anh", "chị", "chi", "em", "chúng",
    "chung", "họ", "ho", "nó", "rất", "rat", "lắm", "lam", "quá", "nữa", "nua",
    "đều", "deu", "chỉ", "mới", "moi", "nào", "nao", "gì", "gi", "ai", "đâu", "dau",
    "sao", "thế", "the", "vậy", "vay", "nhé", "nhe", "nhỉ", "nhi", "hãy", "đừng",
    "dung", "phải", "phai", "cần", "can", "muốn", "muon", "lại", "lai", "rồi", "roi",
    "chưa", "chua", "từng", "tung", "mỗi", "mọi", "nhiều", "nhieu", "hơn", "hon",
    "nhất", "nhat", "bằng", "bang", "đó", "do", "đây", "day", "kia", "ấy", "ay",
    "nhưng", "nhung", "tuy", "ngoài", "ngoai", "vào", "vao", "lên", "len", "xuống",
    "xuong", "ra", "đi", "di", "về", "ở", "tất", "cả", "mà", "ma", "hay",
})

# Capitalized words that commonly start English/Vietnamese sentences and are NOT named entities
SENTENCE_START_NON_ENTITIES = frozenset({
    "the", "this", "that", "these", "those", "when", "where", "what", "which", "who",
    "whom", "whose", "why", "how", "however", "therefore", "moreover", "furthermore",
    "meanwhile", "additionally", "finally", "first", "second", "third", "last", "next",
    "then", "there", "here", "after", "before", "while", "during", "since", "until",
    "although", "though", "because", "unless", "whether", "also", "still", "just",
    "only", "even", "both", "each", "every", "all", "some", "many", "most", "few",
    "several", "other", "another", "such", "new", "old", "good", "bad", "high", "low",
    "full", "open", "free", "fast", "slow", "best", "main", "core", "key", "top",
    "note", "tip", "warning", "caution", "important", "example", "summary", "overview",
    "section", "chapter", "part", "step", "steps", "stage", "stages", "phase", "table",
    "figure", "list", "item", "data", "file", "files", "code", "test", "tests", "run",
    "runs", "use", "using", "used", "add", "set", "get", "put", "post", "delete",
    "create", "update", "remove", "check", "start", "stop", "build", "deploy", "please",
    "see", "read", "write", "store", "search", "query", "memory", "system", "document",
    "documents", "chunk", "chunks", "entity", "entities", "graph", "vector", "hybrid",
    "sparse", "dense", "local", "remote", "default", "custom", "current", "previous",
    "enable", "disable", "configure", "install", "support", "supports", "provides",
    "returns", "allows", "requires", "includes", "contains", "ensure", "make", "keep",
    "we", "they", "he", "she", "it", "you", "our", "my", "your", "their", "his", "her",
    "yes", "no", "not", "never", "always", "often", "sometimes", "usually", "currently",
    "today", "yesterday", "tomorrow", "now", "soon", "later", "earlier", "recently",
    # Vietnamese sentence starters
    "hệ", "hệ thống", "người", "người dùng", "tôi", "mình", "bạn", "chúng", "chúng tôi",
    "chúng ta", "họ", "anh", "chị", "em", "khi", "nếu", "sau", "trước", "trong", "trên",
    "dưới", "từ", "đến", "với", "cho", "của", "các", "những", "một", "này", "đó", "đây",
    "là", "có", "được", "không", "đã", "sẽ", "đang", "vì", "nên", "nhưng", "tuy", "ngoài",
    "theo", "về", "tại", "lưu", "lưu ý", "chú", "chú ý", "xem", "bước", "phần", "mục",
    "câu", "câu hỏi", "tài", "tài liệu", "dữ", "dữ liệu", "kết", "kết quả", "thông",
    "thông tin", "hướng", "hướng dẫn", "cách", "việc", "quản", "quản lý", "dự", "dự án",
    "công", "hỗ", "hỗ trợ", "tìm", "tìm kiếm", "chạy", "cài", "cài đặt", "cấu", "cấu hình",
    "hôm", "hôm nay", "hôm qua", "ngày", "ngày mai", "tuần", "tháng", "năm",
})

# Words of form specifications: not entities alone, but part of names ("Max Planck")
FORM_FIELD_WORDS = frozenset({
    "text", "number", "validation", "single", "date", "textarea", "alternative", "min", "max", "link",
})
# UI words, units, form specifications and "VD" (ví dụ) in requirement documents: never entities
UI_AND_UNIT_WORDS = FORM_FIELD_WORDS | {
    "click", "tab", "version", "ok", "button", "popup", "textbox", "combobox", "checkbox", "icon", "form",
    "kg", "mg", "km", "cm", "mm", "ml", "kw", "kwh", "pcs", "vd",
    "single select", "multi select", "date time",
}
# Leading words that are cut from a longer capitalized phrase
_PHRASE_PREFIXES = SENTENCE_START_NON_ENTITIES | (UI_AND_UNIT_WORDS - FORM_FIELD_WORDS)
SENTENCE_START_NON_ENTITIES |= UI_AND_UNIT_WORDS
# Button labels: "Xuất Excel" is an action on Excel
_UI_ACTION_VERBS = frozenset({"xuất", "nhập", "duyệt", "chọn", "xem", "tải", "bấm", "nhấn"})

# Manufacturing (MES) acronyms: id -> (name, type, full names). Only certain expansions are listed.
MANUFACTURING_GLOSSARY: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "nvl": ("NVL", "material", ("nguyên vật liệu",)),
    "btp": ("BTP", "material", ("bán thành phẩm",)),
    "tp": ("TP", "material", ("thành phẩm",)),
    "lsx": ("LSX", "document", ("lệnh sản xuất",)),
    "ycxh": ("YCXH", "document", ("yêu cầu xuất hàng",)),
    "bom": ("BOM", "document", ("định mức nguyên vật liệu", "bill of materials")),
    "pks": ("PKS", "document", ()),
    "mes": ("MES", "system", ("manufacturing execution system",)),
    "wms": ("WMS", "system", ("warehouse management system",)),
    "scada": ("SCADA", "system", ("supervisory control and data acquisition",)),
    "hmi": ("HMI", "system", ("human machine interface",)),
    "plc": ("PLC", "system", ("programmable logic controller",)),
    "qms": ("QMS", "system", ("quality management system",)),
    "sl": ("SL", "attribute", ("số lượng",)),
    "kl": ("KL", "attribute", ("khối lượng",)),
    "stt": ("STT", "attribute", ("số thứ tự",)),
}
# Too short to recognise in lowercase text
_UPPERCASE_ONLY_TERMS = frozenset({"tp", "sl", "kl"})
# Full names recognised in running text, longest first. Attribute names are too generic for that.
_GLOSSARY_PHRASES = sorted(
    ((alias, key) for key, (_, etype, aliases) in MANUFACTURING_GLOSSARY.items() if etype != "attribute"
     for alias in aliases),
    key=lambda pair: -len(pair[0]),
)
# "TP. HCM", "TP Hà Nội": TP is "thành phố" there
_CITY_TP_RE = re.compile(r"\bTP\b(?:\.\s*|\s+)(?:HCM|Hồ|Hà|Đà|Hải|Cần|Thủ)\b")

# A Vietnamese syllable with its diacritics folded away
_VI_SYLLABLE_RE = re.compile(
    r"(?:ngh|ng|nh|ch|gh|gi|kh|ph|qu|th|tr|[bcdghklmnprstvx])?[aeiouy]{1,3}(?:ch|ng|nh|[cmnpt])?"
)
# What follows a person's name. The strong cues also rescue short accented names ("Thảo").
_STRONG_PERSON_CUES = (
    "là", "làm", "thích", "quản lý", "phụ trách", "báo cáo cho", "trực thuộc", "tham gia", "muốn", "sống",
)
_PERSON_CUES = _STRONG_PERSON_CUES + (
    "đang", "đã", "sẽ", "vẫn", "cũng", "vừa", "mới", "còn", "rất", "không", "chưa", "cần", "phải", "được", "bị",
    "có", "ở", "tại", "và", "cùng", "với", "hay", "hoặc", "hôm", "phát triển", "sử dụng", "dùng", "triển khai",
    "chạy", "gửi", "nói", "hỏi", "nhận", "tạo", "viết", "đề xuất", "quyết định", "xác nhận", "phê duyệt",
    "đứng đầu", "chủ trì", "thuộc", "yêu cầu", "ưu tiên", "học", "đi", "đến", "về", "vào", "gặp", "họp", "nghỉ",
)
_ADVERBS = frozenset({"đang", "đã", "sẽ", "vẫn", "cũng", "rất"})
# Sentences, table cells and list items
_SEGMENT_RE = re.compile(r"[.!?\n\t|;:•]+")
# Line and cell breaks, and a dot before a space. Other marks ("?", "|") cannot be inside a relation end.
_LINE_BREAK_RE = re.compile(r"[\t\n\v\f\r\x85\u2028\u2029]+")
_DOT_SPACE_RE = re.compile(r"\.\s+")
# Their dot does not end a sentence: "TP. HCM", "TS. Nam", "Dr. Smith"
_ABBREVIATIONS = frozenset({"TP", "Tp", "TX", "TT", "TS", "ThS", "PGS", "GS", "KS", "St", "Mt", "Dr", "Mr", "Mrs", "Ms"})


KNOWN_TECH: dict[str, tuple[str, str]] = {
    "qdrant": ("Qdrant", "technology"),
    "neo4j": ("Neo4j", "technology"),
    "redis": ("Redis", "technology"),
    "fastapi": ("FastAPI", "technology"),
    "astro": ("Astro", "technology"),
    "docker": ("Docker", "technology"),
    "docling": ("Docling", "technology"),
    "pytorch": ("PyTorch", "technology"),
    "playwright": ("Playwright", "technology"),
    "python": ("Python", "technology"),
    "typescript": ("TypeScript", "technology"),
    "javascript": ("JavaScript", "technology"),
    "bun": ("Bun", "technology"),
    "nginx": ("Nginx", "technology"),
    "caddy": ("Caddy", "technology"),
    "bm25": ("BM25", "technology"),
    "mcp": ("MCP", "technology"),
    "rag": ("RAG", "concept"),
    "llm": ("LLM", "concept"),
    "openai": ("OpenAI", "organization"),
    "anthropic": ("Anthropic", "organization"),
    "google": ("Google", "organization"),
    "microsoft": ("Microsoft", "organization"),
    "apple": ("Apple", "organization"),
    "github": ("GitHub", "organization"),
    "memory lab": ("Memory Lab", "concept"),
    "vectormemory": ("VectorMemory", "technology"),
    "graphmemory": ("GraphMemory", "technology"),
    "hybridmemory": ("HybridMemory", "technology"),
    "zerotokenmemory": ("ZeroTokenMemory", "technology"),
    "ubuntu": ("Ubuntu", "technology"),
    "linux": ("Linux", "technology"),
    "postgresql": ("PostgreSQL", "technology"),
    "postgres": ("PostgreSQL", "technology"),
    "mysql": ("MySQL", "technology"),
    "sqlite": ("SQLite", "technology"),
    "mongodb": ("MongoDB", "technology"),
    "ollama": ("Ollama", "technology"),
    "bge-m3": ("bge-m3", "technology"),
    "nomic-embed-text": ("nomic-embed-text", "technology"),
    "multilingual-e5": ("multilingual-e5", "technology"),
    "cloud run": ("Cloud Run", "technology"),
    "google cloud": ("Google Cloud", "organization"),
    "kubernetes": ("Kubernetes", "technology"),
    "minio": ("MinIO", "technology"),
    "prometheus": ("Prometheus", "technology"),
    "grafana": ("Grafana", "technology"),
    "vdaily": ("vdaily", "concept"),
    "mem0": ("Mem0", "technology"),
    "zep": ("Zep", "technology"),
    "letta": ("Letta", "technology"),
    "cognee": ("Cognee", "technology"),
    "langchain": ("LangChain", "technology"),
    "llamaindex": ("LlamaIndex", "technology"),
    "huggingface": ("HuggingFace", "organization"),
    "vllm": ("vLLM", "technology"),
    "claude": ("Claude", "technology"),
    "gemini": ("Gemini", "technology"),
    "chatgpt": ("ChatGPT", "technology"),
    "react": ("React", "technology"),
    "nextjs": ("Next.js", "technology"),
    "vite": ("Vite", "technology"),
    "celery": ("Celery", "technology"),
    "kafka": ("Kafka", "technology"),
}

TECH_ACRONYMS = frozenset({
    "HTTP", "HTTPS", "JSON", "YAML", "TOML", "UUID", "UTF", "URL", "URI",
    "GET", "POST", "PUT", "PATCH", "DELETE", "API", "REST", "RPC", "GRPC",
    "SDK", "CLI", "GUI", "UI", "UX", "SQL", "NOSQL", "CSV", "TSV", "PDF",
    "DOCX", "HTML", "CSS", "XML", "SSE", "WS", "TLS", "SSL", "JWT", "RBAC",
    "CORS", "CI", "CD", "CPU", "GPU", "RAM", "VRAM", "SSD", "OS", "VM",
    "DNS", "IP", "TCP", "UDP", "SSH", "S3", "MCP", "OCR", "BM25", "RRF",
    "UMAP", "PCA", "SVD", "KNN", "HNSW", "ANN", "LRU", "TTL", "RPM", "ENV",
    "ORM", "CRUD", "ACID", "SSO", "OIDC", "SAML", "AWS", "GCP", "K8S", "CDN",
    "VPC", "IAM", "KMS", "WAF", "E2E", "QA", "ML", "AI", "DL", "CV", "NLP",
})

CONCEPT_ACRONYMS = frozenset({
    "RAG", "LLM", "NER", "MRR", "NDCG", "SLO", "SLA", "KPI", "OKR", "ROI",
    "MVP", "POC", "PRD", "RFC", "ADR", "PM", "CTO", "CEO", "VP", "HR",
})

ORG_SUFFIXES = (
    " corp", " inc", " ltd", " llc", " labs", " lab", " technologies", " tech",
    " systems", " solutions", " group", " studio", " foundation", " bank",
    " university", " company", " co", " ventures", " capital", " ai",
)

MONTH_MAP = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}

# Unicode-aware entity span (1 to 4 capitalized/acronym/hyphenated tokens)
_VI_UPPER = "A-ZÀÁÂÃÈÉÊÌÍÒÓÔÕÙÚÝĂĐĨŨƠƯẠẢẤẦẨẪẬẮẰẲẴẶẸẺẼẾỀỂỄỆỈỊỌỎỐỒỔỖỘỚỜỞỠỢỤỦỨỪỬỮỰỲỴỶỸ"
_ENT = rf"[{_VI_UPPER}][\wÀ-ỹ.-]*(?:\s+[{_VI_UPPER}][\wÀ-ỹ.-]*){{0,3}}"
_ENT_FLEX = rf"[{_VI_UPPER}][\wÀ-ỹ.-]*(?:\s+(?:of|for|the)?\s*[{_VI_UPPER}][\wÀ-ỹ.-]*){{0,3}}"

RELATION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Organizational & management relations (EN + VI)
    (re.compile(rf"\b({_ENT})\s+reports\s+to\s+({_ENT})\b"), "reports_to"),
    (re.compile(rf"\b({_ENT})\s+(?:báo cáo cho|trực thuộc)\s+({_ENT})\b"), "reports_to"),
    (
        re.compile(
            rf"\b({_ENT})\s+is\s+(?:the\s+|a\s+)?(?:project\s+|engineering\s+|product\s+|team\s+|tech\s+|technical\s+)?"
            rf"(?:manager|lead|leader|director|head|owner|architect)\s+(?:of|for)\s+({_ENT_FLEX})\b"
        ),
        "manages",
    ),
    (re.compile(rf"\b({_ENT})\s+(?:manages|leads|directs|oversees|owns)\s+({_ENT_FLEX})\b"), "manages"),
    (
        re.compile(
            rf"\b({_ENT})\s+(?:là\s+)?(?:quản lý|trưởng nhóm|phụ trách|đứng đầu|chủ trì)(?:\s+dự án)?(?:\s+của)?\s+({_ENT_FLEX})\b"
        ),
        "manages",
    ),
    (re.compile(rf"\b({_ENT})\s+works\s+(?:at|for)\s+({_ENT_FLEX})\b"), "works_at"),
    (re.compile(rf"\b({_ENT})\s+làm việc\s+(?:tại|cho|ở)\s+({_ENT_FLEX})\b"), "works_at"),
    (re.compile(rf"\b({_ENT})\s+works\s+on\s+({_ENT_FLEX})\b"), "works_on"),
    (re.compile(rf"\b({_ENT})\s+(?:tham gia|phát triển)\s+({_ENT_FLEX})\b"), "works_on"),
    # Deployment & preferences
    (re.compile(rf"\b({_ENT})\s+(?:is\s+)?(?:deployed|hosted|runs|running)\s+on\s+({_ENT_FLEX})\b"), "deployed_on"),
    (re.compile(rf"\b({_ENT})\s+(?:được\s+)?(?:triển khai|chạy)\s+trên\s+({_ENT_FLEX})\b"), "deployed_on"),
    (re.compile(rf"\b({_ENT})\s+(?:prefers|likes|loves)\s+({_ENT_FLEX})\b"), "prefers"),
    (re.compile(rf"\b({_ENT})\s+(?:rất\s+)?thích\s+({_ENT_FLEX})\b"), "prefers"),
    # Technical architecture relations (EN + VI)
    (re.compile(rf"\b({_ENT})\s+(?:uses|using|use)\s+({_ENT_FLEX})\b"), "uses"),
    (re.compile(rf"\b({_ENT})\s+(?:depends on|relies on)\s+({_ENT_FLEX})\b"), "depends_on"),
    (re.compile(rf"\b({_ENT})\s+(?:connects to|integrates with)\s+({_ENT_FLEX})\b"), "integrates_with"),
    (re.compile(rf"\b({_ENT})\s+(?:stores|indexes|persists)\s+({_ENT_FLEX})\b"), "stores"),
    (re.compile(rf"\b({_ENT})\s+(?:created|built|authored|maintains|developed)\s+({_ENT_FLEX})\b"), "created"),
    (re.compile(rf"\b({_ENT})\s+(?:is a|is an|extends|implements)\s+({_ENT_FLEX})\b"), "is_a"),
    (re.compile(rf"\b({_ENT})\s+(?:belongs to|is part of)\s+({_ENT_FLEX})\b"), "belongs_to"),
    (re.compile(rf"\b({_ENT})\s+(?:thuộc về|thuộc)\s+({_ENT_FLEX})\b"), "belongs_to"),
    (re.compile(rf"\b({_ENT})\s+(?:sử dụng|dùng)\s+({_ENT_FLEX})\b"), "uses"),
    (re.compile(rf"\b({_ENT})\s+(?:lưu trữ|lưu)\s+({_ENT_FLEX})\b"), "stores"),
    (re.compile(rf"\b({_ENT})\s+(?:kết nối với|kết nối|tích hợp với|tích hợp)\s+({_ENT_FLEX})\b"), "integrates_with"),
    # Data flow between systems: "A gửi <payload> cho/sang B", "A sends <payload> to B"
    (
        re.compile(
            rf"\b({_ENT})\s+(?:(?:sẽ|đã|đang)\s+)?gửi(?:\s+(?!(?:cho|sang|xuống|để|khi|nếu)\b)[\w-]+){{0,5}}?"
            rf"\s+(?:cho|sang|xuống)\s+({_ENT})\b"
        ),
        "sends_to",
    ),
    (
        re.compile(
            rf"\b({_ENT})\s+(?:will\s+)?sends?(?:\s+(?!(?:to|for|when|if)\b)[\w-]+){{0,5}}?\s+to\s+(?:the\s+)?({_ENT})\b"
        ),
        "sends_to",
    ),
    (re.compile(rf"\b({_ENT})\s+(?:phụ thuộc vào|phụ thuộc)\s+({_ENT_FLEX})\b"), "depends_on"),
    (re.compile(rf"\b({_ENT})\s+(?:cung cấp|hỗ trợ|tạo ra)\s+({_ENT_FLEX})\b"), "uses"),
]

PERSON_PREDICATES = frozenset({"reports_to", "manages", "works_at", "works_on", "prefers"})

PREDICATE_LABELS_VI: dict[str, str] = {
    "reports_to": "báo cáo cho",
    "manages": "quản lý",
    "works_at": "làm việc tại",
    "works_on": "tham gia",
    "deployed_on": "triển khai trên",
    "prefers": "ưa thích",
    "uses": "sử dụng",
    "depends_on": "phụ thuộc",
    "integrates_with": "tích hợp với",
    "sends_to": "gửi dữ liệu cho",
    "stores": "lưu trữ",
    "created": "xây dựng",
    "is_a": "là một",
    "belongs_to": "thuộc về",
    "co_occurs_with": "cùng ngữ cảnh",
}


def fold_ascii(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).replace("đ", "d").replace("Đ", "D")


def normalize_name(name: str) -> str:
    cleaned = re.sub(r"['’]s\b", "", name.strip())
    return re.sub(r"\s+", " ", cleaned).strip(" ,:;()[]{}\"'`").lower()


def tokenize(text: str, *, include_folded: bool = True) -> list[str]:
    cleaned = re.sub(r"['’]s\b", "", text)
    raw_tokens = re.findall(r"[^\W_]+", cleaned.lower(), flags=re.UNICODE)
    tokens: list[str] = []
    for token in raw_tokens:
        if len(token) < 2:
            continue
        tokens.append(token)
        if include_folded:
            folded = fold_ascii(token)
            if folded and folded != token:
                tokens.append(folded)
    return tokens


def _parse_reference_date(reference_timestamp: str | None) -> datetime:
    if not reference_timestamp:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromisoformat(reference_timestamp.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


def _strip_possessive(word: str) -> str:
    return re.sub(r"['’]s$", "", word)


def _is_standalone_occurrence(text_lower: str, short_norm: str, longer_norms: list[str]) -> bool:
    """Return True if `short_norm` appears at least once outside all `longer_norms` spans."""
    masked = text_lower
    for long_norm in longer_norms:
        masked = re.sub(rf"(?<!\w){re.escape(long_norm)}(?!\w)", " ", masked)
    return bool(re.search(rf"(?<!\w){re.escape(short_norm)}(?!\w)", masked))


def _is_vi_syllable(word: str) -> bool:
    return bool(_VI_SYLLABLE_RE.fullmatch(fold_ascii(word.lower())))


def _has_cue(following: list[str], cues: tuple[str, ...]) -> bool:
    text = " ".join(word.strip(",:;()[]{}\"'`").lower() for word in following[:3])
    return any(text == cue or text.startswith(cue + " ") for cue in cues)


def _starts_vi_phrase(words: list[str]) -> bool:
    """True if ``words[0]``, opening a segment, is a capitalized syllable followed by a lowercase one.

    That is normally a compound or phrase ("Thao tác", "Nguyên vật liệu"), not a name.
    """
    if len(words) < 2 or words[0].endswith((",", ")", "]", '"')):
        return False
    head, follower = words[0].strip("()[]{}\"'`"), words[1].strip(",()[]{}\"'`")
    return (
        follower.islower()
        and _is_vi_syllable(head)
        and _is_vi_syllable(follower)
        # unaccented pairs are usually English ("Tom can")
        and not (head + follower).isascii()
    )


def _is_strong_person(following: list[str]) -> bool:
    if following and following[0].lower() in _ADVERBS:
        return _has_cue(following[1:], _STRONG_PERSON_CUES)
    return _has_cue(following, _STRONG_PERSON_CUES)


def _classify_phrase(name: str, norm: str) -> str:
    if norm in KNOWN_TECH:
        return KNOWN_TECH[norm][1]
    if any(norm.endswith(suf) for suf in ORG_SUFFIXES) or norm.startswith(("công ty ", "tập đoàn ")):
        return "organization"
    if norm.startswith(("project ", "dự án ")):
        return "concept"
    return "concept"


def _is_system(entity: Entity | None) -> bool:
    """A system, a technology, or an acronym the glossary does not know."""
    return entity is not None and (
        entity.type in ("system", "technology") or (entity.type == "concept" and entity.name.isupper())
    )


def _relation_segments(text: str) -> list[str]:
    """Sentences, lines and table cells: a relation never reaches from one into another.

    Dots inside names ("Node.js", "v2.1") stay, as does the dot of an abbreviation or an initial
    ("John F. Kennedy"), unless a usual sentence starter follows the initial ("plan B. Today").
    """
    segments: list[str] = []
    for line in _LINE_BREAK_RE.split(text):
        start = 0
        for dot in _DOT_SPACE_RE.finditer(line):
            word = re.search(r"\w*$", line[max(0, dot.start() - 8):dot.start()]).group(0)  # type: ignore[union-attr]
            following = re.match(r"\w*", line[dot.end():]).group(0).lower()  # type: ignore[union-attr]
            initial = len(word) == 1 and word.isupper() and following not in SENTENCE_START_NON_ENTITIES
            if initial or word in _ABBREVIATIONS:
                continue
            segments.append(line[start:dot.start()])
            start = dot.end()
        segments.append(line[start:])
    return segments


class NonGenerativeExtractor:
    """Deterministic, zero-LLM extractor for entities, relations, temporal anchors, and keywords."""

    def extract_temporal(self, text: str, reference_timestamp: str | None = None) -> list[TemporalAnchor]:
        anchors: dict[tuple[str, str], TemporalAnchor] = {}
        ref = _parse_reference_date(reference_timestamp)

        # ISO YYYY-MM-DD
        for match in re.finditer(r"\b(19\d{2}|20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b", text):
            raw = match.group(0)
            anchors[(raw, "day")] = TemporalAnchor(raw=raw, normalized=raw, granularity="day")

        # DD/MM/YYYY
        for match in re.finditer(r"\b(0?[1-9]|[12]\d|3[01])/(0?[1-9]|1[0-2])/(19\d{2}|20\d{2})\b", text):
            day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
            norm = f"{year:04d}-{month:02d}-{day:02d}"
            anchors[(norm, "day")] = TemporalAnchor(raw=match.group(0), normalized=norm, granularity="day")

        # YYYY-MM (not followed by -DD)
        for match in re.finditer(r"\b(19\d{2}|20\d{2})-(0[1-9]|1[0-2])\b(?!-\d{2})", text):
            raw = match.group(0)
            anchors[(raw, "month")] = TemporalAnchor(raw=raw, normalized=raw, granularity="month")

        # English month + year
        month_names = "|".join(MONTH_MAP.keys())
        for match in re.finditer(rf"\b({month_names})\s+(19\d{{2}}|20\d{{2}})\b", text, flags=re.IGNORECASE):
            month_num = MONTH_MAP[match.group(1).lower()]
            year = int(match.group(2))
            norm = f"{year:04d}-{month_num:02d}"
            anchors[(norm, "month")] = TemporalAnchor(raw=match.group(0), normalized=norm, granularity="month")

        # Vietnamese tháng M năm YYYY or tháng M/YYYY
        for match in re.finditer(r"\btháng\s+(0?[1-9]|1[0-2])\s*(?:năm\s+|/)\s*(19\d{2}|20\d{2})\b", text, flags=re.IGNORECASE):
            month_num, year = int(match.group(1)), int(match.group(2))
            norm = f"{year:04d}-{month_num:02d}"
            anchors[(norm, "month")] = TemporalAnchor(raw=match.group(0), normalized=norm, granularity="month")

        # Standalone years not already covered by a full date/month
        covered_years = {a.normalized[:4] for a in anchors.values()}
        for match in re.finditer(r"\b(19\d{2}|20\d{2})\b", text):
            year = match.group(1)
            if year not in covered_years:
                anchors[(year, "year")] = TemporalAnchor(raw=year, normalized=year, granularity="year")

        # Relative temporal cues
        relative_offsets = [
            (r"\b(?:today|hôm nay)\b", 0),
            (r"\b(?:yesterday|hôm qua)\b", -1),
            (r"\b(?:tomorrow|ngày mai)\b", 1),
            (r"\b(?:last week|tuần trước)\b", -7),
        ]
        for pattern, delta_days in relative_offsets:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                resolved = (ref + timedelta(days=delta_days)).strftime("%Y-%m-%d")
                anchors[(resolved, "relative")] = TemporalAnchor(
                    raw=match.group(0), normalized=resolved, granularity="relative"
                )

        return sorted(anchors.values(), key=lambda item: (item.normalized, item.granularity))

    def extract_entities(self, text: str) -> list[Entity]:
        found: dict[str, Entity] = {}
        lowered = text.lower()

        # 1. Known technical/domain entities
        for key, (canonical, etype) in KNOWN_TECH.items():
            if re.search(rf"(?<!\w){re.escape(key)}(?!\w)", lowered):
                norm = normalize_name(canonical)
                found[norm] = Entity(name=canonical, normalized_name=norm, type=etype)

        # Manufacturing glossary. Full names are replaced by the acronym so that the steps
        # below do not read their syllables as names ("Nguyên vật liệu" -> "NVL").
        def add_term(key: str) -> None:
            name, etype, aliases = MANUFACTURING_GLOSSARY[key]
            found[key] = Entity(name=name, normalized_name=key, type=etype, aliases=list(aliases))  # type: ignore[arg-type]

        text = unicodedata.normalize("NFC", text)
        for phrase, key in _GLOSSARY_PHRASES:
            text, hits = re.subn(rf"(?<!\w){re.escape(phrase)}(?!\w)", MANUFACTURING_GLOSSARY[key][0], text, flags=re.IGNORECASE)
            if hits:
                add_term(key)
        for key, (name, _etype, _aliases) in MANUFACTURING_GLOSSARY.items():
            haystack = _CITY_TP_RE.sub(" ", text) if key == "tp" else text
            flags = 0 if key in _UPPERCASE_ONLY_TERMS else re.IGNORECASE
            if re.search(rf"(?<![\w-]){name}(?![\w-])", haystack, flags=flags):
                add_term(key)

        # 2. CamelCase identifiers (e.g., DocumentPipeline, FileStore)
        for match in re.finditer(r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b", text):
            name = match.group(0)
            norm = normalize_name(name)
            if norm not in found:
                found[norm] = Entity(name=name, normalized_name=norm, type="technology")

        # 3. Acronyms (2-8 uppercase letters/digits)
        for match in re.finditer(r"\b[A-Z][A-Z0-9]{1,7}\b", text):
            name = match.group(0)
            norm = normalize_name(name)
            if norm in found or norm in STOPWORDS or norm in SENTENCE_START_NON_ENTITIES:
                continue
            if norm == "tp":  # only here when it means "thành phố"
                continue
            if name in TECH_ACRONYMS:
                etype = "technology"
            else:
                etype = "concept"
            found[norm] = Entity(name=name, normalized_name=norm, type=etype)

        # 4. Multi-word capitalized proper noun phrases (EN + VI)
        from memory_lab.documents.enrichment.vi_tokenizer import (
            VI_COMMON_SINGLE_SYLLABLES,
            VI_COMPOUND_WORDS,
            VI_STOPWORDS,
            is_capitalized_vi_compound_head,
            is_single_syllable_vi_noise,
            segment_vietnamese,
        )

        # Exact Vietnamese uppercase / lowercase classes (avoiding Unicode range À-Ỹ which includes lowercase đ/ể!)
        vi_upper = "A-ZÀÁÂÃÈÉÊÌÍÒÓÔÕÙÚÝĂĐĨŨƠƯẠẢẤẦẨẪẬẮẰẲẴẶẸẺẼẾỀỂỄỆỈỊỌỎỐỒỔỖỘỚỜỞỠỢỤỦỨỪỬỮỰỲỴỶỸ"
        vi_lower = "a-zàáâãèéêìíòóôõùúýăđĩũơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ"
        multi_cap_re = re.compile(rf"\b[{vi_upper}][{vi_lower}0-9]+(?:\s+[{vi_upper}][{vi_lower}0-9]+){{1,3}}\b")
        single_cap_re = re.compile(rf"[{vi_upper}][{vi_lower}]{{1,}}")

        for match in multi_cap_re.finditer(text):
            raw_phrase = match.group(0).strip()
            # Trim leading sentence-starter non-entity word if phrase has >=2 words (e.g. "When Alice" -> "Alice")
            parts = raw_phrase.split()
            while (
                len(parts) > 1
                and normalize_name(" ".join(parts)) not in KNOWN_TECH
                and (
                    parts[0].lower() in _PHRASE_PREFIXES
                    or (parts[0].lower() in _UI_ACTION_VERBS and not all(map(_is_vi_syllable, parts[1:])))
                )
            ):
                parts.pop(0)
            # "Chọn Chu kỳ": the last word opens a compound, so it is not part of the phrase
            follower = re.match(r" +(\w+)", match.string[match.end():])
            if follower and f"{parts[-1]} {follower.group(1)}".lower() in VI_COMPOUND_WORDS and follower.group(1).islower():
                parts.pop()
                if len(parts) < 2:  # a lone word is judged by the next step
                    continue
            name = " ".join(parts)
            norm = normalize_name(name)
            if not norm or norm in found or norm in STOPWORDS:
                continue
            if norm in SENTENCE_START_NON_ENTITIES or all(p.lower() in FORM_FIELD_WORDS for p in parts):
                text = text.replace(name, norm)  # "Single Select": nor is "Select" a name
                continue
            # A title-cased dictionary word is not a name ("Thao Tác")
            if norm in VI_COMPOUND_WORDS and norm not in KNOWN_TECH:
                text = text.replace(name, norm)  # nor are its syllables, in the next step
                continue
            # Drop title-cased Vietnamese heading phrases where EVERY syllable is a generic word (e.g., "Quy Trình Nạp")
            low_parts = [p.lower() for p in parts]
            if (
                norm not in KNOWN_TECH
                and not any(norm.endswith(suf) for suf in ORG_SUFFIXES)
                and not norm.startswith(("công ty ", "tập đoàn ", "project ", "dự án "))
                and all(lp in VI_COMMON_SINGLE_SYLLABLES or lp in STOPWORDS for lp in low_parts)
            ):
                continue
            found[norm] = Entity(name=name, normalized_name=norm, type=_classify_phrase(name, norm))  # type: ignore[arg-type]

        # 5. Capitalized single proper nouns (including sentence-initial names like Alice, Bob, Nguyên)
        for segment in _SEGMENT_RE.split(text):
            words = segment.split()
            while words and not any(ch.isalpha() for ch in words[0]):  # list markers: "-", "1)"
                words.pop(0)
            for idx, raw_word in enumerate(words):
                clean = _strip_possessive(raw_word.strip(",:;()[]{}\"'`"))
                if not single_cap_re.fullmatch(clean):
                    continue
                norm = normalize_name(clean)
                if (
                    not norm
                    or norm in found
                    or norm in STOPWORDS
                    or norm in MONTH_MAP
                    or norm in SENTENCE_START_NON_ENTITIES
                ):
                    continue
                # Sentence-initial 2-letter capitalized words are too ambiguous unless known
                if idx == 0 and len(clean) < 3:
                    continue
                # Drop capitalized heads of Vietnamese compounds and phrases
                if is_capitalized_vi_compound_head(words, idx):
                    continue
                opens_phrase = idx == 0 and _starts_vi_phrase(words)
                if opens_phrase and not _has_cue(words[1:], _PERSON_CUES):
                    continue
                # Drop Vietnamese single-syllable common words
                # (fixes noise like "Diễn", "Kiểu", "Ca", "Bảo", "Duy", "Gửi", "Sẵn", "Bị", "Nạp", "Phiếu")
                if is_single_syllable_vi_noise(clean) and not (
                    # short accented names survive when the sentence is clearly about a person
                    opens_phrase
                    and norm not in VI_COMMON_SINGLE_SYLLABLES
                    and norm not in VI_STOPWORDS
                    and _is_strong_person(words[1:])
                ):
                    continue
                found[norm] = Entity(name=clean, normalized_name=norm, type="concept")

        # 6. Deduplicate subsumed shorter fragments (e.g., drop "cloud" / "run" when only inside "cloud run")
        all_norms = list(found.keys())
        to_remove: set[str] = set()
        for short_norm in all_norms:
            covering = [
                other for other in all_norms
                if other != short_norm
                and len(other) > len(short_norm)
                and re.search(rf"(?<!\w){re.escape(short_norm)}(?!\w)", other)
            ]
            if covering and not _is_standalone_occurrence(lowered, short_norm, covering):
                to_remove.add(short_norm)

        for norm in to_remove:
            found.pop(norm, None)

        return sorted(found.values(), key=lambda e: e.normalized_name)

    def extract_relations(self, text: str, entities: list[Entity], evidence_id: str = "") -> list[Relation]:
        relations: dict[tuple[str, str, str], Relation] = {}
        entity_by_norm = {e.normalized_name: e for e in entities}

        # Explicit pattern-based relations
        segments = _relation_segments(text)
        for pattern, predicate in RELATION_PATTERNS:
            for match in (found for segment in segments for found in pattern.finditer(segment)):
                raw_subj = match.group(1).strip()
                raw_obj = match.group(2).strip()
                # Strip leading non-entity determiners from captured spans unless full span is a known entity
                subj_parts = raw_subj.split()
                while (
                    len(subj_parts) > 1
                    and normalize_name(" ".join(subj_parts)) not in KNOWN_TECH
                    and normalize_name(" ".join(subj_parts)) not in entity_by_norm
                    and subj_parts[0].lower() in _PHRASE_PREFIXES
                ):
                    subj_parts.pop(0)
                obj_parts = raw_obj.split()
                while (
                    len(obj_parts) > 1
                    and normalize_name(" ".join(obj_parts)) not in KNOWN_TECH
                    and normalize_name(" ".join(obj_parts)) not in entity_by_norm
                    and obj_parts[0].lower() in _PHRASE_PREFIXES
                ):
                    obj_parts.pop(0)
                subj = normalize_name(" ".join(subj_parts))
                obj = normalize_name(" ".join(obj_parts))
                if (
                    subj
                    and obj
                    and subj != obj
                    and subj not in STOPWORDS
                    and obj not in STOPWORDS
                    and subj not in SENTENCE_START_NON_ENTITIES
                    and obj not in SENTENCE_START_NON_ENTITIES
                ):
                    # "gửi"/"sends" also describes people mailing each other
                    if predicate == "sends_to" and not all(
                        _is_system(entity_by_norm.get(end)) for end in (subj, obj)
                    ):
                        continue
                    key = (subj, predicate, obj)
                    relations[key] = Relation(
                        subject=subj, predicate=predicate, object=obj, evidence_id=evidence_id, confidence=0.92
                    )
                    # Upgrade person typing when an entity acts as a person subject/object
                    if predicate in PERSON_PREDICATES:
                        subj_ent = entity_by_norm.get(subj)
                        # an all-caps acronym ("ERP manages ...") is not a person
                        if subj_ent is not None and subj_ent.type == "concept" and not subj_ent.name.isupper():
                            subj_ent.type = "person"
                        if predicate == "works_at":
                            obj_ent = entity_by_norm.get(obj)
                            if obj_ent is not None and obj_ent.type == "concept" and obj_ent.name.isupper():
                                obj_ent.type = "organization"
                        if predicate == "reports_to":
                            obj_ent = entity_by_norm.get(obj)
                            if obj_ent is not None and obj_ent.type == "concept":
                                obj_ent.type = "person"

        # Sentence-level entity co-occurrence relations (capped to avoid noise)
        entity_norms = [e.normalized_name for e in entities[:12]]
        # A glossary term may be written in full; longest first so "bán thành phẩm" is not also "thành phẩm"
        spellings = sorted(
            ((s.lower(), e.normalized_name) for e in entities[:12] for s in [e.normalized_name, *e.aliases]),
            key=lambda pair: (-len(pair[0]), pair),
        )
        if len(entity_norms) >= 2:
            for sentence in re.split(r"[.!?\n]+", text):
                lower_sentence = sentence.lower()
                mentioned: set[str] = set()
                for spelling, norm in spellings:
                    lower_sentence, hits = re.subn(rf"(?<!\w){re.escape(spelling)}(?!\w)", " ", lower_sentence)
                    if hits:
                        mentioned.add(norm)
                present = [e for e in entity_norms if e in mentioned]
                for i in range(min(len(present), 5)):
                    for j in range(i + 1, min(len(present), 5)):
                        subj, obj = sorted((present[i], present[j]))
                        if not any(
                            {r.subject, r.object} == {subj, obj} for r in relations.values()
                        ):
                            key = (subj, "co_occurs_with", obj)
                            relations[key] = Relation(
                                subject=subj,
                                predicate="co_occurs_with",
                                object=obj,
                                evidence_id=evidence_id,
                                confidence=0.6,
                            )

        return list(relations.values())

    def extract_keywords(self, text: str, limit: int = 12) -> list[str]:
        from memory_lab.documents.enrichment.vi_tokenizer import segment_vietnamese

        units = segment_vietnamese(text)
        valid_positions: list[tuple[int, str]] = []
        for idx, unit in enumerate(units):
            if len(unit) < 2 or unit.isdigit():
                continue
            if unit in STOPWORDS or (" " not in unit and fold_ascii(unit) in STOPWORDS):
                continue
            valid_positions.append((idx, unit))

        counts: Counter[str] = Counter()
        for _pos, unit in valid_positions:
            # Segmented Vietnamese compound words ("cà phê", "quy trình", "nạp nguyên liệu") score highest
            if " " in unit:
                counts[unit] += 3
            elif any(ord(ch) > 127 for ch in unit) and len(unit) <= 4:
                counts[unit] += 1
            else:
                counts[unit] += 2

        # Also score adjacent 2-unit phrases when neither is a stopword
        for i in range(len(valid_positions) - 1):
            pos_a, ua = valid_positions[i]
            pos_b, ub = valid_positions[i + 1]
            if pos_b == pos_a + 1 and ua != ub:
                phrase = f"{ua} {ub}"
                if len(phrase.split()) <= 3:
                    counts[phrase] += 2 if any(ord(ch) > 127 for ch in phrase) else 1

        ranked: list[str] = []
        seen: set[str] = set()
        for term, _score in counts.most_common(limit * 2):
            if term in seen:
                continue
            seen.add(term)
            ranked.append(term)
            if len(ranked) >= limit:
                break
        return ranked

    def extract_text(
        self, text: str, *, evidence_id: str = "", reference_timestamp: str | None = None
    ) -> tuple[list[Entity], list[Relation], list[TemporalAnchor], list[str]]:
        entities = self.extract_entities(text)
        relations = self.extract_relations(text, entities, evidence_id=evidence_id)
        temporal = self.extract_temporal(text, reference_timestamp=reference_timestamp)
        keywords = self.extract_keywords(text)
        return entities, relations, temporal, keywords

    def extract_chunks(
        self, chunks: list[Chunk], *, pipeline_run_id: str, document_id: str, version: str
    ) -> EnrichmentArtifact:
        enriched_chunks: list[EnrichedChunk] = []
        all_entities: dict[str, Entity] = {}
        all_relations: dict[tuple[str, str, str, str], Relation] = {}
        all_temporal: dict[tuple[str, str], TemporalAnchor] = {}

        for chunk in chunks:
            entities, relations, temporal, keywords = self.extract_text(chunk.text, evidence_id=chunk.id)
            enriched_chunks.append(
                EnrichedChunk(
                    chunk_id=chunk.id,
                    document_id=chunk.document_id,
                    version=chunk.version,
                    block_ids=chunk.block_ids,
                    entities=entities,
                    relations=relations,
                    temporal=temporal,
                    keywords=keywords,
                )
            )
            for entity in entities:
                all_entities[entity.normalized_name] = entity
            for relation in relations:
                all_relations[(relation.subject, relation.predicate, relation.object, relation.evidence_id)] = relation
            for anchor in temporal:
                all_temporal[(anchor.normalized, anchor.granularity)] = anchor

        return EnrichmentArtifact(
            pipeline_run_id=pipeline_run_id,
            document_id=document_id,
            version=version,
            chunks=enriched_chunks,
            entities=sorted(all_entities.values(), key=lambda e: e.normalized_name),
            relations=list(all_relations.values()),
            temporal=sorted(all_temporal.values(), key=lambda t: (t.normalized, t.granularity)),
        )
