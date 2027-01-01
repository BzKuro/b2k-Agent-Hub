"""Private binary result framing, retaining the legacy canonical receipt hash.

The supervisor's durable JSON outbox remains the authoritative copy. Raw blobs
exist only in an authenticated Hub request's unnamed disk spool.
"""
import base64
import hashlib
import json
import os
import re
import struct

from .limits import MAX_FILE, MAX_TOTAL, MAX_FILES, MAX_GIT_CHANGES

MEDIA_TYPE = "application/vnd.agent-hub.result-v2"
MANIFEST_MAX = 2 * 1024 * 1024
CHUNK = 48 * 1024  # divisible by three: independent canonical base64 chunks
HASH = re.compile(r"[0-9a-f]{64}\Z")
WIRE_MAX = 4 + MANIFEST_MAX + 2 * MAX_TOTAL


def compact(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def decoded_chunks(encoded):
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_FILE + 2) // 3):
        raise ValueError("Invalid result file")
    width = CHUNK * 4 // 3
    for pos in range(0, len(encoded), width):
        part = encoded[pos:pos + width]
        raw = base64.b64decode(part, validate=True)
        if ("=" in part and pos + width < len(encoded)
                or base64.b64encode(raw).decode("ascii") != part):
            raise ValueError("Result base64 is not canonical")
        yield raw


class WireBlob:
    """Validated range of the private immutable temporary file."""
    def __init__(self, fd, offset, size, sha256):
        self.fd = fd
        self.offset = offset
        self.size = size
        self.sha256 = sha256

    def __len__(self):
        return self.size

    def chunks(self):
        left, offset = self.size, self.offset
        while left:
            data = os.pread(self.fd, min(CHUNK, left), offset)
            if not data:
                raise OSError("Incomplete result spool")
            offset += len(data)
            left -= len(data)
            yield data


class BytesBlob:
    """Bounded in-memory binary data serialized incrementally for old claims."""
    def __init__(self,data):
        self.data=data

    def chunks(self):
        for i in range(0,len(self.data),CHUNK):
            yield self.data[i:i+CHUNK]


class ReplayPart:
    """Marker in the canonical body during a spool-free receipt replay."""
    def __init__(self,index,size,sha256):
        self.index=index
        self.size=size
        self.sha256=sha256


def canonical_parts(value,*,sort_keys=True,replay=False):
    if isinstance(value,ReplayPart):
        if not replay:raise ValueError("Unexpected result replay part")
        yield value
    elif isinstance(value,(WireBlob,BytesBlob)):
        yield b'"'
        # Regular-file pread may short-read; maintain a carry for 3-byte
        # canonical alignment without depending on the filesystem's read size.
        carry = b""
        for chunk in value.chunks():
            data = carry + chunk
            end = len(data) - len(data) % 3
            if end:
                yield base64.b64encode(data[:end])
            carry = data[end:]
        if carry:
            yield base64.b64encode(carry)
        yield b'"'
    elif isinstance(value, dict):
        yield b"{"
        for i, key in enumerate(sorted(value) if sort_keys else value):
            if not isinstance(key, str):
                raise ValueError("Invalid JSON key")
            if i:
                yield b","
            yield compact(key)
            yield b":"
            yield from canonical_parts(value[key],sort_keys=sort_keys,replay=replay)
        yield b"}"
    elif isinstance(value, list):
        yield b"["
        for i, entry in enumerate(value):
            if i:
                yield b","
            yield from canonical_parts(entry,sort_keys=sort_keys,replay=replay)
        yield b"]"
    else:
        # Normal strings in the bounded metadata have no binary expansion.
        yield compact(value)


def canonical_hash(value):
    h = hashlib.sha256()
    for part in canonical_parts(value):
        h.update(part)
    return h.hexdigest()


def locations(body):
    """Only legacy base64 fields are replaced; all other metadata stays exact."""
    artifacts = body.get("artifacts")
    changes = body.get("changes")
    if artifacts is None:
        artifacts = {}
    if changes is None:
        changes = []
    if not isinstance(artifacts, dict) or len(artifacts) > MAX_FILES:
        raise ValueError("Invalid result artifacts")
    if not isinstance(changes, list) or len(changes) > MAX_GIT_CHANGES:
        raise ValueError("Invalid result changes")
    for name in sorted(artifacts):
        yield artifacts, name, "artifact"
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError("Invalid result change")
        if "base64" in change:
            yield change, "base64", "git"


def large_result(body):
    # Small results keep the established compact JSON path and avoid disk
    # spool overhead. Size is only a transport choice, never a result limit.
    try:
        return sum(len(container[key]) for container,key,_ in locations(body))>=1024*1024
    except (TypeError,ValueError,KeyError):
        return False


def make_wire(body):
    """Return (prefix, encoded values, length); never change the durable body."""
    metadata = dict(body)
    if isinstance(body.get("artifacts"), dict):
        metadata["artifacts"] = dict(body["artifacts"])
    if isinstance(body.get("changes"), list):
        metadata["changes"] = [dict(x) if isinstance(x,dict) else x for x in body["changes"]]
    encoded_values = []
    totals = {"artifact":0,"git":0}
    for container, key, kind in locations(metadata):
        encoded = container[key]
        h, size = hashlib.sha256(), 0
        for raw in decoded_chunks(encoded):
            h.update(raw)
            size += len(raw)
            if size > MAX_FILE:
                raise ValueError("Result file exceeds limit")
        totals[kind] += size
        if totals[kind] > MAX_TOTAL:
            raise ValueError("Result group exceeds limit")
        container[key] = {"index":len(encoded_values), "size":size, "sha256":h.hexdigest()}
        encoded_values.append(encoded)
    manifest = compact({"body":metadata, "payload_hash":canonical_hash(body)})
    if len(manifest) > MANIFEST_MAX:
        raise ValueError("Result metadata exceeds V2 limit")
    prefix = struct.pack("!I",len(manifest)) + manifest
    return prefix, encoded_values, len(prefix)+sum(totals.values())


def wire_chunks(prefix, encoded_values):
    yield prefix
    for encoded in encoded_values:
        yield from decoded_chunks(encoded)


def inspect_manifest(manifest):
    """Return validated ordered part descriptors and per-group totals."""
    if not isinstance(manifest, dict) or set(manifest) != {"body","payload_hash"}:
        raise ValueError("Invalid result manifest")
    body, digest = manifest["body"], manifest["payload_hash"]
    if not isinstance(body, dict) or not isinstance(digest,str) or not HASH.fullmatch(digest):
        raise ValueError("Invalid result manifest identity")
    parts, totals = [], {"artifact":0,"git":0}
    for container, key, kind in locations(body):
        desc = container[key]
        if not isinstance(desc,dict) or set(desc) != {"index","size","sha256"}:
            raise ValueError("Invalid result part")
        index, size, sha = desc["index"], desc["size"], desc["sha256"]
        if (type(index) is not int or index != len(parts) or type(size) is not int
                or not 0 <= size <= MAX_FILE or not isinstance(sha,str) or not HASH.fullmatch(sha)):
            raise ValueError("Invalid result part bounds")
        totals[kind] += size
        if totals[kind] > MAX_TOTAL:
            raise ValueError("Result group exceeds limit")
        parts.append((container,key,size,sha))
    return body,digest,parts,totals
