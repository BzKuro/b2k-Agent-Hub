"""Physical /work planning and shared per-process reservations.

A reservation is deliberately a forecast, not a guarantee about arbitrary CLI
writes. Actual storage errors retain the independent Worker health fence.
"""
import hashlib
import io
import os
import tarfile
import threading
import zlib
from hub.limits import MAX_FILE,MAX_FILES,MAX_TOTAL

MiB=1024*1024
MAX_EXPANDED=80*MiB
MAX_ENTRIES=6000
CHUNK=64*1024
PROJECT_HEADROOM=3*MAX_TOTAL
TEXT_HEADROOM=MAX_TOTAL
OVERHEAD=4*MiB


class WorkspaceCapacityError(ValueError):
    """Expected lack of room, before launching the CLI."""


def rounded(n,block):
    return (n+block-1)//block*block


def input_budget(files,block):
    if not isinstance(files,list) or len(files)>MAX_FILES:
        raise ValueError("Invalid task files")
    size=allocated=0
    for item in files:
        encoded=item.get("base64")
        if not isinstance(encoded,str) or len(encoded)>4*((MAX_FILE+2)//3) or len(encoded)%4:
            raise ValueError("Invalid task file")
        n=len(encoded)//4*3-(2 if encoded.endswith("==") else 1 if encoded.endswith("=") else 0)
        if not 0<=n<=MAX_FILE:raise ValueError("Invalid task file")
        size+=n;allocated+=rounded(n,block)
    if size>MAX_TOTAL:raise ValueError("Task file budget exceeds 16 MiB")
    return allocated,len(files)


def archive_budget(raw,block,safe):
    """Estimate Git object pages without holding raw files or a second tree.

    Content-addressed duplicates need one Git object. An attributes-controlled
    raw-index retry can retain another set of objects; budget for it.
    """
    count=total=expanded=git_bytes=0
    objects=set()
    has_attributes=False
    with tarfile.open(fileobj=io.BytesIO(raw),mode="r:gz") as archive:
        for m in archive:
            parts=m.name.split("/",1)
            if len(parts)==1:
                if not m.isdir():raise ValueError("Unexpected archive layout")
                continue
            name=safe(parts[1].rstrip("/"))
            if ".git" in name.lower().split("/"):raise ValueError("Archive contains .git")
            count+=1;total+=m.size
            if count>MAX_ENTRIES or total>MAX_EXPANDED:raise ValueError("Expanded repository exceeds limits")
            if m.isdir():continue
            if not m.isfile():raise ValueError("Repository archive links/special files not supported")
            if m.size>MAX_FILE:raise ValueError("Repository file too large")
            if name.rsplit("/",1)[-1]==".gitattributes":has_attributes=True
            expanded+=rounded(m.size,block)
            h=hashlib.sha256()
            compressor=zlib.compressobj(1)
            header=("blob "+str(m.size)+"\0").encode()
            comp=len(compressor.compress(header))
            with archive.extractfile(m) as item:
                while chunk:=item.read(CHUNK):
                    h.update(chunk)
                    comp+=len(compressor.compress(chunk))
            comp+=len(compressor.flush())
            key=(m.size,h.digest())
            if key not in objects:
                objects.add(key)
                git_bytes+=rounded(comp,block)
    # Directory/index/object metadata and potentially normalized blobs.
    git_bytes=git_bytes*(2 if has_attributes else 1)
    return expanded+git_bytes+rounded(count*256,block),count+len(objects)*(2 if has_attributes else 1)+256


class WorkspaceBudget:
    def __init__(self,root):
        self.root=root
        st=os.statvfs(root)
        self.block=st.f_frsize or st.f_bsize
        self.capacity=st.f_bavail*self.block
        self.inodes=st.f_favail if st.f_files else None
        self.lock=threading.Lock()
        self.active={}

    def reserve(self,files,archive,safe):
        inputs,input_count=input_budget(files,self.block)
        tree,entry_count=archive_budget(archive,self.block,safe) if archive is not None else (0,0)
        headroom=PROJECT_HEADROOM if archive is not None else TEXT_HEADROOM
        forecast=inputs+tree+headroom+OVERHEAD
        # Input directories, possible Git metadata and future deliverables.
        inode_forecast=input_count*2+entry_count+512
        token=object()
        with self.lock:
            st=os.statvfs(self.root)
            booked=sum(v[0] for v in self.active.values())
            booked_inodes=sum(v[1] for v in self.active.values())
            if (forecast>min(st.f_bavail*self.block,max(0,self.capacity-booked))
                    or self.inodes is not None and inode_forecast>min(st.f_favail,max(0,self.inodes-booked_inodes))):
                raise WorkspaceCapacityError("Workspace capacity insufficient before launch; retry after other tasks finish or increase deployment workspace")
            self.active[token]=(forecast,inode_forecast,headroom)
        return token

    def verify_prepared(self,token):
        with self.lock:
            if token not in self.active:raise RuntimeError("Missing workspace reservation")
            headroom=sum(v[2] for v in self.active.values())
            st=os.statvfs(self.root)
            if st.f_bavail*self.block<headroom or st.f_files and st.f_favail<64:
                raise WorkspaceCapacityError("Workspace capacity insufficient after Git preparation; CLI not started")

    def release(self,token):
        with self.lock:
            del self.active[token]
