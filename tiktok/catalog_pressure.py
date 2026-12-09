"""Shared, rebuildable I/O pressure summary; no durable task data."""
import json,os,time
from pathlib import Path
_cache={'at':0,'file':None,'value':None}
def archive_limits(state_dir):
    if os.getenv('ARCHIVE_PRESSURE_ENABLED')!='1':return {'downloadConcurrency':3,'allowHistoricalDiscovery':True}
    mono=time.monotonic();wall=time.time();file=Path(state_dir)/'io-pressure.json'
    if _cache['file']!=file or _cache['at']==0 or mono-_cache['at']>5:
        try:value=json.loads(file.read_text())
        except (OSError,ValueError):value=None
        _cache.update(at=mono,file=file,value=value)
    s=_cache['value']
    at=s.get('at') if isinstance(s,dict) else None
    conc=s.get('downloadConcurrency') if isinstance(s,dict) else None
    if (
        not isinstance(s,dict)
        or isinstance(at,bool) or not isinstance(at,(int,float))
        or wall*1000-at>30000 or wall*1000<at-5000
        or isinstance(conc,bool) or conc not in (1,2,3)
    ):
        return {'downloadConcurrency':1,'allowHistoricalDiscovery':False}
    return {'downloadConcurrency':conc,'allowHistoricalDiscovery':s.get('allowHistoricalDiscovery') is True}
