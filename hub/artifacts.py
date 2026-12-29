"""Memory-bounded artifact access for the MCP API."""
import base64
import codecs

CHUNK = 64 * 1024
MAX_PAGE = 12000


def _text_page(blob, offset, length):
    """Validate the entire UTF-8 stream but retain only the requested characters.

    Incremental decoding preserves characters spanning read boundaries (including
    NULs and astral Unicode). The v0.2 API rejects an invalid file even when the
    requested slice lies before the invalid bytes.
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    position = 0
    end = offset + length
    parts = []

    def consume(text):
        nonlocal position
        lo = max(0, offset - position)
        hi = min(len(text), end - position)
        if lo < hi:
            parts.append(text[lo:hi])
        position += len(text)

    try:
        while True:
            block = blob.read(CHUNK)
            if not block:
                break
            consume(decoder.decode(block))
        consume(decoder.decode(b"", final=True))
    except UnicodeDecodeError:
        raise ValueError("Binary artifact: use base64 or download through dashboard") from None
    return "".join(parts), position


def artifact_slice(store, artifact_id, offset=0, length=6000, encoding="text"):
    """Return the original MCP page shape without materializing the entire BLOB."""
    offset = max(0, offset)
    length = max(1, min(length, MAX_PAGE))
    if encoding in ("utf8", "utf-8"):
        encoding = "text"
    if encoding not in ("text", "base64"):
        raise ValueError("Invalid encoding")

    with store.db() as c:
        # Keep metadata and BLOB reads in the same snapshot.
        c.execute("BEGIN")
        row = c.execute(
            "SELECT rowid AS blob_rowid,name,size,sha256 FROM files WHERE id=? AND kind='output'",
            (artifact_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Artifact not found")
        with c.blobopen("files", "data", row["blob_rowid"], readonly=True) as blob:
            if encoding == "text":
                data, size = _text_page(blob, offset, length)
            else:
                size = len(blob)
                blob.seek(min(offset, size))
                data = base64.b64encode(blob.read(length)).decode("ascii")

    return {
        "name": row["name"],
        "size": row["size"],
        "sha256": row["sha256"],
        "offset": offset,
        "next_offset": offset + length if offset + length < size else None,
        "data": data,
    }
