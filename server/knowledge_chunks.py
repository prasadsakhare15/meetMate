"""Deterministic chunks with references back to transcript turns or documents."""

from uuid import NAMESPACE_URL, uuid5

CHUNK_CHARS = 1200
DOCUMENT_OVERLAP = 150


def _pieces(text, size=CHUNK_CHARS, overlap=0):
    text = text.strip()
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + size // 2, end)
            if boundary > start:
                end = boundary
        yield text[start:end].strip()
        if end == len(text):
            break
        start = max(start + 1, end - overlap)


def meeting_chunks(user_id, meeting, setup=None):
    chunks = []

    def add(text, kind, **reference):
        if not text.strip():
            return
        ordinal = len(chunks)
        point_id = str(uuid5(NAMESPACE_URL, f"meetmate:{user_id}:{meeting['meeting_id']}:{ordinal}"))
        chunks.append({"id": point_id, "text": text, "metadata": {
            "user_id": user_id, "meeting_id": meeting["meeting_id"],
            "meeting_title": meeting["title"], "started_at": meeting["started_at"],
            "ended_at": meeting["ended_at"],
            "kind": kind, **reference,
        }})

    lines, turns, length = [], [], 0

    def flush():
        nonlocal lines, turns, length
        if turns:
            add("\n".join(lines), "transcript", start=min(t["start"] for t in turns),
                end=max(t["end"] for t in turns), turns=turns)
        lines, turns, length = [], [], 0

    for segment in meeting["segments"]:
        for piece in _pieces(segment["text"], CHUNK_CHARS - 32):
            line = f"{segment['speaker']}: {piece}"
            if lines and length + len(line) + 1 > CHUNK_CHARS:
                flush()
            lines.append(line)
            turns.append({key: segment[key] for key in ("speaker", "start", "end")})
            length += len(line) + 1
    flush()
    for document in (setup or {}).get("documents", []):
        for piece in _pieces(document["text"], overlap=DOCUMENT_OVERLAP):
            add(piece, "document", document_name=document["name"])
    return chunks
