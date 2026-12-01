"""
Size limits for what people upload, and the checks that apply them.

The request itself is capped at 100 MB (MAX_CONTENT_LENGTH), but that says
nothing about what a file turns into once it is parsed: an .xlsx, .docx or
.pptx is a zip archive, and a few hundred kilobytes of it can unpack to
gigabytes; a modest CSV can be a table of millions of rows. Everything here
runs before or right after parsing and raises ValueError with a message meant
for the person, which the routes turn into a 400.
"""

import io
import os
import zipfile

MB = 1024 * 1024

# Datasets (/api/upload): one table to train on, on a shared machine.
MAX_DATASET_FILE_BYTES = 50 * MB
MAX_DATASET_ROWS = 1_000_000
MAX_DATASET_COLUMNS = 2_000
MAX_DATASET_CELLS = 20_000_000

# Rows to predict on (/api/projects/<id>/predict). The route takes 5,000 rows.
MAX_PREDICT_FILE_BYTES = 10 * MB

# Knowledge-base documents (/api/rag/kb/<id>/documents).
MAX_DOCUMENT_FILE_BYTES = 25 * MB
MAX_DOCUMENT_CHARS = 2_000_000        # extracted text of one document
MAX_PDF_PAGES = 2_000
MAX_KB_CHUNKS = 5_000                 # one knowledge base, all documents together

# Any zip-based office file (.xlsx, .docx, .pptx), unpacked.
MAX_UNZIPPED_BYTES = 200 * MB
MAX_ZIP_ENTRIES = 10_000

ZIP_FORMATS = (".xlsx", ".docx", ".pptx")


def _mb(n):
    return f"{n // MB} MB"


def stream_size(file_storage):
    """Bytes in an uploaded file, without reading it into memory."""
    stream = file_storage.stream
    pos = stream.tell()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(pos)
    return size


def check_file_size(size, limit, what="This file"):
    if size > limit:
        raise ValueError(f"{what} is {size / MB:.1f} MB; the limit is {_mb(limit)}.")


def check_zip_container(source, filename):
    """Refuse an office file whose archive unpacks to more than we will parse.

    `source` is a path or the file's bytes. The sizes come from the archive's
    directory; the zip reader never returns more than an entry declares, so a
    lying header cannot get more past this than it admits to.
    """
    ext = os.path.splitext(filename.lower())[1]
    if ext not in ZIP_FORMATS:
        return
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    try:
        with zipfile.ZipFile(source) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile:
        raise ValueError(f"This {ext} file is damaged or is not really a {ext} file.")
    if len(infos) > MAX_ZIP_ENTRIES:
        raise ValueError(f"This {ext} file holds {len(infos):,} parts; the limit is "
                         f"{MAX_ZIP_ENTRIES:,}.")
    unpacked = sum(i.file_size for i in infos)
    if unpacked > MAX_UNZIPPED_BYTES:
        raise ValueError(f"This {ext} file unpacks to {unpacked / MB:.0f} MB; the limit is "
                         f"{_mb(MAX_UNZIPPED_BYTES)}.")


def check_table_shape(rows, cols):
    if rows > MAX_DATASET_ROWS:
        raise ValueError(f"This table has {rows:,} rows; the limit is {MAX_DATASET_ROWS:,}.")
    if cols > MAX_DATASET_COLUMNS:
        raise ValueError(f"This table has {cols:,} columns; the limit is {MAX_DATASET_COLUMNS:,}.")
    if rows * cols > MAX_DATASET_CELLS:
        raise ValueError(f"This table has {rows * cols:,} cells; the limit is "
                         f"{MAX_DATASET_CELLS:,}. Use fewer rows or columns.")


def check_document_text(text, filename):
    if len(text) > MAX_DOCUMENT_CHARS:
        raise ValueError(f"'{filename}' holds {len(text):,} characters of text; the limit "
                         f"for one document is {MAX_DOCUMENT_CHARS:,}. Split it into smaller files.")
