import json,os,sys,tempfile,unittest,time,threading
from pathlib import Path
from unittest.mock import Mock,patch
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tiktok'))
import catalog_pressure
from catalog_pressure import archive_limits

class PressureTests(unittest.TestCase):
 def setUp(self):
  catalog_pressure._cache.update(at=0,file=None,value=None)

 def test_archive_limits_reads_fresh_summary_and_fails_closed_when_stale(self):
  with tempfile.TemporaryDirectory() as tmp:
   state=Path(tmp)
   with patch.dict(os.environ,{'ARCHIVE_PRESSURE_ENABLED':'0'},clear=False):
    self.assertEqual(archive_limits(state),{'downloadConcurrency':3,'allowHistoricalDiscovery':True})
   with patch.dict(os.environ,{'ARCHIVE_PRESSURE_ENABLED':'1'},clear=False):
    self.assertEqual(archive_limits(state),{'downloadConcurrency':1,'allowHistoricalDiscovery':False})
    (state/'io-pressure.json').write_text(json.dumps({'at':time.time()*1000,'downloadConcurrency':2,'allowHistoricalDiscovery':False}))
    catalog_pressure._cache.update(at=0,file=None,value=None)
    self.assertEqual(archive_limits(state),{'downloadConcurrency':2,'allowHistoricalDiscovery':False})
    (state/'io-pressure.json').write_text(json.dumps({'at':(time.time()-60)*1000,'downloadConcurrency':3,'allowHistoricalDiscovery':True}))
    catalog_pressure._cache.update(at=0,file=None,value=None)
    self.assertEqual(archive_limits(state),{'downloadConcurrency':1,'allowHistoricalDiscovery':False})

from catalog_media import delivery_parts
class SplitTests(unittest.TestCase):
 def test_split_work_is_serial_and_stop_does_not_start_ffmpeg(self):
  file=Mock();file.suffix='.mp4';file.stat.return_value.st_size=2000
  active=[0,0];lock=threading.Lock()
  def split(*args,**kwargs):
   with lock:active[0]+=1;active[1]=max(active[1],active[0])
   time.sleep(.02)
   with lock:active[0]-=1
   return [file]
  with patch('catalog_media._delivery_parts',side_effect=split):
   with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(lambda _:delivery_parts(file,limit=100),range(3)))
  self.assertEqual(active[1],1)
  stop=threading.Event();stop.set()
  with self.assertRaisesRegex(RuntimeError,'INTERRUPTED'):delivery_parts(file,limit=100,stop=stop)
