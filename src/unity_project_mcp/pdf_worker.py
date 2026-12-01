"""Read PDF text in a deadline-controlled subprocess."""
import json
import sys
from io import BytesIO

from pypdf import PdfReader, apply_configuration


PAGE_TEXT_BYTES = 16 * 1024
MAX_CONTENT_STREAM_BYTES = 8 * 1024**2


def extract_pdf(raw: bytes, start: int, limit: int) -> dict:
    with apply_configuration(
        maximum_declared_stream_length=32 * 1024**2,
        array_based_stream_maximum_output_length=16 * 1024**2,
        jbig2_maximum_output_length=16 * 1024**2,
        zlib_maximum_output_length=16 * 1024**2,
        lzw_maximum_output_length=16 * 1024**2,
        run_length_maximum_output_length=16 * 1024**2,
        brotli_maximum_output_length=16 * 1024**2,
        stream_decoding_work_maximum_length=64 * 1024**2,
    ):
        reader = PdfReader(BytesIO(raw), root_object_recovery_limit=10_000,
                           xref_stream_maximum_entries=100_000, xref_rebuild_maximum_entries=100_000)
        if reader.is_encrypted:
            return {"error": "PDF_ENCRYPTED"}
        count = len(reader.pages)
        rows = []
        for i in range(start - 1, min(start + limit - 1, count)):
            page = reader.pages[i]
            contents = page.get_contents()
            if contents is not None and len(contents.get_data()) > MAX_CONTENT_STREAM_BYTES:
                rows.append({"page": i + 1, "status": "page_too_large", "truncated": True})
                continue
            text = page.extract_text().strip()
            encoded = text.encode("utf-8", errors="replace")
            rows.append({
                "page": i + 1,
                "text": encoded[:PAGE_TEXT_BYTES].decode("utf-8", errors="ignore"),
                "status": "text" if text else "no_extractable_text",
                "truncated": len(encoded) > PAGE_TEXT_BYTES,
            })
        return {"page_count": count, "rows": rows}


if __name__ == "__main__":
    start, limit = map(int, sys.argv[1:])
    try:
        result = extract_pdf(sys.stdin.buffer.read(), start, limit)
    except Exception:
        result = {"error": "INVALID_DOCUMENT"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
