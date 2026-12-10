"""A document as it was read: text, lines with offsets, and the page of each line.

The reading is what a fact points back to. This slice reads with the readers
the platform already has (text layer, Tesseract, docx) and keeps the line and
page of every character; word boxes and table cells are unit U3 of the plan.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

READER_ID = "phins-text-lines"
READER_VERSION = "2"

MAX_READ_CHARS = 2_000_000

# The platform's text reader stops at this page of a PDF.
PDF_TEXT_PAGES = 50

_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp")
_TEXT_EXTENSIONS = (".txt", ".csv", ".json", ".xml", ".html", ".htm", ".md")
# Direction marks Tesseract leaves around mixed Hebrew and Latin runs.
_BIDI_MARKS = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


@dataclass
class Line:
    number: int
    text: str
    start: int
    end: int
    page: Optional[int] = None


@dataclass
class DocumentReading:
    document_id: str
    file_name: str
    sha256: str
    text: str = ""
    lines: List[Line] = field(default_factory=list)
    method: str = ""
    unreadable: str = ""
    # What of the file was not read (pages past the reader's limit, pages with no words).
    note: str = ""
    reader: str = READER_ID
    reader_version: str = READER_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "document_id": self.document_id,
            "file_name": self.file_name,
            "sha256": self.sha256,
            "method": self.method,
            "unreadable": self.unreadable,
            "note": self.note,
            "reader": self.reader,
            "reader_version": self.reader_version,
            "lines": len(self.lines),
            "characters": len(self.text),
        }


def _extension(name: str) -> str:
    name = str(name or "").lower()
    return name[name.rfind("."):] if "." in name else ""


def _lines(text: str, pages: List[Dict[str, int]]) -> List[Line]:
    """Non-empty lines. Offsets are into the text as read, so they agree with ``pages``."""
    lines: List[Line] = []
    offset = 0
    for number, raw in enumerate(text.split("\n"), start=1):
        start, end = offset, offset + len(raw)
        offset = end + 1
        cleaned = _BIDI_MARKS.sub("", raw.rstrip("\r"))
        if not cleaned.strip():
            continue
        page = None
        for entry in pages:
            if int(entry.get("char_start", 0)) <= start < int(entry.get("char_end", 0)):
                page = int(entry.get("page", 0)) or None
                break
        lines.append(Line(number=number, text=cleaned, start=start, end=end, page=page))
    return lines


def _pdf_text_layer(raw: bytes) -> Tuple[List[str], int]:
    """The words each page carries itself (first ``PDF_TEXT_PAGES`` pages) and the pages in the file.

    ``([], 0)`` when the file cannot be opened as a PDF.
    """
    try:
        import io

        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw))
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                pass
        total = len(reader.pages)
        texts = []
        for page in reader.pages[:PDF_TEXT_PAGES]:
            try:
                texts.append(page.extract_text() or "")
            except Exception:
                texts.append("")
    except Exception:
        return [], 0
    return texts, total


def _join_pages(chunks: List[str], separator: str) -> Tuple[str, List[Dict[str, int]]]:
    """Page texts as one text, with the character range of each page."""
    offsets: List[Dict[str, int]] = []
    cursor = 0
    for index, chunk in enumerate(chunks):
        if index:
            cursor += len(separator)
        offsets.append({"page": index + 1, "char_start": cursor, "char_end": cursor + len(chunk)})
        cursor += len(chunk)
    return separator.join(chunks), offsets


def _read_pdf(raw: bytes, name: str, document_service: Any) -> Tuple[str, List[Dict[str, int]], str, str]:
    """``(text, pages, method, note)`` for a PDF.

    A PDF with its own words is read from them. One without is a scan and goes
    to OCR. The platform's last resort of picking strings out of the raw bytes
    is not used here: for a scan it returns the file's own structure
    (``endstream endobj``) as if it were text.
    """
    page_texts, page_count = _pdf_text_layer(raw)
    if document_service._has_meaningful_text("\n".join(page_texts)):
        text, pages = _join_pages(page_texts, "\n")
        method, read = "PDF text", len(page_texts)
        blank = [str(index + 1) for index, page_text in enumerate(page_texts) if not page_text.strip()]
        note = (f"no words were read from page {', '.join(blank)}; a scanned page inside a text PDF is not read"
                if blank else "")
    else:
        chunks = document_service._ocr_pdf_page_chunks(raw, lang_hint=name) or []
        text, pages = _join_pages(chunks, "\n\n")
        method, read, note = "OCR (Tesseract) of a scanned PDF", len(chunks), ""
        if not document_service._has_meaningful_text(text):
            return "", [], "PDF", ""
    if page_count > read:
        note = "; ".join(part for part in (f"pages 1 to {read} of {page_count} were read", note) if part)
    return text, pages, method, note


def read_document(record: Dict[str, Any], raw: bytes, document_service: Any) -> DocumentReading:
    """Read one stored document. Never raises: a failure is a recorded reason."""
    name = str(record.get("original_file_name") or record.get("file_name") or "")
    mime = str(record.get("mime_type") or "").lower()
    ext = _extension(name) or _extension(str(record.get("file_name") or ""))
    reading = DocumentReading(
        document_id=str(record.get("id") or record.get("document_id") or ""),
        file_name=name,
        sha256=str(record.get("sha256_checksum") or ""),
    )
    if not raw:
        reading.unreadable = "the file has no bytes"
        return reading

    text, pages, method = "", [], ""
    try:
        if mime == "application/pdf" or ext == ".pdf":
            text, pages, method, reading.note = _read_pdf(raw, name, document_service)
        elif mime.startswith("image/") or ext in _IMAGE_EXTENSIONS:
            text = document_service._ocr_image_bytes(raw, lang_hint=name) or ""
            method = "OCR (Tesseract)"
        elif ext == ".docx":
            text = document_service._extract_docx_text(raw) or ""
            method = "Word text"
        elif mime.startswith("text/") or ext in _TEXT_EXTENSIONS:
            text = raw.decode("utf-8", errors="replace")
            method = "plain text"
        elif mime.startswith(("audio/", "video/")):
            text = str(record.get("extracted_text") or "")
            method = "transcript"
        else:
            reading.unreadable = f"no reader for this file type ({ext or mime or 'unknown'})"
            return reading
    except Exception as exc:
        reading.unreadable = f"the reader failed ({exc.__class__.__name__})"
        return reading

    if len(text) > MAX_READ_CHARS:
        reading.unreadable = "the file is longer than this reader accepts"
        return reading
    if not _BIDI_MARKS.sub("", text).strip():
        reading.unreadable = "no text could be read from the file"
        reading.method = method
        return reading
    reading.text = text
    reading.method = method
    reading.lines = _lines(text, pages or [])
    return reading
