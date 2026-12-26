"""Chụp lại các màn của luồng demo Memory Lab.

Cần: app chạy ở BASE_URL (mặc định http://localhost:4321) trên dữ liệu trống,
trang web mẫu phục vụ ở SITE_URL, và API bật WEB_ALLOW_PRIVATE=true nếu SITE_URL là localhost.

    uv run --no-sync python demo/capture.py
"""
import os
import re
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parent
SAMPLES = ROOT / "sample-data"
OUT = Path(os.getenv("DEMO_OUT", ROOT / "screenshots"))
BASE_URL = os.getenv("BASE_URL", "http://localhost:4321")
SITE_URL = os.getenv("SITE_URL", "http://127.0.0.1:8090/index.html")
CHROMIUM = os.getenv("CHROMIUM_PATH") or None
BANK = "giao-hang"

# Ẩn thanh công cụ dev của Astro và các thông báo nổi để ảnh gọn.
HIDE_OVERLAYS = "astro-dev-toolbar, #toast-rack { display: none !important; }"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=CHROMIUM,
            args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader", "--in-process-gpu"],
        )
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="vi-VN", timezone_id="Asia/Ho_Chi_Minh")
        page.set_default_timeout(30000)
        run(page)
        browser.close()


def shot(page, name: str, full_page: bool = False) -> None:
    page.add_style_tag(content=HIDE_OVERLAYS)
    page.wait_for_timeout(600)
    page.screenshot(path=str(OUT / f"{name}.png"), full_page=full_page)
    print("saved", name)


def nav(page, screen: str) -> None:
    page.locator(f"a.ds-nav-item[data-screen='{screen}']").click()
    expect(page.locator(f"#screen-{screen}")).to_be_visible()


def run(page) -> None:
    page.goto(BASE_URL)
    expect(page.locator("#conn-label")).to_have_text("Đã kết nối API", timeout=15000)
    shot(page, "01-trang-chu-trong")

    # Chỉ mục & metadata: tải 4 tệp mẫu vào bank giao-hang
    nav(page, "docs")
    page.locator("#btn-pick-files").click()
    page.locator("#upload-bank").fill(BANK)
    page.locator("#upload-tags").fill("vận hành, nội bộ")
    shot(page, "02-tai-lieu-truoc-khi-tai-len")
    files = sorted(p for p in SAMPLES.iterdir() if p.is_file())
    with page.expect_file_chooser() as chooser:
        page.locator("#doc-dropzone").click()
    chooser.value.set_files([str(p) for p in files])
    for p in files:
        row = page.locator("#docs-list .doc-row").filter(has_text=p.name)
        expect(row).to_contain_text("Sẵn sàng", timeout=60000)
    shot(page, "03-tai-lieu-da-xu-ly")

    # Chi tiết một tài liệu
    page.locator("#docs-list .doc-row").filter(has_text="so-tay-van-hanh.md").locator(".doc-main").click()
    expect(page.locator("#docs-detail-view")).to_be_visible()
    expect(page.locator("#doc-detail-chunks")).to_contain_text("NATS")
    shot(page, "04-chi-tiet-tai-lieu")
    nav(page, "docs")

    # Tệp: cùng các tệp đó trong kho, và xem trước một tệp
    nav(page, "drive")
    expect(page.locator("#drive-space")).to_contain_text("Không gian", timeout=15000)
    page.locator("#drive-space").click()
    page.get_by_role("menuitem").filter(has_text=re.compile("giao.hang", re.I)).click()
    expect(page.locator("#drive-body tr[data-file]")).to_have_count(len(files), timeout=15000)
    shot(page, "23-tep")
    page.locator("#drive-body tr[data-file]").filter(has_text="so-tay-van-hanh.md").locator("a.ml-drive__name").click()
    expect(page.locator("#file-preview-body")).to_contain_text("NATS", timeout=15000)
    shot(page, "24-xem-truoc-tep")
    page.go_back()  # màn xem trước không có thanh bên
    nav(page, "docs")

    # Nạp trang web
    page.locator("#btn-toggle-web-form").click()
    page.locator("#web-url").fill(SITE_URL)
    page.locator("#web-depth").select_option("1")
    page.locator("#web-max-pages").fill("10")
    page.locator("#web-bank").fill(BANK)
    page.locator("#web-tags").fill("tài xế, hướng dẫn")
    shot(page, "05-nap-trang-web")
    page.locator("button[form='web-source-form']").click()
    expect(page.locator("#web-sources")).to_be_visible(timeout=20000)
    web_rows = page.locator("#docs-list .doc-row").filter(has_text="giao-that-bai")
    expect(web_rows.first).to_contain_text("Sẵn sàng", timeout=90000)
    page.wait_for_timeout(2000)
    page.locator("[data-docs-source='web']").click()
    shot(page, "06-nguon-web-va-trang-da-nap")
    page.locator("[data-docs-source='']").click()

    # Ký ức
    nav(page, "memory")
    for text in (
        "Minh Anh chốt dùng Redis Cluster 3 node cho Dispatch Service trước ngày 15/01.",
        "Quốc Bảo nhắc: kiểm tra khôi phục bản sao lưu PostgreSQL vào thứ Hai đầu tháng.",
        "Thu Hà đang viết cảnh báo độ trễ consumer NATS vượt 10 giây cho Dispatch Service.",
    ):
        page.locator("#memory-input").fill(text)
        page.locator("#memory-form button[type='submit']").click()
        expect(page.locator("#memory-timeline")).to_contain_text(text[:30], timeout=15000)
    shot(page, "07-ky-uc-dong-thoi-gian")

    # Hỏi: tìm kiếm hợp nhất có bộ lọc
    nav(page, "ask")
    page.reload()
    expect(page.locator("#conn-label")).to_have_text("Đã kết nối API", timeout=15000)
    shot(page, "08-trang-chu-co-du-lieu")
    page.locator("#ask-input").fill("Redis Dispatch Service xử lý sự cố")
    page.locator("#ask-form button[type='submit']").click()
    expect(page.locator("#ask-results-list .result-card").first).to_be_visible(timeout=20000)
    shot(page, "09-tim-kiem-ket-qua")
    page.locator("#ask-more-filters").click()
    page.get_by_role("menuitem", name="Bank…").click()
    page.get_by_role("menuitem", name=BANK, exact=True).click()
    page.locator("[data-ask-scope='documents']").click()
    page.wait_for_timeout(1500)
    expect(page.locator("#ask-results-list .result-card").first).to_be_visible(timeout=20000)
    shot(page, "10-tim-kiem-loc-bank-tai-lieu")
    page.locator("#ask-results-list .result-card").first.click()
    expect(page.locator("#reading-drawer")).to_be_visible()
    shot(page, "11-trich-dan-nguon")
    page.locator("#btn-close-drawer").click()

    # Khám phá
    nav(page, "explore")
    page.locator("[data-explore-view='topics']").click()
    expect(page.locator("#topic-treemap-container .tm-tile").first).to_be_visible(timeout=20000)
    shot(page, "12-kham-pha-ban-do-chu-de")
    page.locator("[data-explore-view='ego']").click()
    page.locator("#ego-entity-input").fill("Dispatch Service")
    page.locator("#ego-search-form").evaluate("f => f.requestSubmit()")
    expect(page.locator("#ego-stage g.ego-node-group").first).to_be_visible(timeout=20000)
    shot(page, "13-kham-pha-do-thi-thuc-the")
    page.locator("[data-explore-view='table']").click()
    page.locator("#ent-table-clean").uncheck()
    expect(page.locator("#ent-table-body tr").first).to_be_visible(timeout=15000)
    shot(page, "14-kham-pha-bang-thuc-the")

    # Cài đặt: chiến lược và dung lượng
    nav(page, "settings")
    page.locator("#feat-search-mode").evaluate("el => el.closest('.ml-group').scrollIntoView({block: 'center'})")
    shot(page, "15-cai-dat-chien-luoc")
    page.locator("#storage-summary").evaluate("el => el.closest('.ml-group').scrollIntoView({block: 'center'})")
    expect(page.locator("#storage-summary")).not_to_have_text("Đang tải…", timeout=15000)
    shot(page, "16-cai-dat-dung-luong")

    # Thùng rác và khôi phục
    nav(page, "docs")
    row = page.locator("#docs-list .doc-row").filter(has_text="bien-ban-hop-sprint-12.txt")
    # Danh sách vẽ lại sau khi tải, và menu đóng khi trang cuộn: cuộn tới nút và chờ yên rồi mới mở.
    row.locator("[data-menu]").scroll_into_view_if_needed()
    page.wait_for_timeout(1000)
    row.locator("[data-menu]").click()
    page.get_by_role("menuitem", name="Chuyển vào thùng rác").click()
    page.locator("dialog[open]").get_by_role("button", name="Chuyển vào thùng rác").click()
    expect(page.locator("#docs-list .doc-row").filter(has_text="bien-ban-hop-sprint-12.txt")).to_have_count(0, timeout=15000)
    nav(page, "trash")
    expect(page.locator("#trash-list")).to_contain_text("bien-ban-hop-sprint-12.txt", timeout=15000)
    shot(page, "17-thung-rac")
    page.locator("[data-trash-restore]").first.click()
    expect(page.locator("#trash-list [data-trash-restore]")).to_have_count(0, timeout=15000)
    nav(page, "docs")
    expect(page.locator("#docs-list .doc-row").filter(has_text="bien-ban-hop-sprint-12.txt")).to_be_visible(timeout=15000)
    shot(page, "18-da-khoi-phuc")

    # Chế độ nhà phát triển
    nav(page, "settings")
    page.locator("#dev-mode-toggle").click()
    expect(page.locator("#nav-dev-section")).to_be_visible()
    nav(page, "dev-pipeline")
    run_card = page.locator("#dev-runs-list .card").filter(has_text="so-tay-van-hanh.md").first
    expect(run_card).to_be_visible(timeout=15000)
    run_card.get_by_role("button", name="chunks", exact=True).click()
    expect(page.locator("#dev-artifact-viewer")).to_contain_text("NATS", timeout=10000)
    shot(page, "19-pipeline-inspector")
    nav(page, "dev-atlas")
    expect(page.locator("#dev-atlas-canvas")).to_be_visible()
    page.wait_for_timeout(3000)
    shot(page, "20-embedding-atlas")
    nav(page, "dev-eval")
    page.locator("#eval-ds-name").fill("giao-hang-co-ban")
    page.locator("#eval-ds-cases").fill(
        '[{"query": "Redis đầy thì làm gì", "relevant_substrings": ["maxmemory"]},'
        ' {"query": "sao lưu PostgreSQL lúc mấy giờ", "relevant_substrings": ["2 giờ sáng"]},'
        ' {"query": "tài xế có bao lâu để nhận đơn", "relevant_substrings": ["30 giây"]}]'
    )
    page.locator("#eval-dataset-form button[type='submit']").click()
    expect(page.locator("#eval-run-dataset")).to_contain_text("giao-hang-co-ban", timeout=10000)
    page.locator("#eval-run-name").fill("hybrid-mac-dinh")
    page.locator("#eval-run-form button[type='submit']").click()
    expect(page.locator("#eval-reports-list")).to_contain_text("hybrid-mac-dinh", timeout=30000)
    shot(page, "21-thu-nghiem-eval")
    nav(page, "dev-logs")
    page.wait_for_timeout(1500)
    shot(page, "22-action-log")


if __name__ == "__main__":
    main()
