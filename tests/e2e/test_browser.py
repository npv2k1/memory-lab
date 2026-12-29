import json
import os
import re
import struct
import zlib
from uuid import uuid4


def open_app(page):
    """Load the home page and wait for the API; returns the errors the page raises from here on."""
    from playwright.sync_api import expect

    errors = []

    def on_console(message):
        if message.type == "error":
            errors.append(f"{message.text} {message.location.get('url', '')}")

    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", on_console)
    page.goto(os.getenv("E2E_BASE_URL", "http://localhost:4321"))
    expect(page.locator("#conn-label")).to_have_text("Đã kết nối API", timeout=15000)
    return errors


def nav(page, screen):
    page.locator(f"a.ds-nav-item[data-screen='{screen}']").click()


def choose_in_menu(page, button, item):
    """Open the menu of a list row and choose `item`.

    A screen shows its cached rows and replaces them when the reload answers, and a menu closes on scroll:
    either one can close a menu that was just opened, so open it again until the item takes the click.
    """
    from playwright.sync_api import Error

    for attempt in range(5):
        try:
            button.click(timeout=5000)
            page.get_by_role("menuitem", name=item).click(timeout=2000)
            return
        except Error:
            if attempt == 4:
                raise


def png_bytes(width=64, height=48):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    pixels = b"".join(b"\x00" + os.urandom(width * 3) for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


def test_document_upload_autoprocess_detail_and_ask_drawer(page):
    from playwright.sync_api import expect

    marker = uuid4().hex[:8]
    content = (
        f"# Quy trình vận hành {marker}\n\n"
        f"Memory Lab sử dụng PostgreSQL và Qdrant để lưu trữ chứng cứ gốc cho dự án {marker}. "
        f"Alice quản lý Memory Lab và kiểm tra dữ liệu hàng tuần.\n\n"
        f"## Hạ tầng triển khai\n\n"
        f"Hệ thống chạy trên Docker với quy trình nạp nguyên liệu tự động cho {marker}."
    )
    filename = f"tai-lieu-{marker}.md"

    errors = open_app(page)
    # Default landing screen is Hỏi (no 6 KPI clutter boxes)
    expect(page.locator("#screen-ask")).to_be_visible()

    # Switch to Chỉ mục & metadata and upload — auto-processes in background without clicking Process
    nav(page, "docs")
    expect(page.locator("#screen-docs")).to_be_visible()
    page.locator("#btn-pick-files").click()
    with page.expect_file_chooser() as chooser:
        page.locator("#doc-dropzone").click()
    chooser.value.set_files({"name": filename, "mimeType": "text/markdown", "buffer": content.encode("utf-8")})

    row = page.locator("#docs-list .doc-row").filter(has_text=filename)
    expect(row).to_be_visible(timeout=15000)
    expect(row).to_contain_text("Sẵn sàng", timeout=30000)

    # Open Document Reading Detail view (TOC + readable prose + entities)
    row.locator(".doc-main").click()
    expect(page.locator("#docs-detail-view")).to_be_visible()
    expect(page.locator("#doc-detail-title")).to_have_text(filename)
    expect(page.locator("#doc-detail-toc")).to_contain_text(f"Quy trình vận hành {marker}")
    expect(page.locator("#doc-detail-chunks")).to_contain_text("PostgreSQL")
    expect(page.locator("#doc-detail-entities")).to_contain_text("PostgreSQL")

    # Download original file from detail view
    with page.expect_download() as downloaded:
        page.locator("#doc-detail-download").click()
    assert downloaded.value.failure() is None
    assert open(downloaded.value.path(), "rb").read() == content.encode("utf-8")

    # Go to Hỏi, search unified knowledge, inspect highlighted snippet + Reading Drawer
    nav(page, "ask")
    page.locator("#ask-input").fill(f"PostgreSQL {marker}")
    page.locator("#ask-form button[type='submit']").click()

    first_card = page.locator("#ask-results-list .result-card").first
    expect(first_card).to_be_visible(timeout=15000)
    expect(first_card).to_contain_text(filename)
    expect(first_card.locator("mark").first).to_be_visible()
    expect(first_card.locator(".relevance-bars")).to_be_visible()

    # Click result card to open Right-hand Reading Drawer
    first_card.click()
    expect(page.locator("#reading-drawer")).to_be_visible()
    expect(page.locator("#drawer-body")).to_contain_text(f"dự án {marker}")
    page.locator("#btn-close-drawer").click()
    expect(page.locator("#reading-drawer")).to_be_hidden()
    assert errors == []


def test_memory_timeline_and_explore_topics_ego_table(page):
    from playwright.sync_api import expect

    marker = uuid4().hex[:8]
    errors = open_app(page)

    # Switch to Ký ức and store a memory using the clean top composer (options collapsed by default)
    nav(page, "memory")
    expect(page.locator("#memory-options-panel")).to_be_hidden()
    page.locator("#memory-input").fill(
        f"Alice quản lý Memory Lab và dùng PostgreSQL cho chiến dịch {marker}."
    )
    page.locator("#memory-form button[type='submit']").click()

    # Visual timeline grouped by Hôm nay (no raw JSON!)
    expect(page.locator("#memory-timeline")).to_contain_text("Hôm nay", timeout=15000)
    expect(page.locator("#memory-timeline")).to_contain_text(marker)

    # Click an entity chip in the memory card to jump directly into Tri thức -> Ego Graph
    card = page.locator("#memory-timeline .memory-card").filter(has_text=marker)
    card.locator("button.entity-chip").filter(has_text="Memory Lab").first.click()

    expect(page.locator("#screen-explore")).to_be_visible()
    expect(page.locator("#explore-view-ego")).to_be_visible()
    expect(page.locator("#ego-stage svg.ego-svg g.ego-node-group")).not_to_have_count(0, timeout=15000)
    expect(page.locator("#ego-inspector")).to_contain_text("Memory Lab")

    # Switch to Bản đồ chủ đề (Treemap)
    page.locator("[data-explore-view='topics']").click()
    expect(page.locator("#explore-view-topics")).to_be_visible()
    expect(page.locator("#topic-treemap-container .tm-tile").first).to_be_visible(timeout=15000)
    expect(page.locator("#topic-detail-panel")).to_contain_text("5 thực thể chính")

    # Switch to Bảng thực thể and check quoted evidence sentence
    page.locator("[data-explore-view='table']").click()
    expect(page.locator("#explore-view-table")).to_be_visible()
    # Uncheck clean filter in case marker-only test DB has 1 mention
    page.locator("#ent-table-clean").uncheck()
    expect(page.locator("#ent-table-body")).to_contain_text("PostgreSQL", timeout=15000)
    expect(page.locator("#ent-table-body")).to_contain_text("“")
    assert errors == []


def test_settings_embedding_dev_mode_and_document_delete(page):
    from playwright.sync_api import expect

    marker = uuid4().hex[:8]
    filename = f"del-{marker}.txt"
    errors = open_app(page)

    # Developer section is hidden by default
    expect(page.locator("#nav-dev-section")).to_be_hidden()

    # Open Cài đặt -> test Embedding connection + Save & Apply
    nav(page, "settings")
    expect(page.locator("#screen-settings")).to_be_visible()
    page.locator("#btn-emb-test").click()
    expect(page.locator("#emb-test-result")).to_contain_text("Kết nối thành công", timeout=15000)
    page.locator("#emb-settings-form button[type='submit']").click()
    expect(page.locator("#toast-rack")).to_contain_text("Embedding", timeout=10000)

    # Enable Developer Mode -> reveals Pipeline Inspector, Embedding Atlas, Eval
    page.locator("#dev-mode-toggle").click()
    expect(page.locator("#nav-dev-section")).to_be_visible()

    # Upload a document, wait for Sẵn sàng, then inspect in Pipeline Inspector and delete via ⋯ menu
    nav(page, "docs")
    page.locator("#doc-file-input").set_input_files(
        {
            "name": filename,
            "mimeType": "text/plain",
            "buffer": f"Kiểm thử xóa tài liệu và Pipeline Inspector cho {marker}.".encode("utf-8"),
        }
    )
    row = page.locator("#docs-list .doc-row").filter(has_text=filename)
    expect(row).to_contain_text("Sẵn sàng", timeout=30000)

    # Inspect chunks artifact in Pipeline Inspector
    nav(page, "dev-pipeline")
    expect(page.locator("#dev-runs-list")).to_contain_text(filename, timeout=15000)
    run_card = page.locator("#dev-runs-list .card").filter(has_text=filename).first
    run_card.get_by_role("button", name="chunks", exact=True).click()
    expect(page.locator("#dev-artifact-viewer")).to_contain_text(marker, timeout=10000)

    # Open Developer Embedding Atlas
    nav(page, "dev-atlas")
    expect(page.locator("#dev-atlas-canvas")).to_be_visible()

    # Open Developer Eval and create + run dataset
    nav(page, "dev-eval")
    page.locator("#eval-ds-name").fill(f"eval-{marker}")
    page.locator("#eval-ds-cases").fill(
        json.dumps([{"query": f"Pipeline Inspector {marker}", "relevant_substrings": [marker]}])
    )
    page.locator("#eval-dataset-form button[type='submit']").click()
    expect(page.locator("#eval-run-dataset")).to_contain_text(f"eval-{marker}", timeout=10000)
    page.locator("#eval-run-name").fill(f"run-{marker}")
    page.locator("#eval-run-form button[type='submit']").click()
    expect(page.locator("#eval-reports-list")).to_contain_text(f"run-{marker}", timeout=15000)

    # Delete the uploaded document via ⋯ overflow menu
    nav(page, "docs")
    row = page.locator("#docs-list .doc-row").filter(has_text=filename)
    expect(row).to_be_visible(timeout=10000)
    choose_in_menu(page, row.get_by_role("button", name=f"Thao tác với {filename}"), "Chuyển vào thùng rác")
    page.locator("dialog[open]").get_by_role("button", name="Chuyển vào thùng rác").click()
    expect(page.locator("#docs-list .doc-row").filter(has_text=filename)).to_have_count(0, timeout=15000)
    assert errors == []


def test_drive_folder_upload_preview_ask_trash_and_history(page):
    from playwright.sync_api import expect

    marker = uuid4().hex[:8]
    folder = f"Hồ sơ vận hành {marker}"
    note, picture = f"quy-trinh-{marker}.md", f"so-do-{marker}.png"
    text = f"# Sao lưu {marker}\n\nDữ liệu PostgreSQL được sao lưu lúc 2 giờ sáng cho dự án {marker}."

    errors = open_app(page)
    nav(page, "drive")
    expect(page.locator("#screen-drive")).to_be_visible()

    # Create a folder and open it
    page.locator("#drive-new-folder").click()
    page.get_by_label("Tên thư mục").fill(folder)
    page.locator("dialog[open]").get_by_role("button", name="Tạo").click()
    page.locator("#drive-body .ml-drive__folder a").filter(has_text=folder).click()
    expect(page.locator("#drive-title")).to_have_text(folder)
    expect(page).to_have_url(re.compile(r"#/tep/thu-muc/[^/?]+$"))
    folder_url = page.url

    # Upload a Markdown note and an image: only the note becomes searchable
    with page.expect_file_chooser() as chooser:
        page.locator("#drive-upload").click()
    chooser.value.set_files(
        [
            {"name": note, "mimeType": "text/markdown", "buffer": text.encode("utf-8")},
            {"name": picture, "mimeType": "image/png", "buffer": png_bytes()},
        ]
    )
    note_row = page.locator("#drive-body tr[data-file]").filter(has_text=note)
    picture_row = page.locator("#drive-body tr[data-file]").filter(has_text=picture)
    expect(note_row.locator(".ml-drive__c-state")).to_contain_text("Tìm được", timeout=30000)
    expect(picture_row.locator(".ml-drive__c-state")).to_have_text("Chỉ lưu trữ", timeout=15000)

    # The image opens in the preview and cannot be asked about
    picture_row.locator("a.ml-drive__name").click()
    expect(page.locator("#file-preview-title")).to_have_text(picture)
    expect(page.locator("#file-preview-body img").first).to_have_js_property("naturalWidth", 64, timeout=15000)
    expect(page.locator("#file-preview-aside").get_by_text("Hỏi về tệp này")).to_have_count(0)
    page.go_back()

    # The note opens in the preview; reload and back/forward keep the place
    note_row.locator("a.ml-drive__name").click()
    expect(page.locator("#file-preview-title")).to_have_text(note)
    expect(page.locator("#file-preview-body")).to_contain_text(f"dự án {marker}", timeout=15000)
    preview_url = page.url
    page.reload()
    expect(page.locator("#file-preview-title")).to_have_text(note, timeout=15000)
    expect(page).to_have_url(preview_url)
    page.go_back()
    expect(page.locator("#drive-title")).to_have_text(folder)
    expect(page).to_have_url(folder_url)
    page.reload()
    expect(page.locator("#drive-title")).to_have_text(folder, timeout=15000)
    page.go_forward()
    expect(page.locator("#file-preview-title")).to_have_text(note)

    # "Hỏi về tệp này" searches inside this file only
    page.locator("#file-preview-aside").get_by_role("link", name="Hỏi về tệp này").click()
    expect(page).to_have_url(re.compile(r"#/hoi\?pham-vi=tep&tep="))
    page.locator("#ask-input").fill(f"sao lưu PostgreSQL {marker}")
    page.locator("#ask-input").press("Enter")
    cards = page.locator("#ask-results-list .result-card")
    expect(cards.first).to_contain_text(note, timeout=15000)
    expect(cards.filter(has_not_text=note)).to_have_count(0)

    # Move the note to the trash, then restore it
    page.goto(folder_url)
    choose_in_menu(page, note_row.get_by_role("button", name=f"Thao tác với {note}"), "Chuyển vào thùng rác")
    expect(note_row).to_have_count(0, timeout=15000)
    expect(picture_row).to_be_visible()
    nav(page, "trash")
    trashed = page.locator("#trash-list .ml-row").filter(has_text=note)
    trashed.locator("[data-trash-restore]").click()
    expect(trashed).to_have_count(0, timeout=15000)
    page.goto(folder_url)
    expect(note_row.locator(".ml-drive__c-state")).to_contain_text("Tìm được", timeout=15000)
    assert errors == []


def test_api_key_survives_reload_until_removed(page):
    from playwright.sync_api import expect

    sent = []

    def forward(route):
        # The E2E server has no such key, so note it and pass the request on without it.
        headers = dict(route.request.headers)
        sent.append(headers.pop("x-api-key", None))
        route.continue_(headers=headers)

    page.route("**/api/**", forward)
    open_app(page)
    nav(page, "settings")
    key = page.locator("#api-key")
    expect(page.locator("#btn-forget-key")).to_be_hidden()
    key.fill("mlab_e2e_key")
    page.get_by_role("button", name="Lưu và kiểm tra kết nối").click()
    expect(page.locator("#btn-forget-key")).to_be_visible()
    expect(key).to_have_value("")  # never shown again

    sent.clear()
    page.reload()
    expect(page.locator("#conn-label")).to_have_text("Đã kết nối API", timeout=15000)
    assert sent and set(sent) == {"mlab_e2e_key"}

    # Saving the form with the key field left empty keeps the key.
    nav(page, "settings")
    sent.clear()
    with page.expect_response("**/api/health"):
        page.get_by_role("button", name="Lưu và kiểm tra kết nối").click()
    assert set(sent) == {"mlab_e2e_key"}

    # A different server must never receive it.
    page.locator("#api-endpoint").fill("/api/")
    sent.clear()
    with page.expect_response("**/api/health"):
        page.get_by_role("button", name="Lưu và kiểm tra kết nối").click()
    assert set(sent) == {"mlab_e2e_key"}  # only a trailing slash: the same server
    page.locator("#api-endpoint").fill("/api/other")
    sent.clear()
    with page.expect_response("**/api/other/health"):
        page.get_by_role("button", name="Lưu và kiểm tra kết nối").click()
    assert set(sent) == {None}

    page.locator("#api-endpoint").fill("/api")
    key.fill("mlab_e2e_key")
    page.get_by_role("button", name="Lưu và kiểm tra kết nối").click()
    page.locator("#btn-forget-key").click()
    expect(page.locator("#btn-forget-key")).to_be_hidden()
    sent.clear()
    page.reload()
    expect(page.locator("#conn-label")).to_have_text("Đã kết nối API", timeout=15000)
    assert sent and set(sent) == {None}


def test_html_original_is_saved_not_run_where_the_key_is_stored(page):
    """A blob: page has this origin, so a script in an uploaded HTML file could read the saved key."""

    def forward(route):
        if route.request.url.endswith("/evil"):
            return route.fulfill(content_type="text/html", body="<script>opener.stolen = localStorage.mlab_api_key</script>")
        route.continue_(headers={k: v for k, v in route.request.headers.items() if k != "x-api-key"})

    page.route("**/api/**", forward)
    open_app(page)
    nav(page, "settings")
    page.locator("#api-key").fill("mlab_e2e_key")
    page.get_by_role("button", name="Lưu và kiểm tra kết nối").click()
    page.locator("#btn-forget-key").wait_for()
    page.evaluate(
        "document.body.insertAdjacentHTML('beforeend',"
        "'<a id=evil data-source-link target=_blank href=/api/evil style=\"position:fixed;top:0;left:0;z-index:9999\">x</a>')"
    )
    with page.expect_download() as download:
        page.locator("#evil").click()
    assert download.value.url.startswith("blob:")
    assert page.evaluate("window.stolen") is None
