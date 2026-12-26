"""Zip reading that trusts nothing in the archive: names, sizes, entry types."""

import lzma
import re
import stat
import unicodedata
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import IO

MAX_FILES = 2000
CHUNK_BYTES = 64 * 1024
SPOOL_BYTES = 1024 * 1024
UTF8_NAME_FLAG, ENCRYPTED_FLAG = 0x800, 0x1
# What zipfile and its codecs raise for damaged or unsupported entry data.
DECODE_ERRORS = (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, NotImplementedError, RuntimeError, OSError, ValueError)


class ArchiveError(ValueError):
    """The file cannot be opened as a zip archive."""


class _Skip(Exception):
    """This entry is not extracted; the message says why."""


def zip_entry_name(info: zipfile.ZipInfo) -> str:
    """zipfile reads names without the UTF-8 flag as cp437; most tools actually wrote UTF-8."""
    name = info.filename
    if not info.flag_bits & UTF8_NAME_FLAG:
        try:
            name = name.encode("cp437").decode("utf-8")
        except UnicodeError:
            pass
    return unicodedata.normalize("NFC", name)


def _safe_parts(name: str) -> tuple[str, ...] | None:
    name = name.replace("\\", "/")
    if name.startswith("/") or re.match(r"[A-Za-z]:", name):
        return None
    parts = tuple(part for part in name.split("/") if part not in ("", "."))
    return None if not parts or ".." in parts else parts


def _entry_parts(info: zipfile.ZipInfo, name: str, max_file_bytes: int) -> tuple[str, ...]:
    parts = _safe_parts(name)
    if parts is None:
        raise _Skip("Đường dẫn không an toàn")
    if "__MACOSX" in parts or parts[-1] == ".DS_Store":
        raise _Skip("Tệp hệ thống của macOS")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise _Skip("Liên kết tượng trưng (symlink) không được giải nén")
    if info.flag_bits & ENCRYPTED_FLAG:
        raise _Skip("Tệp được đặt mật khẩu")
    if info.file_size > max_file_bytes:  # only ever used to reject early; the real size is counted below
        raise _Skip("Tệp lớn hơn giới hạn cho phép")
    return parts


def _read_chunks(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> Iterator[bytes]:
    try:
        with archive.open(info) as source:
            while chunk := source.read(CHUNK_BYTES):
                yield chunk
    except DECODE_ERRORS as exc:
        raise _Skip("Dữ liệu trong zip bị hỏng hoặc dùng kiểu nén chưa hỗ trợ") from exc


def iter_zip_files(
    path: Path,
    *,
    max_files: int = MAX_FILES,
    max_total_bytes: int,
    max_file_bytes: int,
    skipped: list[dict[str, str]] | None = None,
) -> Iterator[tuple[tuple[str, ...], IO[bytes]]]:
    """Yield (relative path parts, spooled file) per extractable entry.

    A yielded file is closed when the next one is requested. Entries left out are appended to
    ``skipped`` as {name, reason}. ``max_total_bytes`` counts every decompressed byte, also of
    entries that are then thrown away, so a zip bomb stops there.
    """
    report = [] if skipped is None else skipped
    try:
        archive = zipfile.ZipFile(path)
    except DECODE_ERRORS as exc:
        if isinstance(exc, (FileNotFoundError, PermissionError)):
            raise
        raise ArchiveError("Tệp zip bị hỏng hoặc không đọc được") from exc
    with archive:
        entries = [info for info in archive.infolist() if not info.is_dir()]
        total, count = 0, 0
        for position, info in enumerate(entries):
            stop = None
            if count >= max_files:
                stop = f"Vượt quá giới hạn {max_files} tệp"
            elif total > max_total_bytes:
                stop = "Vượt quá tổng dung lượng giải nén cho phép"
            if stop:
                report.append({"name": f"{len(entries) - position} tệp còn lại", "reason": stop})
                return
            name = zip_entry_name(info)
            with SpooledTemporaryFile(max_size=SPOOL_BYTES) as spool:
                try:
                    parts = _entry_parts(info, name, max_file_bytes)
                    size = 0
                    for chunk in _read_chunks(archive, info):
                        size += len(chunk)
                        total += len(chunk)
                        if size > max_file_bytes:
                            raise _Skip("Tệp lớn hơn giới hạn cho phép")
                        if total > max_total_bytes:
                            raise _Skip("Vượt quá tổng dung lượng giải nén cho phép")
                        spool.write(chunk)
                except _Skip as exc:
                    report.append({"name": name, "reason": str(exc)})
                    continue
                spool.seek(0)
                count += 1
                yield parts, spool
