"""Fetching web pages into documents. All HTTP goes through httpx.MockTransport."""

import gzip
import threading
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.core.models import PipelineConfig
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.documents.web import extract as extract_module
from memory_lab.documents.web.extract import extract
from memory_lab.documents.web.fetcher import MAX_REDIRECTS, BlockedAddress, FetchError, FetchResult, SafeFetcher, _is_public
from memory_lab.documents.web.sources import WebSource, WebSourceStore, normalize_url, web_document_id
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.s3_fake import FakeS3

PUBLIC = "93.184.216.34"
TEXT = "Garage is an S3 compatible object store that runs on small machines and is easy to install. " * 4


def html(title, body=TEXT, links=()):
    anchors = "".join(f'<a href="{href}">link</a> ' for href in links)
    return (
        f"<html><head><title>{title}</title></head><body><nav>{anchors}</nav>"
        f"<article><h1>{title}</h1><p>{body}</p></article><footer>FOOTER NOISE</footer></body></html>"
    )


class Site:
    """Fake hosts: ``pages[url]`` is HTML, bytes, an int status, or a full httpx.Response factory."""

    def __init__(self, pages=None, hosts=None):
        self.pages = {normalize_url(k): v for k, v in (pages or {}).items()}
        self.hosts = {"example.com": [PUBLIC], "other.com": [PUBLIC], **(hosts or {})}
        self.requests = []
        self.sleeps = []

    def handle(self, request):
        url = f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}"
        self.requests.append((url, request))
        page = self.pages.get(url)
        if callable(page):
            return page(request)
        if page is None or isinstance(page, int):
            return httpx.Response(page or 404)
        return httpx.Response(200, text=page, headers={"content-type": "text/html; charset=utf-8"})

    def resolve(self, host, _port):
        if host not in self.hosts:
            raise OSError("unknown host")
        return self.hosts[host]

    def fetcher(self, **kwargs):
        return SafeFetcher(
            transport=httpx.MockTransport(self.handle), resolver=self.resolve, sleep=self.sleeps.append, **kwargs
        )

    def fetched(self):
        return [urlsplit(url).path for url, _r in self.requests if not url.endswith("/robots.txt")]


def redirect(location):
    return lambda _request: httpx.Response(302, headers={"location": location})


# --- URLs and addresses ---


def test_normalize_url():
    assert normalize_url("HTTPS://Example.com:443/a?b=2&utm_source=x&a=1#top") == "https://example.com/a?a=1&b=2"
    assert normalize_url("http://example.com") == "http://example.com/"
    assert normalize_url("http://example.com:8080/x") == "http://example.com:8080/x"
    for bad in ("ftp://example.com/x", "file:///etc/passwd", "javascript:alert(1)", "https://u:p@example.com/", "https:///x"):
        with pytest.raises(ValueError):
            normalize_url(bad)


def test_document_id_is_per_tenant_bank_and_page():
    base = web_document_id("t", "default", "https://example.com/a?utm_medium=x#y")
    assert base == web_document_id("t", "default", "https://example.com/a")
    assert len({base, web_document_id("t2", "default", "https://example.com/a"), web_document_id("t", "work", "https://example.com/a")}) == 3


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.5", "172.16.1.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1",
     "::1", "fe80::1", "fc00::1", "::ffff:10.0.0.1", "64:ff9b::a9fe:a9fe", "2002:7f00:1::"],
)
def test_private_addresses_are_refused(address):
    assert not _is_public(address)
    site = Site({"https://intra.example/": html("Secret")}, {"intra.example": [PUBLIC, address]})
    with pytest.raises(BlockedAddress):
        site.fetcher().fetch("https://intra.example/")
    assert site.requests == []


def test_public_addresses_are_accepted():
    assert _is_public(PUBLIC) and _is_public("2606:4700::1111")


def test_private_hosts_can_be_allowed():
    site = Site({"http://wiki.lan/": html("Wiki")}, {"wiki.lan": ["192.168.1.9"]})
    assert site.fetcher(allow_private=True).fetch("http://wiki.lan/").status == 200


def test_connection_goes_to_the_checked_address():
    site = Site({"https://example.com/": html("Home")})
    site.fetcher().fetch("https://example.com/")
    _url, request = site.requests[-1]
    assert request.url.host == PUBLIC
    assert request.headers["host"] == "example.com"
    assert request.extensions["sni_hostname"] == "example.com"


def test_ipv6_address_is_used_as_the_host():
    site = Site({"https://example.com/": html("Home")}, {"example.com": ["2606:4700::1111"]})
    site.fetcher().fetch("https://example.com/")
    assert site.requests[-1][1].url.host == "2606:4700::1111"


# --- Redirects, robots, limits ---


def test_redirect_to_a_private_address_is_refused():
    pages = {"https://example.com/": redirect("http://intra.lan/admin"), "http://intra.lan/admin": html("Secret")}
    site = Site(pages, {"intra.lan": ["10.0.0.1"]})
    with pytest.raises(BlockedAddress):
        site.fetcher().fetch("https://example.com/")
    assert not any("intra.lan" in url for url, _r in site.requests)


def test_redirect_to_another_scheme_is_refused():
    with pytest.raises(FetchError, match="Redirect refused"):
        Site({"https://example.com/": redirect("file:///etc/passwd")}).fetcher().fetch("https://example.com/")


def test_redirects_are_followed_up_to_the_limit():
    pages = {f"https://example.com/{i}": redirect(f"/{i + 1}") for i in range(MAX_REDIRECTS + 1)}
    pages[f"https://example.com/{MAX_REDIRECTS + 1}"] = html("End")
    site = Site(pages)
    assert site.fetcher().fetch("https://example.com/1").url == f"https://example.com/{MAX_REDIRECTS + 1}"
    with pytest.raises(FetchError, match="redirects"):
        site.fetcher().fetch("https://example.com/0")


def test_robots_txt():
    robots = lambda _r: httpx.Response(200, text="User-agent: *\nDisallow: /private\nCrawl-delay: 3")  # noqa: E731
    site = Site({
        "https://example.com/robots.txt": robots,
        "https://example.com/": html("Home"),
        "https://example.com/private": html("No"),
        "https://example.com/sneaky": redirect("/private"),
    })
    fetcher = site.fetcher()
    assert fetcher.fetch("https://example.com/").status == 200
    for url in ("https://example.com/private", "https://example.com/sneaky"):
        with pytest.raises(FetchError, match="robots.txt does not allow"):
            fetcher.fetch(url)
    assert "/private" not in site.fetched()
    assert max(site.sleeps) > 2  # Crawl-delay
    assert sum(url.endswith("/robots.txt") for url, _r in site.requests) == 1
    broken = Site({"https://example.com/robots.txt": 503, "https://example.com/": html("Home")})
    with pytest.raises(FetchError, match="robots.txt is unavailable"):
        broken.fetcher().fetch("https://example.com/")


def test_one_request_per_second_per_host():
    site = Site({"https://example.com/a": html("A"), "https://other.com/a": html("A")})
    fetcher = site.fetcher()
    fetcher.fetch("https://example.com/a")  # robots.txt, then the page
    assert len(site.sleeps) == 1 and 0.9 < site.sleeps[0] <= 1.0
    before = len(site.sleeps)
    fetcher._wait_turn("fresh.host", 1.0)
    assert len(site.sleeps) == before


def test_size_type_and_cookies():
    big = lambda _r: httpx.Response(  # noqa: E731
        200, content=gzip.compress(b"x" * 20_000), headers={"content-type": "text/plain", "content-encoding": "gzip"}
    )
    cookie = lambda _r: httpx.Response(  # noqa: E731
        200, text="hi", headers={"content-type": "text/plain", "set-cookie": "session=1; Path=/"}
    )
    site = Site({
        "https://example.com/big": big,
        "https://example.com/cookie": cookie,
        "https://example.com/image": lambda _r: httpx.Response(200, content=b"GIF", headers={"content-type": "image/gif"}),
    })
    fetcher = site.fetcher(max_bytes=10_000)
    with pytest.raises(FetchError, match="larger than"):
        fetcher.fetch("https://example.com/big")
    with pytest.raises(FetchError, match="Unsupported content type"):
        fetcher.fetch("https://example.com/image")
    for _ in range(2):
        fetcher.fetch("https://example.com/cookie")
    assert all("cookie" not in request.headers for _url, request in site.requests)


# --- Extraction ---


def page(content, content_type="text/html", url="https://example.com/docs/install", charset="utf-8"):
    return FetchResult(url, 200, content_type, charset, content if isinstance(content, bytes) else content.encode())


def test_extract_keeps_the_main_content_and_same_host_links():
    pytest.importorskip("trafilatura")
    links = ["/docs/b?utm_source=x", "c", "https://other.com/", "mailto:a@b.c", "/logo.png", "#top", "http://[bad"]
    out = extract(page(html("Install garage", links=links)))
    text = out.content.decode()
    assert (out.filename, out.title) == ("install.md", "Install garage")
    assert "S3 compatible" in text and text.startswith("# Install garage")
    assert "FOOTER NOISE" not in text
    assert out.links == ["https://example.com/docs/b", "https://example.com/docs/c", "https://example.com/docs/install"]


def test_extract_without_trafilatura_keeps_the_html(monkeypatch):
    monkeypatch.setattr(extract_module, "trafilatura", None)
    out = extract(page(html("Install", links=["/b"]).encode("latin-1"), charset="latin-1"))
    assert out.filename == "install.html"
    assert b"<article>" in out.content
    assert out.links == ["https://example.com/b"]


def test_extract_other_types():
    assert extract(page(b"%PDF-1.7", "application/pdf", "https://example.com/a/Report%20Q1.pdf")).filename == "Report Q1.pdf"
    assert extract(page("# Hi", "text/markdown", "https://example.com/README.md")).filename == "README.md"
    assert extract(page("caf\u00e9".encode("latin-1"), "text/plain", "https://example.com/", "latin-1")).content == "caf\u00e9".encode()
    assert extract(page("x", "text/plain", "https://example.com/")).filename == "example.com.txt"


# --- Crawl, refresh, API ---


class FakeEmbedding:
    def embed(self, texts):
        return [[1.0, len(t) / 1000, 0.5] for t in texts]


@pytest.fixture
def app(tmp_path):
    pytest.importorskip("trafilatura")
    index = QdrantIndex(QdrantClient(":memory:"), "docs")
    pipeline = DocumentPipeline(FileStore(tmp_path), FakeEmbedding(), index, "fake")
    client = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    client.queue = client.app.state.job_queue
    client.registry = client.app.state.registry
    client.pipeline = pipeline
    return client


def use(app, site):
    app.queue.fetcher_factory = lambda _settings: site.fetcher()
    return site


def run_jobs(app):
    done = []
    while job := app.queue.pop_and_execute(app.registry):
        done.append(job)
    return done


def crawl(app, url="https://example.com/", **options):
    response = app.post("/sources/web", json={"url": url, **options})
    assert response.status_code == 202, response.text
    (job,) = run_jobs(app)
    return response.json()["source"]["id"], job


def refresh(app, source_id):
    assert app.post(f"/sources/{source_id}/refresh").status_code == 202
    (job,) = run_jobs(app)
    return job


def test_one_page_becomes_a_searchable_document(app):
    use(app, Site({"https://example.com/docs": html("Install garage", links=["/other"])}))
    created = app.post("/sources/web", json={"url": "https://example.com/docs#x", "tags": ["infra"], "bank_id": "work"}).json()
    assert created["source"]["status"] == "queued" and created["job"]["job_type"] == "web_crawl"
    (job,) = run_jobs(app)
    assert job["status"] == "completed", job["error"]
    assert (job["result"]["added"], job["result"]["visited"]) == (1, 1)
    source = app.get(f"/sources/{created['source']['id']}").json()
    assert (source["status"], source["page_count"], source["next_crawl_at"]) == ("ready", 1, None)
    (doc,) = app.get("/documents").json()
    assert (doc["source"], doc["source_uri"], doc["bank_id"], doc["tags"]) == ("web", "https://example.com/docs", "work", ["infra"])
    assert doc["source_id"] == source["id"] and doc["latest_run"]["status"] == "completed"
    hits = app.get("/search", params={"q": "garage", "mode": "sparse", "bank_id": "work"}).json()
    assert hits[0]["chunk"]["source_uri"] == "https://example.com/docs"


def test_pages_are_processed_when_apple_is_the_default_parser(tmp_path):
    pytest.importorskip("trafilatura")
    pipeline = DocumentPipeline(
        FileStore(tmp_path), FakeEmbedding(), QdrantIndex(QdrantClient(":memory:"), "docs"), "fake"
    )
    app = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, default_parser="apple"), pipeline))
    app.queue, app.registry = app.app.state.job_queue, app.app.state.registry
    use(app, Site({"https://example.com/": html("Install garage")}))
    _source_id, job = crawl(app)
    assert job["status"] == "completed", job["error"]
    assert (job["result"]["added"], job["result"]["failed"]) == (1, 0)


def test_depth_and_max_pages(app):
    pages = {
        "https://example.com/": html("Home", links=["/a", "/b", "https://other.com/x"]),
        "https://example.com/a": html("A", links=["/deep"]),
        "https://example.com/b": html("B", links=["/"]),
        "https://example.com/deep": html("Deep"),
    }
    site = use(app, Site(pages))
    crawl(app)
    assert site.fetched() == ["/"]
    for options, expected in (
        ({"max_depth": 1}, ["/", "/a", "/b"]),
        ({"max_depth": 2}, ["/", "/a", "/b", "/deep"]),
        ({"max_depth": 2, "max_pages": 2}, ["/", "/a"]),
    ):
        site.requests.clear()
        crawl(app, **options)
        assert site.fetched() == expected
    for bad in ({"max_depth": 4}, {"max_pages": 201}, {"max_pages": 0}, {"refresh_interval_hours": 0}):
        assert app.post("/sources/web", json={"url": "https://example.com/", **bad}).status_code == 422


def test_refresh_unchanged_changed_and_back(app):
    site = use(app, Site({"https://example.com/": html("Home", "alpha " + TEXT)}))
    source_id, _job = crawl(app)
    assert refresh(app, source_id)["result"]["unchanged"] == 1
    assert len(app.get("/documents").json()) == 1

    def versions():
        return {h["chunk"]["version"] for h in app.get("/search", params={"q": "garage", "mode": "sparse"}).json()}

    first = versions()
    site.pages["https://example.com/"] = html("Home", "beta " + TEXT)
    assert refresh(app, source_id)["result"]["updated"] == 1
    assert len({d["id"] for d in app.get("/documents").json()}) == 1
    second = versions()
    assert second != first
    # The page goes back to its old text: that version is the current one again.
    site.pages["https://example.com/"] = html("Home", "alpha " + TEXT)
    store, key = app.pipeline.store, next(iter(first))
    doc = next(d for d in store.documents() if d["version"] != key)
    store.put(f"documents/{doc['id']}/{doc['version']}/metadata.json", {**doc, "fetched_at": "2026-01-01T00:00:00Z"})
    assert refresh(app, source_id)["result"]["updated"] == 1
    assert versions() == first


def test_refresh_sends_validators_and_accepts_304(app):
    def home(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text=html("Home", links=["/a"]), headers={"content-type": "text/html", "etag": '"v1"'})

    site = use(app, Site({"https://example.com/": home, "https://example.com/a": html("A")}))
    source_id, _job = crawl(app, max_depth=1)
    site.pages["https://example.com/a"] = html("A", "new text " + TEXT)
    result = refresh(app, source_id)["result"]
    assert (result["unchanged"], result["updated"]) == (1, 1)  # links of the 304 page are still followed
    # A page the user trashed stays there, its links are still followed; once purged it is fetched in full again.
    home_url = f"/documents/{web_document_id('default', 'default', 'https://example.com/')}"
    app.delete(home_url)
    assert refresh(app, source_id)["result"]["unchanged"] == 2
    assert len({d["id"] for d in app.get("/documents").json()}) == 1
    app.delete(home_url, params={"purge": True})
    assert refresh(app, source_id)["result"]["unchanged"] == 2
    assert len({d["id"] for d in app.get("/documents").json()}) == 2


def test_page_missing_twice_is_deleted_and_new_pages_are_added(app):
    site = use(app, Site({"https://example.com/": html("Home", links=["/a"]), "https://example.com/a": html("A")}))
    source_id, _job = crawl(app, max_depth=1)
    site.pages["https://example.com/a"] = 404
    site.pages["https://example.com/"] = html("Home", links=["/b"])  # /a is no longer linked
    site.pages["https://example.com/b"] = html("B")
    result = refresh(app, source_id)["result"]
    assert (result["missing"], result["deleted"], result["added"]) == (1, 0, 1)
    assert len(app.get("/documents").json()) == 3
    assert refresh(app, source_id)["result"]["deleted"] == 1
    pages = app.get(f"/sources/{source_id}").json()["pages"]
    assert set(pages) == {"https://example.com/", "https://example.com/b"}
    assert {d["source_uri"] for d in app.get("/documents").json()} == set(pages)


def test_server_errors_do_not_count_as_missing(app):
    site = use(app, Site({"https://example.com/": html("Home")}))
    source_id, _job = crawl(app)
    site.pages["https://example.com/"] = 500
    for _ in range(3):
        assert refresh(app, source_id)["status"] == "failed"
    source = app.get(f"/sources/{source_id}").json()
    assert source["status"] == "failed" and "HTTP 500" in source["error"]
    assert len(app.get("/documents").json()) == 1


def test_failed_processing_is_retried_on_refresh(app, monkeypatch):
    use(app, Site({"https://example.com/": html("Home")}))

    def down(*_args):
        raise RuntimeError("vector index is down")

    with monkeypatch.context() as patch:
        patch.setattr(app.pipeline.index, "upsert", down)
        source_id, job = crawl(app)
        assert job["status"] == "failed"
    result = refresh(app, source_id)["result"]
    assert (result["unchanged"], result["failed"]) == (1, 0)
    assert app.get("/search", params={"q": "garage"}).json()


def test_root_redirect_sets_the_host(app):
    site = use(app, Site({
        "http://example.com/": redirect("https://other.com/"),
        "https://other.com/": html("Home", links=["/a", "https://example.com/z"]),
        "https://other.com/a": html("A"),
    }))
    source_id, _job = crawl(app, "http://example.com/", max_depth=1)
    assert set(app.get(f"/sources/{source_id}").json()["pages"]) == {"https://other.com/", "https://other.com/a"}
    assert len(site.fetched()) == 3


def test_create_checks_the_url_and_is_idempotent(app):
    use(app, Site({"https://example.com/": html("Home")}, {"intra.lan": ["10.0.0.1"]}))
    for url in ("http://intra.lan/", "ftp://example.com/", "https://unknown.example/"):
        response = app.post("/sources/web", json={"url": url})
        assert response.status_code == 422, response.text
    first = app.post("/sources/web", json={"url": "https://example.com/"}).json()
    again = app.post("/sources/web", json={"url": "https://example.com/?utm_source=x", "max_depth": 1}).json()
    assert again["source"]["id"] == first["source"]["id"] and again["job"]["id"] == first["job"]["id"]
    (source,) = app.get("/sources").json()
    assert source["max_depth"] == 1 and "pages" not in source


def test_update_and_delete(app):
    use(app, Site({"https://example.com/": html("Home")}))
    source_id, _job = crawl(app, tags=["a"])
    patched = app.patch(f"/sources/{source_id}", json={"refresh_interval_hours": 24}).json()
    assert patched["tags"] == ["a"] and patched["next_crawl_at"]
    assert app.patch(f"/sources/{source_id}", json={"refresh_interval_hours": None}).json()["next_crawl_at"] is None
    assert app.patch(f"/sources/{source_id}", json={"max_depth": 9}).status_code == 422
    other_id, _job = crawl(app, "https://example.com/?page=2")
    kept = app.delete(f"/sources/{other_id}").json()
    assert kept["deleted_documents"] == []
    removed = app.delete(f"/sources/{source_id}", params={"delete_documents": True}).json()
    assert len(removed["deleted_documents"]) == 1
    assert app.get("/sources").json() == [] and app.get("/documents").json() == []
    assert app.get(f"/sources/{source_id}").status_code == 404


def test_due_sources_are_crawled_once_per_interval(app):
    use(app, Site({"https://example.com/": html("Home")}))
    source_id, _job = crawl(app, refresh_interval_hours=1)
    schedule = app.queue.periodic[0]
    assert schedule(app.registry) == 0
    WebSourceStore(app.pipeline.store).update(source_id, next_crawl_at="2026-01-01T00:00:00Z")
    assert schedule(app.registry) == 1
    assert schedule(app.registry) == 0
    assert [j["status"] for j in run_jobs(app)] == ["completed"]


def test_work_loop_runs_jobs_until_stopped(app):
    use(app, Site({"https://example.com/": html("Home")}))
    source_id = app.post("/sources/web", json={"url": "https://example.com/"}).json()["source"]["id"]
    stop = threading.Event()
    thread = threading.Thread(target=app.queue.work, args=(app.registry, stop), kwargs={"poll_interval": 0.01})
    thread.start()
    deadline = threading.Event()
    for _ in range(500):
        if app.get(f"/sources/{source_id}").json()["status"] == "ready":
            break
        deadline.wait(0.01)
    stop.set()
    thread.join(5)
    assert not thread.is_alive()
    assert app.get(f"/sources/{source_id}").json()["status"] == "ready"


def test_crawl_uses_the_saved_processing_settings(app):
    use(app, Site({"https://example.com/": html("Home")}))
    app.put("/settings/features", json={"chunk_size": 300, "overlap": 0, "enrich": False})
    crawl(app)
    (doc,) = app.get("/documents").json()
    config = app.get(f"/runs/{doc['latest_run']['pipeline_run_id']}/manifest").json()["config"]
    assert PipelineConfig(**{k: config[k] for k in PipelineConfig.model_fields}).chunk_size == 300
    assert config["enrich"] is False


def test_mcp_ingest_url(app):
    use(app, Site({"https://example.com/": html("Home")}))

    def rpc(method, **params):
        return app.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers={"X-Memory-Bank": "work"}
        ).json()["result"]

    assert "document_ingest_url" in {t["name"] for t in rpc("tools/list")["tools"]}
    queued = rpc("tools/call", name="document_ingest_url", arguments={"url": "https://example.com/"})
    assert queued["structuredContent"]["bank"] == "work" and queued["isError"] is False
    run_jobs(app)
    assert [d["bank_id"] for d in app.get("/documents").json()] == ["work"]
    assert rpc("tools/call", name="document_ingest_url", arguments={"url": "http://127.0.0.1/"})["isError"] is True


def test_quota_stops_a_crawl_and_pages_cite_their_address(app):
    app.app.state.enterprise_store.update_tenant_limits("default", {"max_documents": 1})
    use(app, Site({"https://example.com/": html("Home", links=["/a"]), "https://example.com/a": html("A")}))
    source_id, job = crawl(app, max_depth=1)
    assert job["status"] == "failed" and "max_documents" in job["error"]
    source = app.get(f"/sources/{source_id}").json()
    assert source["status"] == "failed" and list(source["pages"]) == ["https://example.com/"]

    (hit,) = app.get("/search", params={"q": "garage", "mode": "sparse"}).json()
    assert hit["origin_url"] == "https://example.com/"


def test_s3_keeps_a_copy_of_sources(tmp_path):
    blobs = FakeS3().blobs()
    sources = WebSourceStore(FileStore(tmp_path, blobs))
    sources.save(WebSource(id="abc", root_url="https://example.com/"))
    assert blobs.sources()["abc"]["root_url"] == "https://example.com/"
    sources.delete("abc")
    assert blobs.sources() == {}


def test_refresh_retries_dense_index_for_sparse_ready_page(app, monkeypatch):
    use(app, Site({"https://example.com/": html("Home")}))

    def down(_texts):
        raise RuntimeError("embedding server is down")

    with monkeypatch.context() as patch:
        patch.setattr(app.pipeline.embedding, "embed", down)
        source_id, job = crawl(app)
        assert job["status"] == "completed"
        assert app.get("/search", params={"q": "garage", "mode": "sparse"}).json()
        assert app.get("/runs").json()[0]["dense_status"] == "unavailable"

    result = refresh(app, source_id)["result"]
    assert (result["unchanged"], result["failed"]) == (1, 0)
    assert app.get("/runs").json()[0]["dense_status"] == "completed"
    assert app.get("/search", params={"q": "garage", "mode": "dense"}).json()
