"""An expense draft from an invoice, written to ezBookkeeping only on confirmation (UC8).

The book is always a fake behind ``httpx.MockTransport``: no test ever reaches a real one.
"""

import json
import subprocess
import sys
import threading
from datetime import datetime
from functools import partial

import httpx
import pytest
from apple_fixtures import png
from test_insights import (
    ADMIN, INVOICE_FIELDS, NOBODY, READ_ONLY, FakeLLM, add, build, invoice, ok, read, reprocess, work,
)

from memory_lab.observability import action_log
from memory_lab.providers.ezbookkeeping import EzBookkeepingClient

TOKEN = "fake-book-token-7f3a"
URL = "http://ezbk.test:8080/"
ON = {"ezbookkeeping_base_url": URL, "ezbookkeeping_token": TOKEN,
      "ezbookkeeping_account_id": "11", "ezbookkeeping_category_id": "201"}

ACCOUNTS = [
    {"id": "11", "name": "Tiền mặt", "type": 1, "currency": "VND", "hidden": False},
    {"id": "12", "name": "Ví USD", "type": 1, "currency": "USD", "hidden": False},
    {"id": "13", "name": "Đã ẩn", "type": 1, "currency": "VND", "hidden": True},
    {"id": "14", "name": "Ngân hàng", "type": 2, "currency": "---", "hidden": False, "subAccounts": [
        {"id": "141", "name": "Thanh toán", "type": 1, "currency": "VND", "hidden": False},
    ]},
]
CATEGORIES = {"2": [{"id": "20", "name": "Ăn uống", "type": 2, "hidden": False, "subCategories": [
    {"id": "201", "name": "Ăn trưa", "type": 2, "hidden": False},
    {"id": "202", "name": "Ẩn", "type": 2, "hidden": True},
]}]}


class FakeBook:
    """ezBookkeeping's three endpoints. ``mode`` decides what happens to the next additions."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.written: list[dict] = []
        self.mode = "ok"
        self.gate: threading.Event | None = None  # additions wait here
        self.entered = threading.Event()

    def __call__(self, request):
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["x-timezone-offset"] == "420"
        self.requests.append(request)
        path = request.url.path
        if path == "/api/v1/accounts/list.json":
            return self._ok(ACCOUNTS)
        if path == "/api/v1/transaction/categories/list.json":
            return self._ok(CATEGORIES)
        assert path == "/api/v1/transactions/add.json" and request.method == "POST"
        self.entered.set()
        if self.gate:
            assert self.gate.wait(10)
        if self.mode == "connect":
            raise httpx.ConnectError("refused", request=request)
        if self.mode == "reject":
            return httpx.Response(400, json={"success": False, "errorCode": 200000, "errorMessage": "bad"})
        if self.mode == "broken":
            return httpx.Response(500, json={"success": False, "errorCode": 100001, "errorMessage": "db"})
        if self.mode == "crash":
            raise RuntimeError("the process dies here")
        self.written.append(json.loads(request.content))
        if self.mode == "timeout":  # written, but the answer never arrives
            raise httpx.ReadTimeout("slow", request=request)
        return self._ok({"id": f"tx{len(self.written)}"})

    @staticmethod
    def _ok(result):
        return httpx.Response(200, json={"success": True, "result": result})

    @property
    def sends(self):
        return sum(r.method == "POST" for r in self.requests)


def connect(app, book):
    app.app.state.ezbookkeeping = partial(EzBookkeepingClient.from_settings, transport=httpx.MockTransport(book))
    app.book = book
    return app


def world(tmp_path, *, fields=None, doc_type="hoa_don", annotations=None, **settings):
    fake = FakeLLM(annotations or invoice(), doc_type=doc_type, fields=INVOICE_FIELDS if fields is None else fields)
    app = connect(build(tmp_path, fake, **{**ON, **settings}), FakeBook())
    app.doc = add(app, "hoa-don.png", png())
    work(app)
    return app


def url(doc, tail=""):
    return f"/drive/files/{doc['id']}/expense{tail}"


def state(app, who=None, doc=None):
    return ok(app.get(url(doc or app.doc), headers=who or app.owner))


def draft(app, who=None):
    return ok(app.get(url(app.doc, "/draft"), headers=who or app.owner))


def values(app, **changes):
    return {"version": app.doc["version"], "amount": 125000, "date": "2026-03-15", "seller": "Công ty Sao Mai",
            "note": "Văn phòng phẩm", "account_id": "11", "category_id": "201", **changes}


def confirm(app, who=None, **changes):
    return app.post(url(app.doc), json=values(app, **changes), headers=who or app.owner)


def resolve(app, action, attempt=1, who=None):
    body = {"version": app.doc["version"], "attempt": attempt, "action": action}
    return app.post(url(app.doc, "/resolve"), json=body, headers=who or app.owner)


def newer_version(app):
    """Upload and analyse another version of ``app.doc``."""
    newer = ok(app.post(
        f"/drive/files/{app.doc['id']}/versions",
        files={"file": ("hoa-don.png", png(201, 100))}, headers=app.owner,
    ), 201)
    app.doc = {**app.doc, "version": newer["version"]}
    reprocess(app, app.doc)
    work(app)


@pytest.mark.parametrize("settings", [
    {"ezbookkeeping_base_url": "", "ezbookkeeping_token": ""},
    {"ezbookkeeping_token": ""},
    {"ezbookkeeping_base_url": ""},
])
def test_without_url_and_token_the_feature_is_off(tmp_path, settings):
    app = world(tmp_path, **settings)
    assert state(app) == {"available": False, "version": app.doc["version"], "record": None}
    assert app.get(url(app.doc, "/draft"), headers=app.owner).status_code == 409
    assert confirm(app).status_code == 409
    assert app.book.requests == []


def test_the_draft_only_reads_the_book_and_shows_the_source(tmp_path):
    app = world(tmp_path)
    assert state(app)["available"] and app.book.requests == []
    found = draft(app)
    assert found["values"] == {"amount": 125000, "date": "2026-03-15", "seller": "Công ty Sao Mai",
                               "note": "hoa-don.png", "account_id": "11", "category_id": "201"}
    assert found["source"]["total"] == {"value": 125000, "in_source": True, "page": 1}
    assert found["source"]["date"]["value"] == "2026-03-15" and found["needs_review"] == []
    # Only visible đồng accounts and visible expense sub-categories can be chosen.
    assert found["accounts"] == [{"id": "11", "name": "Tiền mặt"}, {"id": "141", "name": "Ngân hàng › Thanh toán"}]
    assert found["categories"] == [{"id": "201", "name": "Ăn uống › Ăn trưa"}]
    assert [r.method for r in app.book.requests] == ["GET", "GET"] and app.book.written == []


def test_a_default_that_is_not_in_the_book_is_not_preselected(tmp_path):
    app = world(tmp_path, ezbookkeeping_account_id="12", ezbookkeeping_category_id="")
    chosen = draft(app)["values"]
    assert (chosen["account_id"], chosen["category_id"]) == ("", "")


def test_confirming_writes_one_transaction_however_often_it_is_asked(tmp_path):
    app = world(tmp_path)
    record = ok(confirm(app))["record"]
    assert (record["state"], record["amount"], record["account_name"]) == ("recorded", 125000, "Tiền mặt")
    sent = app.book.written[0]
    noon = int(datetime.fromisoformat("2026-03-15T12:00:00+07:00").timestamp())
    assert sent == {
        "type": 3, "categoryId": "201", "sourceAccountId": "11", "sourceAmount": 12500000, "time": noon,
        "utcOffset": 420, "comment": "Công ty Sao Mai · Văn phòng phẩm", "clientSessionId": sent["clientSessionId"],
    }
    assert sent["clientSessionId"]
    for amount in (125000, 999):
        assert ok(confirm(app, amount=amount))["record"] == record
    assert app.book.sends == 1 and state(app)["record"] == record


def test_two_clicks_at_once_send_once(tmp_path):
    app = world(tmp_path)
    app.book.gate = threading.Event()
    first: list = []
    thread = threading.Thread(target=lambda: first.append(confirm(app)))
    thread.start()
    assert app.book.entered.wait(10)
    second = confirm(app)
    assert second.status_code == 409 and state(app)["record"]["state"] == "sending"
    assert resolve(app, "resend").status_code == 409
    app.book.gate.set()
    thread.join(10)
    assert ok(first[0])["record"]["state"] == "recorded" and app.book.sends == 1


def test_another_process_holding_the_send_blocks_this_one(tmp_path):
    app = world(tmp_path)
    holder = subprocess.Popen(
        [sys.executable, "-c", (
            "import sys, pathlib\n"
            "from memory_lab.storage.filesystem.store import FileStore\n"
            "with FileStore(pathlib.Path(sys.argv[1])).lock(sys.argv[2]):\n"
            "    print('held', flush=True); sys.stdin.read()\n"
        ), str(tmp_path), f"expense_{app.doc['id']}"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        assert confirm(app).status_code == 409 and app.book.sends == 0
    finally:
        holder.communicate("", timeout=10)
    assert ok(confirm(app))["record"]["state"] == "recorded" and app.book.sends == 1


@pytest.mark.parametrize("mode", ["timeout", "broken"])
def test_an_unknown_outcome_is_never_sent_again_by_itself(tmp_path, mode):
    app = world(tmp_path)
    app.book.mode = mode
    record = ok(confirm(app))["record"]
    assert (record["state"], record["attempt"]) == ("unknown", 1)
    app.book.mode = "ok"
    assert ok(confirm(app))["record"]["state"] == "unknown" and app.book.sends == 1
    done = ok(resolve(app, "recorded"))["record"]
    assert (done["state"], done["manual"]) == ("recorded", True)
    assert resolve(app, "resend").status_code == 409 and app.book.sends == 1


def test_sending_again_is_a_choice_with_the_same_session_id(tmp_path):
    app = world(tmp_path)
    app.book.mode = "timeout"
    ok(confirm(app))
    record = ok(resolve(app, "resend"))["record"]
    assert (record["state"], record["attempt"]) == ("unknown", 2)
    # A second tab still shows the first attempt: its button does nothing.
    assert resolve(app, "resend", attempt=1).status_code == 409 and app.book.sends == 2
    app.book.mode = "connect"  # still cannot tell about the earlier ones
    assert ok(resolve(app, "resend", attempt=2))["record"]["state"] == "unknown"
    app.book.mode = "ok"
    assert ok(resolve(app, "resend", attempt=3))["record"]["state"] == "recorded"
    assert len({sent["clientSessionId"] for sent in app.book.written}) == 1


@pytest.mark.parametrize("mode", ["reject", "connect", "broken"])
def test_nothing_after_an_unknown_outcome_makes_it_certainly_unwritten(tmp_path, mode):
    """The first attempt may be in the book, whatever happens to the ones after it."""
    app = world(tmp_path)
    app.book.mode = "timeout"
    ok(confirm(app))
    app.book.mode = mode
    assert ok(resolve(app, "resend"))["record"]["state"] == "unknown"
    app.book.mode = "ok"
    assert ok(confirm(app))["record"]["state"] == "unknown"
    assert app.book.sends == 2 and len(app.book.written) == 1
    newer_version(app)
    assert draft(app)["previous"] == [{"state": "unknown", "amount": 125000, "date": "2026-03-15"}]
    assert confirm(app).status_code == 409 and app.book.sends == 2


def test_a_crash_after_sending_leaves_an_unknown_outcome_after_a_restart(tmp_path):
    app = world(tmp_path)
    app.book.mode = "crash"
    with pytest.raises(RuntimeError):
        confirm(app)
    again = connect(build(tmp_path, FakeLLM(), **ON), app.book)
    again.doc = app.doc
    again.book.mode = "ok"
    owner = {"X-Admin-Secret": "s3cret"}
    assert state(again, owner)["record"]["state"] == "unknown"
    assert ok(confirm(again, owner))["record"]["state"] == "unknown" and again.book.sends == 1


@pytest.mark.parametrize("mode", ["connect", "reject"])
def test_what_certainly_was_not_written_can_be_tried_again(tmp_path, mode):
    app = world(tmp_path)
    app.book.mode = mode
    record = ok(confirm(app))["record"]
    assert record["state"] == "failed" and record["error"]
    app.book.mode = "ok"
    record = ok(confirm(app, amount=130000))["record"]
    assert (record["state"], record["amount"], len(app.book.written)) == ("recorded", 130000, 1)


def test_a_record_that_needs_review_wants_the_confirmed_amount(tmp_path):
    app = world(tmp_path, fields={**INVOICE_FIELDS, "items": INVOICE_FIELDS["items"][:1]})
    found = draft(app)
    assert "total_mismatch" in found["needs_review"]
    assert confirm(app, amount=130000).status_code == 409
    assert confirm(app, amount=130000, confirmed_amount=125000).status_code == 409
    assert app.book.sends == 0
    assert ok(confirm(app, amount=130000, confirmed_amount=130000))["record"]["state"] == "recorded"


@pytest.mark.parametrize(("changes", "reason"), [
    ({"currency": "USD"}, "foreign_currency"),
    ({"currency": None}, "foreign_currency"),
    ({"fields": {}}, "missing_total"),
    ({"fields": {"total": {"value": None, "raw": "1.2.3", "in_source": False, "page": None}}}, "missing_total"),
    ({"needs_review": ["partial"]}, "partial"),
])
def test_without_a_sure_dong_total_the_amount_must_be_confirmed(tmp_path, changes, reason):
    """The server decides this from the record itself, whatever list of reasons it carries."""
    app = world(tmp_path)
    key = f"drive/insights/{app.doc['id']}-{app.doc['version']}.json"
    store = app.pipeline.store
    store.put(key, {**store.get(key), **changes})
    assert reason in draft(app)["needs_review"]
    assert confirm(app).status_code == 409
    assert confirm(app, confirmed_amount=1).status_code == 409
    assert app.book.sends == 0
    assert ok(confirm(app, confirmed_amount=125000))["record"]["state"] == "recorded"


def test_a_foreign_invoice_is_written_only_with_a_confirmed_dong_amount(tmp_path):
    fake = FakeLLM(doc_type="hoa_don", fields={"total": 120, "date": "2026-03-15", "items": []})
    app = connect(build(tmp_path, fake, **ON), FakeBook())
    app.doc = add(app, "usd.md", "Invoice of 15/03/2026. Total due: $120. Thank you for your business.".encode())
    work(app)
    assert draft(app)["values"]["amount"] is None
    assert confirm(app, amount=3_000_000).status_code == 409 and app.book.sends == 0
    assert ok(confirm(app, amount=3_000_000, confirmed_amount=3_000_000))["record"]["state"] == "recorded"


def test_a_foreign_amount_or_a_bad_date_is_left_to_the_user(tmp_path):
    fields = {"total": 120, "date": "31/02/2026", "items": []}
    note_ = "Hóa đơn ngày 31/02/2026. Total due: $120. Thank you for your business."
    fake = FakeLLM(doc_type="hoa_don", fields=fields)
    app = connect(build(tmp_path, fake, **ON), FakeBook())
    app.doc = add(app, "usd.md", note_.encode())
    work(app)
    found = draft(app)
    assert (found["values"]["amount"], found["values"]["date"]) == (None, "")
    assert found["source"]["total"]["currency"] == "USD" and "foreign_currency" in found["needs_review"]


@pytest.mark.parametrize("changes", [
    {"amount": 0}, {"amount": -5}, {"amount": 12.5}, {"amount": "125000"}, {"amount": None},
    {"amount": 10_000_000_000_000}, {"date": ""}, {"date": "31/02/2026"}, {"date": "1999-12-31"},
    {"date": "2999-01-01"}, {"account_id": "12"}, {"account_id": "13"}, {"account_id": "14"},
    {"category_id": "20"}, {"category_id": "202"}, {"category_id": ""}, {"seller": "x" * 200, "note": "y" * 100},
    {"surprise": 1},
])
def test_the_server_checks_every_value_again(tmp_path, changes):
    app = world(tmp_path)
    assert confirm(app, **changes).status_code == 422, changes
    assert app.book.sends == 0 and state(app)["record"] is None


def test_a_form_post_from_another_site_is_refused(tmp_path):
    app = world(tmp_path)
    headers = {**app.owner, "Content-Type": "text/plain"}
    assert app.post(url(app.doc), content=json.dumps(values(app)), headers=headers).status_code == 422
    assert app.book.sends == 0


def test_only_an_editor_of_the_file_in_the_default_tenant_may_write(tmp_path):
    app = world(tmp_path)
    assert not state(app, app.viewer)["available"]
    assert confirm(app, app.viewer).status_code == 403
    access = f"/drive/files/{app.doc['id']}/access"
    ok(app.put(access, json={"access": READ_ONLY}, headers=app.owner))
    assert not state(app, app.other)["available"]
    assert app.get(url(app.doc, "/draft"), headers=app.other).status_code == 403
    assert confirm(app, app.other).status_code == 403
    ok(app.put(access, json={"access": NOBODY}, headers=app.owner))
    assert app.get(url(app.doc), headers=app.other).status_code == 404
    assert confirm(app, app.other).status_code == 404
    assert app.book.requests == []


def test_another_tenant_has_no_book(tmp_path):
    app = world(tmp_path)
    ok(app.post("/admin/tenants", json={"id": "acme", "name": "Acme"}, headers=ADMIN), 201)
    acme = {**ADMIN, "X-Tenant-ID": "acme"}
    doc = add(app, "hoa-don.png", png(), acme)
    work(app)
    assert not state(app, acme, doc)["available"]
    assert app.get(url(doc, "/draft"), headers=acme).status_code == 403
    body = {**values(app), "version": doc["version"]}
    assert app.post(url(doc), json=body, headers=acme).status_code == 403
    assert app.book.requests == []


def test_only_invoices_and_receipts_of_the_current_version(tmp_path):
    app = world(tmp_path, doc_type="hop_dong", fields={"total": 125000})
    assert not state(app)["available"]
    assert confirm(app).status_code == 409 and app.book.sends == 0


def test_a_new_version_of_a_recorded_file_warns_first(tmp_path):
    app = world(tmp_path)
    ok(confirm(app))
    newer = ok(app.post(
        f"/drive/files/{app.doc['id']}/versions", files={"file": ("hoa-don.png", png(201, 100))}, headers=app.owner
    ), 201)
    assert confirm(app).status_code == 409  # the draft was of the old version
    app.doc = {**app.doc, "version": newer["version"]}
    reprocess(app, app.doc)
    work(app)
    assert draft(app)["previous"] == [{"state": "recorded", "amount": 125000, "date": "2026-03-15"}]
    assert confirm(app).status_code == 409 and app.book.sends == 1
    assert ok(confirm(app, acknowledge_previous=True))["record"]["state"] == "recorded"
    assert len({sent["clientSessionId"] for sent in app.book.written}) == 2


def test_purging_removes_the_local_record_and_leaves_the_book(tmp_path):
    app = world(tmp_path)
    ok(confirm(app))
    records = app.pipeline.store.path("drive/expenses")
    assert len(list(records.glob("*.json"))) == 1
    ok(app.delete(f"/documents/{app.doc['id']}", headers=app.owner))
    assert len(list(records.glob("*.json"))) == 1  # trash keeps it
    sent = len(app.book.requests)
    ok(app.delete(f"/documents/{app.doc['id']}", params={"purge": True}, headers=app.owner))
    assert list(records.glob("*.json")) == [] and len(app.book.requests) == sent


@pytest.mark.parametrize("token", [TOKEN, f"{TOKEN}\nx", f"{TOKEN}é"])
def test_the_token_stays_out_of_answers_records_and_logs(tmp_path, token, caplog):
    app = world(tmp_path, ezbookkeeping_token=token)
    app.book.mode = "reject"
    with caplog.at_level("DEBUG"):
        first = app.get(url(app.doc, "/draft"), headers=app.owner)
        answers = [app.get(url(app.doc), headers=app.owner).text, first.text, confirm(app).text]
    assert first.status_code == (200 if token == TOKEN else 502)
    assert (app.book.sends == 1) if token == TOKEN else (app.book.requests == [])
    stored = "".join(p.read_text() for p in app.pipeline.store.path("drive").rglob("*.json"))
    logged = json.dumps(action_log.query(limit=10000), ensure_ascii=False, default=str) + caplog.text
    assert TOKEN not in "".join(answers) + stored + logged


def test_the_analysis_record_is_untouched(tmp_path):
    app = world(tmp_path)
    before = read(app, app.doc)["insights"]
    ok(confirm(app))
    assert read(app, app.doc)["insights"] == before


# --- The same invoice in another file ---


def another(app, name, **changes):
    """A second analysed invoice, as ``app.doc``; returns the first one."""
    first = app.doc
    app.doc = add(app, name, f"# {name}\n\nHóa đơn ngày 15/03/2026, tổng cộng 125.000 đồng.\n".encode(), **changes)
    work(app)
    return first


@pytest.mark.parametrize("seller", ["Công ty Sao Mai", "  công ty  SAO MAI ", ""])
@pytest.mark.parametrize("mode", ["ok", "timeout"])
def test_another_file_with_the_same_invoice_is_warned_about(tmp_path, seller, mode):
    app = world(tmp_path)
    app.book.mode = mode
    first = ok(app.get(f"/drive/files/{app.doc['id']}", headers=app.owner))
    ok(confirm(app, confirmed_amount=125000))
    app.book.mode = "ok"
    another(app, "ban-sao.md")
    answer = ok(confirm(app, seller=seller, confirmed_amount=125000))
    assert answer == {"record": None, "similar": [{
        "file_id": first["id"], "filename": first["filename"],
        "state": "recorded" if mode == "ok" else "unknown",
    }]}
    assert app.book.sends == 1 and state(app)["record"] is None
    answer = ok(confirm(app, seller=seller, confirmed_amount=125000, acknowledge_similar=True))
    assert answer["record"]["state"] == "recorded" and app.book.sends == 2


@pytest.mark.parametrize("changes", [{"amount": 125001}, {"date": "2026-03-16"}, {"seller": "Quán Cơm"}])
def test_a_different_invoice_is_not_warned_about(tmp_path, changes):
    app = world(tmp_path)
    ok(confirm(app, confirmed_amount=125000))
    another(app, "khac.md")
    body = {"confirmed_amount": changes.get("amount", 125000), **changes}
    assert ok(confirm(app, **body))["record"]["state"] == "recorded"


def test_the_warning_names_no_file_the_caller_may_not_see(tmp_path):
    app = world(tmp_path)
    ok(confirm(app, confirmed_amount=125000))
    first = another(app, "cua-toi.md", who=app.other)
    ok(app.put(f"/drive/files/{first['id']}/access", json={"access": NOBODY}, headers=app.owner))
    response = confirm(app, app.other, confirmed_amount=125000)
    assert ok(response)["record"]["state"] == "recorded" and first["id"] not in response.text
    assert "similar" not in response.json()


def test_an_amount_the_document_does_not_hold_is_not_proposed(tmp_path):
    """The model has read "125.000 đ" as 125: flagged, and not put into the draft."""
    app = world(tmp_path, fields={**INVOICE_FIELDS, "total": 125})
    found = draft(app)
    assert found["values"]["amount"] is None
    assert found["source"]["total"] == {"value": None, "in_source": False, "page": None}
    assert "value_not_in_source" in found["needs_review"]
