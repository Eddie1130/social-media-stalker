"""Shared, rebuildable I/O pressure summary; no durable task data."""
import json,os,time
from pathlib import Path
_cache={'at':0,'file':None,'value':None}
def archive_limits(state_dir):
    if os.getenv('ARCHIVE_PRESSURE_ENABLED')!='1':return {'downloadConcurrency':3,'allowHistoricalDiscovery':True}
    now=time.time();file=Path(state_dir)/'io-pressure.json'
    if _cache['file']!=file or now-_cache['at']>5:
        try:value=json.loads(file.read_text())
        except (OSError,ValueError):value=None
        _cache.update(at=now,file=file,value=value)
    s=_cache['value']
    if not s or not isinstance(s.get('at'),(int,float)) or now*1000-s['at']>30000 or now*1000<s['at']-5000 or s.get('downloadConcurrency') not in (1,2,3):return {'downloadConcurrency':1,'allowHistoricalDiscovery':False}
    return {'downloadConcurrency':s['downloadConcurrency'],'allowHistoricalDiscovery':s.get('allowHistoricalDiscovery') is True}
