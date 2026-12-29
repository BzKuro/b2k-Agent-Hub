import base64
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from hub.artifacts import artifact_slice, CHUNK, MAX_PAGE
from hub.store import Store


class TrackingBlob:
    def __init__(self, blob, reads):
        self.blob = blob
        self.reads = reads

    def __enter__(self):
        self.blob.__enter__()
        return self

    def __exit__(self, *args):
        return self.blob.__exit__(*args)

    def __len__(self):
        return len(self.blob)

    def seek(self, offset):
        return self.blob.seek(offset)

    def read(self, length):
        self.reads.append(length)
        return self.blob.read(length)


class TrackingConnection:
    def __init__(self, conn, reads):
        self.conn = conn
        self.reads = reads

    def execute(self, sql, args=()):
        if sql.startswith("SELECT"):
            assert sql.startswith("SELECT rowid AS blob_rowid,name,size,sha256 "), sql
        return self.conn.execute(sql, args)

    def blobopen(self, *args, **kwargs):
        return TrackingBlob(self.conn.blobopen(*args, **kwargs), self.reads)


class ArtifactSliceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "hub.db")
        self.id = self.store.submit("fixtures", "offline")["id"]
        self.reads = []

    def put(self, name, data, kind="output"):
        with self.store.db(True) as c:
            self.store._file(c, self.id, kind, name, data)
            return c.execute("SELECT id FROM files WHERE task_id=? AND kind=? AND name=?",
                             (self.id, kind, name)).fetchone()["id"]

    def page(self, aid, offset=0, length=6000, encoding="text"):
        @contextmanager
        def track():
            with self.store.db() as c:
                yield TrackingConnection(c, self.reads)

        class Proxy:
            db = staticmethod(track)

        return artifact_slice(Proxy(), aid, offset, length, encoding)

    def test_utf8_character_offsets_and_split_codepoint(self):
        text = "a" * (CHUNK - 1) + "中🙂\x00文é" + "b" * (CHUNK + 30)
        raw = text.encode("utf-8")
        aid = self.put("中文.txt", raw)
        page = self.page(aid, CHUNK - 2, 7)
        self.assertEqual(page["data"], text[CHUNK - 2:CHUNK + 5])
        self.assertEqual(page["offset"], CHUNK - 2)
        self.assertEqual(page["next_offset"], CHUNK + 5)
        self.assertEqual(page["size"], len(raw))
        self.assertEqual(page["sha256"], self.store.artifact(aid)["sha256"])
        self.assertTrue(self.reads)
        self.assertLessEqual(max(self.reads), CHUNK)
        self.assertEqual(self.page(aid, len(text)-1, 12)["data"], "b")
        self.assertIsNone(self.page(aid, len(text), 12)["next_offset"])
        self.assertEqual(self.page(aid, len(text)+10, 12)["data"], "")

    def test_binary_page_reads_only_requested_range(self):
        raw = bytes(range(256)) * 16384
        aid = self.put("binary.bin", raw)
        offset = 1024 * 1024 + 23
        page = self.page(aid, offset, 39, "base64")
        self.assertEqual(base64.b64decode(page["data"]), raw[offset:offset+39])
        self.assertEqual(page["next_offset"], offset+39)
        self.assertEqual(self.reads, [39])
        self.assertEqual(self.page(aid, len(raw)+9, 39, "base64")["data"], "")
        self.assertIsNone(self.page(aid, len(raw), 39, "base64")["next_offset"])

    def test_invalid_trailing_utf8_even_if_requested_page_is_valid(self):
        aid = self.put("bad.txt", b"a" * (CHUNK + 1) + b"\xf0\x9f")
        with self.assertRaisesRegex(ValueError, "Binary artifact"):
            self.page(aid, 0, 10)

    def test_empty_artifact_and_page_limits(self):
        empty = self.put("empty", b"")
        for encoding in ("text", "base64"):
            page = self.page(empty, -10, 0, encoding)
            self.assertEqual(page["offset"], 0)
            self.assertEqual(page["data"], "")
            self.assertIsNone(page["next_offset"])
        aid = self.put("long.txt", b"z" * (MAX_PAGE+5))
        self.assertEqual(len(self.page(aid, -1, 99_999)["data"]), MAX_PAGE)
        self.assertEqual(self.page(aid, 0, -1)["next_offset"], 1)

    def test_follow_up_explicit_output_selection_preserves_legacy_default(self):
        parent = self.store.submit("parent", "synthetic", files={"input.txt": b"original"})
        claim = self.store.claim("fixture")
        self.assertEqual(claim["id"], self.id)
        self.store.finish(claim["id"], claim["lease"], "fixture", "succeeded")
        claim = self.store.claim("fixture")
        self.assertEqual(claim["id"], parent["id"])
        self.store.finish(claim["id"], claim["lease"], "fixture", "succeeded",
                          artifacts={"a.txt": b"a", "b.txt": b"b"})
        outputs = self.store.get(parent["id"])["artifacts"]
        selected = next(x["id"] for x in outputs if x["name"] == "b.txt")
        for selection, expected in ((None, {"input.txt", "a.txt", "b.txt"}),
                                    ([], {"input.txt"}),
                                    ([selected], {"input.txt", "b.txt"})):
            child = self.store.follow_up(parent["id"], "synthetic follow-up",
                                         artifact_ids=selection)
            names = {x["name"] for x in self.store.get(child["id"])["inputs"]}
            self.assertEqual(names, expected)

    def test_reject_input_and_bad_encoding(self):
        aid = self.put("input.txt", b"input", kind="input")
        with self.assertRaisesRegex(ValueError, "Artifact not found"):
            self.page(aid)
        with self.assertRaisesRegex(ValueError, "Invalid encoding"):
            self.page(aid, encoding="other")


if __name__ == "__main__":
    unittest.main()
