"""Extract plain text from uploaded documents (PDF, Word, plain text).

Only the text is used: it is returned to the browser, which submits it like
pasted text, so uploads follow exactly the same analysis and retention path.
"""

import io
import json
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

from app.config import MIN_TEXT_LENGTH

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SUPPORTED = (".pdf", ".docx", ".txt", ".md")

# A .docx is a zip: a 10 MB upload can unpack to gigabytes (a "zip bomb").
# Real documents, images included, stay far below this.
MAX_DOCX_UNPACKED_BYTES = 200 * 1024 * 1024
# PDF and Word parsing runs in a child process that is killed after this long,
# so a crafted file cannot hold a server thread or its memory.
EXTRACT_TIMEOUT_SECONDS = 30
EXTRACT_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
_EXTRACT_SLOTS = threading.BoundedSemaphore(2)
_ROOT = Path(__file__).resolve().parent.parent


def _check_docx_size(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            unpacked = sum(info.file_size for info in zf.infolist())
    except zipfile.BadZipFile as exc:
        raise ValueError("Could not read that Word document.") from exc
    if unpacked > MAX_DOCX_UNPACKED_BYTES:
        raise ValueError("That Word document is too large once unpacked.")


def extract_document_text_isolated(
    filename: str, data: bytes, timeout: float | None = None, _command=None
) -> str:
    """Like extract_document_text, but PDF and Word files are parsed in a
    separate process with a time and memory limit. Raises ValueError."""
    name = (filename or "").lower()
    if not name.endswith((".pdf", ".docx")) or len(data) > MAX_UPLOAD_BYTES:
        return extract_document_text(filename, data)
    command = _command or [sys.executable, "-m", "app.extract_worker", name]
    with _EXTRACT_SLOTS:
        try:
            done = subprocess.run(
                command,
                input=data,
                capture_output=True,
                timeout=timeout or EXTRACT_TIMEOUT_SECONDS,
                cwd=_ROOT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("That document took too long to read.") from exc
    try:
        out = json.loads(done.stdout or b"{}")
    except ValueError:
        out = {}
    if "text" in out:
        return out["text"]
    raise ValueError(out.get("error") or "Could not read that document.")


def extract_document_text(filename: str, data: bytes) -> str:
    """Return the text of an uploaded file, or raise ValueError."""
    name = (filename or "").lower()
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("File is larger than 10 MB.")
    if name.endswith(".pdf"):
        from pypdf import PdfReader

        try:
            reader = PdfReader(io.BytesIO(data))
            pages = [page.extract_text() or "" for page in reader.pages[:50]]
        except Exception as exc:
            raise ValueError("Could not read that PDF.") from exc
        text = "\n\n".join(p.strip() for p in pages if p.strip())
    elif name.endswith(".docx"):
        from docx import Document
        from docx.text.paragraph import Paragraph

        _check_docx_size(data)
        try:
            doc = Document(io.BytesIO(data))
        except Exception as exc:
            raise ValueError("Could not read that Word document.") from exc
        parts = []
        for block in doc.iter_inner_content():
            if isinstance(block, Paragraph):
                paragraph_text = block.text.strip()
                if paragraph_text:
                    parts.append(paragraph_text)
                continue
            seen_cells = set()
            for row in block.rows:
                for cell in row.cells:
                    if cell._tc not in seen_cells:
                        seen_cells.add(cell._tc)
                        cell_text = cell.text.strip()
                        if cell_text:
                            parts.append(cell_text)
        text = "\n\n".join(parts)
    elif name.endswith((".txt", ".md")):
        text = data.decode("utf-8", errors="replace")
    else:
        raise ValueError("Supported files: " + ", ".join(SUPPORTED))
    text = text.strip()
    if len(text) < MIN_TEXT_LENGTH:
        raise ValueError(
            "No readable text found. Scanned PDFs (images of pages) are not supported."
        )
    return text
