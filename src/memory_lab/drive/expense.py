"""The expense of an invoice or receipt (UC8): a draft, and at most one transaction per document version.

``drive/expenses/{id}-{version}.json`` is written before the call to ezBookkeeping and completed after
it, under a lock held across the call. A record left at "sending" whose lock is free belongs to a process
that died: its outcome, like that of a call that timed out, is unknown, and only the user may send again.

States: sending, recorded, unknown, failed (certainly not written).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from glob import escape
from typing import TYPE_CHECKING, Any

from memory_lab.core.models import Document, utc_now_iso
from memory_lab.drive.insights import outdated, read_record
from memory_lab.drive.models import Conflict
from memory_lab.providers.ezbookkeeping import (
    UTC_OFFSET_MIN,
    EzBookkeepingClient,
    EzBookkeepingError,
    NotWritten,
    Refused,
)
from memory_lab.storage.filesystem.store import FileStore, digest

if TYPE_CHECKING:
    from memory_lab.enterprise.tenant_registry import TenantServices

DRAFTED_TYPES = ("hoa_don", "bien_lai")
MAX_AMOUNT = 9_999_999_999_999  # đồng: ezBookkeeping takes at most 999999999999999 hundredths
MAX_COMMENT = 255  # characters, the limit of ezBookkeeping
FIRST_DAY = date(2000, 1, 1)
_MAYBE_WRITTEN = ("sending", "recorded", "unknown")
_PUBLIC = (
    "state", "attempt", "amount", "date", "seller", "note", "account_name", "category_name", "error", "manual",
    "updated_at",
)


class BadValue(ValueError):
    """A value of the request that may not be written."""


def record_key(identity: str, version: str) -> str:
    return f"drive/expenses/{identity}-{version}.json"


def _read(store: FileStore, identity: str, version: str) -> dict[str, Any] | None:
    try:
        return store.get(record_key(identity, version))
    except FileNotFoundError:
        return None


def _write(store: FileStore, record: dict[str, Any]) -> dict[str, Any]:
    """On disk before anything goes on: a lost "sending" would allow a second transaction."""
    identity, version = record["document_id"], record["version"]
    record = {**record, "updated_at": utc_now_iso()}
    with store.lock(identity):  # a purge holds it: a purged version gets no record again
        store.document(identity, version)
        key = record_key(identity, version)
        store.put(key, record)
        for path in (store.path(key), store.path(key).parent):
            handle = os.open(path, os.O_RDONLY)
            try:
                os.fsync(handle)
            finally:
                os.close(handle)
    return record


@contextmanager
def _sending_lock(store: FileStore, identity: str) -> Iterator[None]:
    """Held from the check to the outcome, across processes. One per file, so that two versions cannot
    both miss each other's record."""
    lock = store.lock(f"expense_{identity}", wait=False)
    try:
        lock.__enter__()
    except BlockingIOError:
        raise Conflict("Đang gửi một giao dịch của tệp này, chờ một chút rồi thử lại") from None
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def public(record: dict[str, Any] | None) -> dict[str, Any] | None:
    return {name: record.get(name) for name in _PUBLIC} if record else None


def current_record(store: FileStore, identity: str, version: str) -> dict[str, Any] | None:
    """The record as it stands: "sending" without anyone sending means the outcome was lost."""
    record = _read(store, identity, version)
    if not record or record["state"] != "sending":
        return record
    try:
        with _sending_lock(store, identity):
            return _settle(store, _read(store, identity, version))
    except Conflict:
        return record


def _settle(store: FileStore, record: dict[str, Any] | None) -> dict[str, Any] | None:
    """Under the lock."""
    if record and record["state"] == "sending":
        record = _write(store, {**record, "state": "unknown", "error": "Tiến trình gửi đã dừng giữa chừng"})
    return record


def earlier(store: FileStore, identity: str, version: str) -> list[dict[str, Any]]:
    """What other versions of the file have put in the book, or may have."""
    paths = sorted(store.path("drive/expenses").glob(f"{escape(identity)}-*.json"))
    records = (store.get(f"drive/expenses/{path.name}") for path in paths)
    return [
        {"state": r["state"], "amount": r["amount"], "date": r["date"]}
        for r in records if r["version"] != version and r["state"] in _MAYBE_WRITTEN
    ]


def invoice_record(services: TenantServices, doc: Document) -> dict[str, Any]:
    """The finished analysis of this version, of an invoice or a receipt."""
    record = read_record(services.store, doc.id, doc.version)
    if not record or not record["analyzed_at"] or record["doc_type"] not in DRAFTED_TYPES:
        raise Conflict("Chỉ ghi được hóa đơn hoặc biên lai đã phân tích xong")
    if outdated(services, doc, record):
        raise Conflict("Kết quả phân tích đã cũ: hãy phân tích lại trước khi ghi")
    return record


def doubts(insight: dict[str, Any]) -> list[str]:
    """Why the amount must be confirmed. The currency and the total are checked here again, so that no
    record without a sure đồng total is written unconfirmed, whatever reasons it lists."""
    found = list(insight["needs_review"])
    total = insight["fields"].get("total") or {}
    if insight.get("currency") != "VND":  # its total is then left empty, which needs no second reason
        found.append("foreign_currency")
    elif not (isinstance(total.get("value"), int) and total["value"] > 0):
        found.append("missing_total")
    return list(dict.fromkeys(found))


def draft(
    services: TenantServices, client: EzBookkeepingClient, doc: Document, *, account_id: str, category_id: str
) -> dict[str, Any]:
    """Values taken from the analysis, what the document says, and what the book offers. Reads only."""
    insight = invoice_record(services, doc)
    fields = insight["fields"]
    accounts, categories = client.accounts(), client.categories()
    total, day = fields.get("total"), fields.get("date")
    seller = fields.get("seller") or fields.get("payee")
    number = fields.get("invoice_number") or fields.get("receipt_number")
    amount = total.get("value") if total else None
    name = str(seller["value"]) if seller and seller.get("value") else ""
    note = " · ".join(str(part) for part in (number and number.get("value"), doc.filename) if part)
    return {
        "version": doc.version,
        "values": {
            # Only a whole, positive đồng amount is proposed.
            "amount": amount if isinstance(amount, int) and 0 < amount <= MAX_AMOUNT else None,
            "date": (day and day.get("value")) or "",
            "seller": name[:100],
            "note": note[: MAX_COMMENT - len(name[:100]) - 3],
            "account_id": account_id if any(a["id"] == account_id for a in accounts) else "",
            "category_id": category_id if any(c["id"] == category_id for c in categories) else "",
        },
        "source": {"total": total, "date": day, "seller": seller},
        "needs_review": doubts(insight),
        "accounts": accounts,
        "categories": categories,
        "previous": earlier(services.store, doc.id, doc.version),
        "record": public(current_record(services.store, doc.id, doc.version)),
    }


def _chosen(options: list[dict[str, str]], identity: str, what: str) -> str:
    found = next((option["name"] for option in options if option["id"] == identity), None)
    if found is None:
        raise BadValue(f"{what} không dùng được trong sổ")
    return found


def _send(store: FileStore, client: EzBookkeepingClient, record: dict[str, Any], *, resend: bool) -> dict[str, Any]:
    """Under the lock."""
    record = _write(store, {**record, "state": "sending", "error": None})
    try:
        transaction = client.add(record["payload"])
    except Refused as exc:
        outcome = {"state": "failed", "error": str(exc)}
    except NotWritten as exc:
        # On a resend, not reaching the book says nothing about the attempt before.
        outcome = {"state": "unknown" if resend else "failed", "error": str(exc)}
    except EzBookkeepingError as exc:
        outcome = {"state": "unknown", "error": str(exc)}
    else:
        outcome = {"state": "recorded", "transaction_id": transaction}
    # Anything else leaves "sending", which reads as unknown.
    return _write(store, {**record, **outcome})


def submit(
    services: TenantServices,
    client: EzBookkeepingClient,
    doc: Document,
    values: dict[str, Any],
    *,
    actor: str,
    today: Callable[[], date] = date.today,
) -> dict[str, Any]:
    """Write the confirmed values, unless this version already has a transaction or may have one."""
    store = services.store
    with _sending_lock(store, doc.id):
        record = _settle(store, _read(store, doc.id, doc.version))
        if record and record["state"] in _MAYBE_WRITTEN:
            return record
        insight = invoice_record(services, doc)
        amount, day = values["amount"], values["date"]
        if doubts(insight) and values["confirmed_amount"] != amount:
            raise Conflict("Bản này cần xem lại: hãy xác nhận đúng số tiền sẽ ghi")
        if not FIRST_DAY <= day <= today() + timedelta(days=366):
            raise BadValue("Ngày không hợp lý")
        comment = " · ".join(part for part in (values["seller"].strip(), values["note"].strip()) if part)
        if len(comment) > MAX_COMMENT:
            raise BadValue(f"Người bán và ghi chú dài quá {MAX_COMMENT} ký tự")
        account = _chosen(client.accounts(), values["account_id"], "Tài khoản")
        category = _chosen(client.categories(), values["category_id"], "Danh mục")
        if earlier(store, doc.id, doc.version) and not values["acknowledge_previous"]:
            raise Conflict("Một phiên bản khác của tệp đã được ghi: hãy xác nhận vẫn muốn ghi thêm")
        noon = datetime.combine(day, time(12), timezone(timedelta(minutes=UTC_OFFSET_MIN)))
        payload = {
            "type": 3,  # expense
            "categoryId": values["category_id"],
            "sourceAccountId": values["account_id"],
            "sourceAmount": amount * 100,
            "time": int(noon.timestamp()),
            "utcOffset": UTC_OFFSET_MIN,
            "comment": comment,
            # The same for every attempt of this version, for the server's duplicate check.
            "clientSessionId": digest(f"expense:{doc.id}:{doc.version}".encode())[:32],
        }
        return _send(store, client, {
            "schema": 1, "document_id": doc.id, "version": doc.version, "attempt": 1, "payload": payload,
            "amount": amount, "date": day.isoformat(), "seller": values["seller"].strip(),
            "note": values["note"].strip(), "account_name": account, "category_name": category,
            "actor": actor, "manual": False, "transaction_id": None,
        }, resend=False)


def resolve(
    services: TenantServices, client: EzBookkeepingClient, doc: Document, *, attempt: int, action: str
) -> dict[str, Any]:
    """The user's answer to an unknown outcome, after looking in the book: "recorded" or "resend"."""
    store = services.store
    with _sending_lock(store, doc.id):
        record = _settle(store, _read(store, doc.id, doc.version))
        if not record or record["state"] != "unknown" or record["attempt"] != attempt:
            raise Conflict("Trạng thái đã thay đổi: tải lại để xem")
        if action == "recorded":
            return _write(store, {**record, "state": "recorded", "manual": True, "error": None})
        return _send(store, client, {**record, "attempt": attempt + 1}, resend=True)
