"""Single browser subprocess; the SQLite owner cooperatively pumps media IO."""
import json,os,queue,signal,subprocess,sys,tempfile,threading,time,uuid
from catalog_fetch_policy import validated_snapshot
from pathlib import Path
MAX_MESSAGE=24*1024*1024
class BrowserWorker:
    def __init__(self,command=None,pump=None,timeout=None,stop=None):
        self.fetch_counters = {}
        self.anonymous_manual_required = False
        if timeout is None:
            timeout=float(os.getenv('TIKTOK_CATALOG_QUERY_TIMEOUT_SECONDS','180'))
            if not 30<=timeout<=600:raise ValueError('TIKTOK_INVALID_QUERY_TIMEOUT')
        self.command=command or [sys.executable,'-u',str(Path(__file__).with_name('catalog_browser_worker.py'))]
        self.scratch=None
        self.pump=pump or (lambda:None);self.timeout=timeout;self.stop=stop;self.proc=None;self.epoch=None;self.results=queue.Queue(maxsize=8);self.manual_required=False;self.pending=None
    def _start(self):
        self.fetch_counters = {}
        self.epoch=uuid.uuid4().hex;self.results=queue.Queue(maxsize=8)
        # The coordinator owns scratch space: a killed browser cannot run its
        # TemporaryDirectory finalizers, so cleanup must outlive that process.
        self.scratch=tempfile.TemporaryDirectory(prefix='tiktok-browser-worker-')
        try:
            self.proc=subprocess.Popen(self.command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,start_new_session=True,env={**os.environ,'TMPDIR':self.scratch.name,'TMP':self.scratch.name,'TEMP':self.scratch.name})
        except BaseException:
            self.scratch.cleanup();self.scratch=None
            raise
        output=self.proc.stdout;results=self.results
        def read():
            try:
                while True:
                    line=output.readline(MAX_MESSAGE+1)
                    if not line:break
                    if len(line)>MAX_MESSAGE:break
                    value=json.loads(line)
                    results.put(value,timeout=1)
            except Exception:pass
            finally:
                try:results.put({'workerClosed':True},timeout=.1)
                except queue.Full:pass
        threading.Thread(target=read,daemon=True).start()
    def submit(self,name,kind,cursor='0',item_id=None):
        if self.pending:raise RuntimeError('TIKTOK_QUERY_ALREADY_PENDING')
        if self.proc is None:self._start()
        rid=uuid.uuid4().hex
        job={'requestId':rid,'epoch':self.epoch,'name':name,'kind':kind,'cursor':cursor,'itemId':item_id}
        try:self.proc.stdin.write(json.dumps(job)+'\n');self.proc.stdin.flush()
        except (BrokenPipeError,OSError):self.close();raise RuntimeError('TIKTOK_BROWSER_TRANSPORT_FAILED') from None
        self.pending=rid
        return rid
    def __call__(self,name,kind,cursor='0',item_id=None):
        rid=self.submit(name,kind,cursor,item_id)
        effective_timeout=max(self.timeout,570) if kind in ('followers','following') else self.timeout
        deadline=time.monotonic()+effective_timeout
        try:
            while time.monotonic()<deadline:
                if self.stop and self.stop.is_set():
                    self.close();raise RuntimeError('TIKTOK_STOPPING')
                try:self.pump()
                except BaseException:
                    self.close()
                    raise
                try:row=self.results.get(timeout=.05)
                except queue.Empty:continue
                if row.get('workerClosed'):
                    self.close();raise RuntimeError('TIKTOK_BROWSER_TRANSPORT_FAILED')
                if row.get('requestId')!=rid or row.get('epoch')!=self.epoch:continue
                self.fetch_counters = validated_snapshot(row.get('fetchCounters', {}))
                self.manual_required=row.get('manualRequired',False)
                self.anonymous_manual_required = row.get('anonymousManualRequired') is True
                if row.get('error'):
                    error=RuntimeError(row['error']);retry=row.get('retryAfter')
                    error.browser_diagnostic=row.get('diagnostic')
                    if isinstance(retry,(int,float)) and 0<retry<=604800:error.retry_after=retry
                    raise error
                return row['result']
            self.close();raise RuntimeError('TIKTOK_BROWSER_QUERY_TIMEOUT')
        finally:self.pending=None
    def idle(self):pass
    def close(self):
        proc=self.proc;self.proc=None;self.pending=None
        if not proc:return
        try:
            # Let the owner close Chromium before signalling its descendants.
            try:proc.terminate()
            except ProcessLookupError:pass
            try:proc.wait(timeout=20)
            except subprocess.TimeoutExpired:pass
        finally:
            # A reaped group leader does not mean Chromium and its descendants
            # exited. Kill the remaining group before closing stdout: the reader
            # thread can hold that pipe's lock while an orphan keeps it open.
            try:os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            try:proc.wait(timeout=5)
            except subprocess.TimeoutExpired:pass
            finally:
                for f in (proc.stdin,proc.stdout):
                    if f:
                        try:f.close()
                        except OSError:pass
                if self.scratch:
                    self.scratch.cleanup();self.scratch=None
