"""Bind configured external executables to an investigation's evidence."""
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import shutil
import sys

@lru_cache(maxsize=64)
def _hash(path, size, mtime_ns, ctime_ns):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def fingerprints():
    result={}
    search=str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH','')
    for name,configured in (('yosys',os.environ.get('NETX_YOSYS','yosys')),
                            ('yosys-abc',os.environ.get('NETX_ABC','yosys-abc')),
                            ('sby','sby'), ('arisca',os.environ.get('NETX_ARISCA','arisca')),
                            ('amulet',os.environ.get('NETX_AMULET','amulet'))):
        path=shutil.which(configured,path=search)
        item={'configured':configured,'path':path}
        if name=='arisca':item['mode']=os.environ.get('NETX_ARISCA_MODE','single')
        if path:
            p=Path(path).resolve();s=p.stat()
            item.update(realpath=str(p),sha256=_hash(str(p),s.st_size,s.st_mtime_ns,s.st_ctime_ns))
        result[name]=item
    return result
