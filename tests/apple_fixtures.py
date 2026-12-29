"""Synthetic images, PDFs and swift-ml responses for the Apple parser tests."""

import ctypes
import io
import json

import httpx
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image, TiffImagePlugin

from memory_lab.providers.swift_ml import SwiftMLClient


def png(width=200, height=100):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, "PNG")
    return buffer.getvalue()


def box(x, y, width, height):
    return {"x": x, "y": y, "width": width, "height": height}


def note(identity, label, text=None, *, at=None, kind="text", parent=None, **attributes):
    value = {"id": identity, "kind": kind, "label": label}
    if text is not None:
        value["text"] = text
    if at:
        value["box"] = box(*at)
    if parent:
        value["parentId"] = parent
    if attributes:
        value["attributes"] = attributes
    return value


class FakeSwiftML:
    """Answers /v1/vision/*; ``documents``, ``barcodes`` and ``classify`` are annotation lists or
    functions of the request."""

    def __init__(self, documents=(), barcodes=(), classify=()):
        self.answers = {"documents": documents, "barcodes": barcodes, "classify": classify}
        self.requests = []

    def __call__(self, request):
        name = request.url.path.rsplit("/", 1)[-1]
        self.requests.append(request)
        answer = self.answers[name]
        if callable(answer):
            answer = answer(request)
        if isinstance(answer, httpx.Response):
            return answer
        width, height = Image.open(io.BytesIO(request.content)).size
        data = {"task": name, "image": {"width": width, "height": height}, "annotations": list(answer)}
        return httpx.Response(200, content=json.dumps({"success": True, "data": data}))

    def calls(self, name):
        return [r for r in self.requests if r.url.path.endswith(f"/{name}")]

    def client(self, **options):
        return SwiftMLClient("http://swift-ml.test", transport=httpx.MockTransport(self), **options)


def text_object(document, page, text, x, y):
    obj = pdfium_c.FPDFPageObj_NewTextObj(document.raw, b"Helvetica", 12.0)
    encoded = ctypes.create_string_buffer((text + "\x00").encode("utf-16-le"))
    pdfium_c.FPDFText_SetText(obj, ctypes.cast(encoded, pdfium_c.FPDF_WIDESTRING))
    pdfium_c.FPDFPageObj_Transform(obj, 1, 0, 0, 1, x, y)
    pdfium_c.FPDFPage_InsertObject(page.raw, obj)


def tiff(*sizes, mode="L", compression=None):
    """A multi-page TIFF, one frame per size in pixels."""
    frames = [Image.new(mode, size, "white") for size in sizes]
    buffer = io.BytesIO()
    frames[0].save(buffer, "TIFF", save_all=True, append_images=frames[1:], compression=compression)
    return buffer.getvalue()


def tiff_directories(*directories):
    """A TIFF with one directory per ``(size, NewSubfileType)``; ``None`` leaves the tag out."""
    buffer = io.BytesIO()
    with TiffImagePlugin.AppendingTiffWriter(buffer, new=True) as writer:
        for size, subfile in directories:
            Image.new("L", size, "white").save(writer, "TIFF", tiffinfo={} if subfile is None else {254: subfile})
            writer.newFrame()
    return buffer.getvalue()


def image_object(document, page, width, height):
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), "gray").save(buffer, "JPEG")
    image = pdfium.PdfImage.new(document)
    image.load_jpeg(buffer, inline=True)
    image.set_matrix(pdfium.PdfMatrix().scale(width, height))
    page.insert_obj(image)


def pdf(*pages):
    """One dict per page: ``text`` (lines), ``image`` (True, or the share of the page it covers),
    ``form`` (the image is wrapped in a form XObject), ``size`` in points, ``rotation``."""
    document = pdfium.PdfDocument.new()
    for spec in pages:
        width, height = spec.get("size", (200, 300))
        page = document.new_page(width, height)
        if spec.get("image"):
            covered = height * float(spec["image"])
            if spec.get("form"):
                scanner = pdfium.PdfDocument.new()
                scanned = scanner.new_page(width, height)
                # A tenth of the size inside the form, which scales it up: only the form's matrix
                # says how much of the page the image covers.
                image_object(scanner, scanned, width / 10, covered / 10)
                scanned.gen_content()
                form = scanner.page_as_xobject(0, document).as_pageobject()
                form.transform(pdfium.PdfMatrix().scale(10, 10))
                page.insert_obj(form)
            else:
                image_object(document, page, width, covered)
        for number, line in enumerate(spec.get("text", [])):
            text_object(document, page, line, 10, height - 20 * (number + 1))
        page.gen_content()
        if spec.get("rotation"):
            page.set_rotation(spec["rotation"])
    buffer = io.BytesIO()
    document.save(buffer)
    document.close()
    return buffer.getvalue()


SCAN = {"image": True}
TYPED = {"text": ["This page has a real text layer."]}
