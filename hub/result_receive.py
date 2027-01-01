"""Bounded reader and ordinary-disk budget for private V2 finish requests."""
import asyncio
import base64
import errno
import hashlib
import json
import os
import struct
import tempfile
import threading
from starlette.requests import ClientDisconnect
from anyio import CancelScope

from .control_space import DeferredDelivery, LOW_BYTES, WAL_HIGH
from .result_wire import CHUNK, MANIFEST_MAX, WIRE_MAX, WireBlob, ReplayPart, canonical_parts, inspect_manifest

SPOOL_FLUSH = 4*1024*1024
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os,"sysconf") else 4096


class BodyReader:
    def __init__(self, req):
        self.stream = req.stream().__aiter__()
        self.buf = memoryview(b"")
        self.pos = 0
        self.eof = False
        lengths = req.headers.getlist("content-length")
        self.declared = None
        if lengths:
            value = lengths[0]
            if (len(lengths)!=1 or not value.isascii() or not value.isdecimal()
                    or len(value)>20 or req.headers.get("transfer-encoding")):
                raise ValueError("Invalid Content-Length")
            self.declared = int(value)
            if self.declared > WIRE_MAX:
                raise ValueError("Result too large")

    async def available(self):
        while not self.buf and not self.eof:
            try:
                self.buf = memoryview(await anext(self.stream))
            except StopAsyncIteration:
                self.eof = True
            except ClientDisconnect:
                raise ValueError("Incomplete result") from None
        return bool(self.buf)

    async def exact(self, size):
        result = bytearray()
        while len(result)<size:
            if not await self.available():
                raise ValueError("Incomplete result")
            n = min(size-len(result),len(self.buf))
            result.extend(self.buf[:n])
            self.buf = self.buf[n:]
            self.pos += n
            if self.pos > WIRE_MAX:
                raise ValueError("Result too large")
        return result

    async def end(self):
        if await self.available() or self.declared is not None and self.pos!=self.declared:
            raise ValueError("Unexpected result bytes")


class SpoolBudget:
    """No named stages survive a crash; logical reservations cover active jobs."""
    def __init__(self):
        self.lock = threading.Lock()
        self.reserved = 0
        self.count = 0

    def open(self, store, total, artifact_bytes):
        # The spool and the database/WAL may coexist. Reserve conservatively,
        # independent of the two already physical emergency control reserves.
        cost = total + 2 * artifact_bytes + 2 * 1024 * 1024
        with self.lock:
            store.control.guard("delivery")
            free,inodes,wal=store.control.pressure()
            if (self.count>=4 or free<LOW_BYTES+self.reserved+cost
                    or inodes<64+self.count+1 or wal+artifact_bytes>WAL_HIGH):
                raise DeferredDelivery("Ordinary result spool temporarily lacks storage budget")
            try:
                stream=tempfile.TemporaryFile(mode="w+b",dir=store.path.parent)
            except OSError:
                raise DeferredDelivery("Ordinary result spool unavailable") from None
            self.count+=1
            self.reserved+=cost
        return Spool(self,stream,cost)

    def release(self,cost):
        with self.lock:
            self.count-=1
            self.reserved-=cost


class Spool:
    def __init__(self,budget,stream,cost):
        self.budget=budget
        self.stream=stream
        self.cost=cost
        self.fd=stream.fileno()

    def close(self):
        try:
            self.stream.close()
        finally:
            self.budget.release(self.cost)


def discard_cache(fd,offset,length):
    try:os.posix_fadvise(fd,offset,length,os.POSIX_FADV_DONTNEED)
    except OSError as exc:
        # Advisory cache hints are optional on a legitimate filesystem;
        # fdatasync errors still propagate and preserve the durable outbox.
        if exc.errno not in (errno.EINVAL,errno.ENOSYS,errno.EOPNOTSUPP):raise


def write_all(fd, offset, data):
    view=memoryview(data)
    while view:
        written=os.pwrite(fd,view,offset)
        if not written:
            raise OSError("Incomplete spool write")
        offset+=written
        view=view[written:]


async def disk(fn,fd,*args):
    # Give the operation its own descriptor, so even repeated cancellation
    # cannot make a delayed pwrite act on an fd re-used by a later request.
    owned=os.dup(fd)
    def call():
        try:return fn(owned,*args)
        finally:os.close(owned)
    try:future=asyncio.get_running_loop().run_in_executor(None,call)
    except BaseException:
        os.close(owned)
        raise
    try:return await asyncio.shield(future)
    except asyncio.CancelledError:
        # Retain the spool and physical reservation through operation exit,
        # even if the ASGI task receives another cancellation meanwhile.
        with CancelScope(shield=True):
            while not future.done():
                try:await asyncio.shield(future)
                except asyncio.CancelledError:continue
                except Exception:break
            if future.done() and not future.cancelled():future.exception()
        raise


def no_duplicates(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ValueError("Duplicate result manifest key")
        result[key]=value
    return result


async def receive(req,store,budget,receipt_check):
    """Receive all bytes and verify hashes before returning an owned spool."""
    reader=BodyReader(req)
    size=struct.unpack("!I",await reader.exact(4))[0]
    if not 0<size<=MANIFEST_MAX:
        raise ValueError("Invalid result manifest length")
    manifest=json.loads(await reader.exact(size),object_pairs_hook=no_duplicates)
    body,digest,parts,totals=inspect_manifest(manifest)
    total=sum(totals.values())
    if reader.declared is not None and reader.declared!=reader.pos+total:
        raise ValueError("Result Content-Length mismatch")
    # The actual authenticated receipt check can avoid any spool allocation
    # for an already committed or stale lease.
    receipt=await receipt_check(body,digest)
    if receipt["state"]!="pending":
        # Reconstruct the *actual* legacy canonical digest in upload order,
        # including all metadata and raw bytes. A declared receipt hash is
        # not proof that this replay's content matches the original. No file
        # allocation or external writes are needed for any terminal replay.
        for index,(container,key,length,sha) in enumerate(parts):
            container[key]=ReplayPart(index,length,sha)
        digest_actual=hashlib.sha256()
        index=0
        for part in canonical_parts(body,replay=True):
            if isinstance(part,ReplayPart):
                if part.index!=index:raise ValueError("Unexpected result part order")
                index+=1
                h=hashlib.sha256()
                left=part.size
                digest_actual.update(b'"')
                while left:
                    chunk=await reader.exact(min(CHUNK,left))
                    h.update(chunk)
                    digest_actual.update(base64.b64encode(chunk))
                    left-=len(chunk)
                digest_actual.update(b'"')
                if h.hexdigest()!=part.sha256:raise ValueError("Result part digest mismatch")
            else:digest_actual.update(part)
        await reader.end()
        if index!=len(parts) or digest_actual.hexdigest()!=digest:
            raise ValueError("Result payload hash mismatch")
        return receipt,None,None,None
    spool=budget.open(store,total,totals["artifact"])
    try:
        if total:
            await disk(os.posix_fallocate,spool.fd,0,total)
        offset=0
        flushed=0
        for container,key,length,sha in parts:
            h=hashlib.sha256()
            left=length
            start=offset
            while left:
                chunk=await reader.exact(min(CHUNK,left))
                h.update(chunk)
                await disk(write_all,spool.fd,offset,chunk)
                offset+=len(chunk)
                left-=len(chunk)
                # Bound dirty spool pages throughout the upload, rather than
                # relying entirely on reclaim at memory.max. The authoritative
                # result still lives in the Worker's durable outbox.
                end=offset//PAGE*PAGE
                if end-flushed>=SPOOL_FLUSH:
                    await disk(os.fdatasync,spool.fd)
                    if hasattr(os,"posix_fadvise"):
                        await disk(discard_cache,spool.fd,flushed,end-flushed)
                    flushed=end
            if h.hexdigest()!=sha:
                raise ValueError("Result part digest mismatch")
            container[key]=WireBlob(spool.fd,start,length,sha)
        await reader.end()
        if total:
            await disk(os.fdatasync,spool.fd)
            if hasattr(os,"posix_fadvise") and total>flushed:
                await disk(discard_cache,spool.fd,flushed,total-flushed)
        return None,body,digest,spool
    except BaseException:
        spool.close()
        raise
