"""Single browser subprocess; the SQLite owner cooperatively pumps media IO."""
import json,os,queue,signal,subprocess,sys,tempfile,threading,time,uuid
from collections import deque
from catalog_fetch_policy import validated_snapshot
from catalog_metrics import BrowserLifecycle
from catalog_regular_browser import _terminate_pgid, _valid_pgid
from pathlib import Path
MAX_MESSAGE=24*1024*1024


class BrowserWorker:
    def __init__(self,command=None,pump=None,timeout=None,stop=None):
        self._lifecycle = BrowserLifecycle()
        self._updates = deque(maxlen=1)
        self._last_sequence = 0
        self._reader = None
        self._chrome_pgid_lock = threading.Lock()
        self._active_chrome_epoch = None
        self._chrome_pgids = set()
        self.fetch_counters = {}
        self.anonymous_manual_required = False
        if timeout is None:
            timeout=float(os.getenv('TIKTOK_CATALOG_QUERY_TIMEOUT_SECONDS','180'))
            if not 30<=timeout<=600:raise ValueError('TIKTOK_INVALID_QUERY_TIMEOUT')
        self.command=command or [sys.executable,'-u',str(Path(__file__).with_name('catalog_browser_worker.py'))]
        self.scratch=None
        self.pump=pump or (lambda:None);self.timeout=timeout;self.stop=stop;self.proc=None;self.epoch=None;self.results=queue.Queue(maxsize=8);self.manual_required=False;self.pending=None
    @property
    def browser_lifecycle(self):
        self.idle()
        return self._lifecycle.snapshot()

    def _start(self):
        self.fetch_counters = {}
        self.epoch=uuid.uuid4().hex;self.results=queue.Queue(maxsize=8)
        # The coordinator owns scratch space: a killed browser cannot run its
        # TemporaryDirectory finalizers, so cleanup must outlive that process.
        self.scratch=tempfile.TemporaryDirectory(prefix='tiktok-browser-worker-')
        try:
            self.proc=subprocess.Popen(self.command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,start_new_session=True,env={**os.environ,'TMPDIR':self.scratch.name,'TMP':self.scratch.name,'TEMP':self.scratch.name})
        except BaseException:
            self._lifecycle.increment("startFailures")
            self.scratch.cleanup();self.scratch=None
            raise
        self._lifecycle.new_epoch()
        with self._chrome_pgid_lock:
            self._active_chrome_epoch = self.epoch
            self._chrome_pgids.clear()
        # Idle close reports are absolute. Coalesce them separately so they
        # never fill the result queue or interfere with request matching.
        updates = self._updates = deque(maxlen=1)
        self._last_sequence = 0
        epoch = self.epoch
        output=self.proc.stdout;results=self.results
        def read():
            sequence = 0
            try:
                while True:
                    line=output.readline(MAX_MESSAGE+1)
                    if not line:break
                    if len(line)>MAX_MESSAGE:break
                    value=json.loads(line)
                    if not isinstance(value, dict):
                        break
                    if value.get("chromePgidOnly") is True:
                        if value.get("epoch") == epoch:
                            self._observe_chrome_pgid(
                                value.get("chromePgid"),
                                value.get("closedPgid"),
                                expected_epoch=epoch,
                            )
                        continue
                    sequence += 1
                    if value.get("lifecycleOnly") is True:
                        if value.get("epoch") == epoch:
                            updates.append((sequence, value.get("browserLifecycle")))
                        continue
                    value["_readSequence"] = sequence
                    results.put(value,timeout=1)
            except Exception:pass
            finally:
                try:results.put({'workerClosed':True},timeout=.1)
                except queue.Full:pass
        self._reader = threading.Thread(target=read,daemon=True)
        self._reader.start()
    def submit(self,name,kind,cursor='0',item_id=None):
        if self.pending:raise RuntimeError('TIKTOK_QUERY_ALREADY_PENDING')
        self.idle()
        if self.proc is None:self._start()
        rid=uuid.uuid4().hex
        job={'requestId':rid,'epoch':self.epoch,'name':name,'kind':kind,'cursor':cursor,'itemId':item_id}
        try:self.proc.stdin.write(json.dumps(job)+'\n');self.proc.stdin.flush()
        except (BrokenPipeError,OSError):
            self._lifecycle.increment("disconnects")
            self.close()
            raise RuntimeError('TIKTOK_BROWSER_TRANSPORT_FAILED') from None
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
                    self._lifecycle.increment("disconnects")
                    self.close();raise RuntimeError('TIKTOK_BROWSER_TRANSPORT_FAILED')
                if row.get('requestId')!=rid or row.get('epoch')!=self.epoch:continue
                if "browserLifecycle" in row:
                    self._last_sequence = row.get("_readSequence", self._last_sequence)
                    self._lifecycle.observe(row["browserLifecycle"])
                self.fetch_counters = validated_snapshot(row.get('fetchCounters', {}))
                self.manual_required=row.get('manualRequired',False)
                self.anonymous_manual_required = row.get('anonymousManualRequired') is True
                if row.get('error'):
                    error=RuntimeError(row['error']);retry=row.get('retryAfter')
                    error.browser_diagnostic=row.get('diagnostic')
                    if isinstance(retry,(int,float)) and 0<retry<=604800:error.retry_after=retry
                    raise error
                return row['result']
            self._lifecycle.increment("timeouts")
            self.close();raise RuntimeError('TIKTOK_BROWSER_QUERY_TIMEOUT')
        finally:self.pending=None
    def idle(self):
        if self.pending is None and self._updates:
            # An older idle frame can arrive between submit and its reply.
            # Reader order is local to the pipe, never supplied by the child.
            sequence, snapshot = self._updates.pop()
            if sequence > self._last_sequence:
                self._lifecycle.observe(snapshot)
                self._last_sequence = sequence
    def _observe_chrome_pgid(self, pgid, closed_pgid=None, *, expected_epoch=None):
        with self._chrome_pgid_lock:
            if expected_epoch is not None and expected_epoch != self._active_chrome_epoch:
                return
            if _valid_pgid(closed_pgid):
                self._chrome_pgids.discard(closed_pgid)
            if pgid is None:
                if closed_pgid is None:
                    self._chrome_pgids.clear()
            elif _valid_pgid(pgid):
                self._chrome_pgids.add(pgid)

    def _drain_chrome_pgids(self, exclude_pgid=None, *, clear_epoch=False):
        with self._chrome_pgid_lock:
            pgids = [p for p in self._chrome_pgids if p != exclude_pgid]
            self._chrome_pgids.clear()
            if clear_epoch:
                self._active_chrome_epoch = None
        for pgid in pgids:
            _terminate_pgid(pgid)

    def close(self):
        proc=self.proc;self.proc=None;self.pending=None
        if not proc:
            self._drain_chrome_pgids(clear_epoch=True)
            return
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
                if self._reader is not None:
                    self._reader.join(timeout=.1)
                self._drain_chrome_pgids(exclude_pgid=proc.pid)
                for f in (proc.stdin,proc.stdout):
                    if f:
                        try:f.close()
                        except OSError:pass
                if self._reader is not None:
                    self._reader.join(timeout=.2)
                    self._reader = None
                self._drain_chrome_pgids(exclude_pgid=proc.pid, clear_epoch=True)
                self.idle()
                if self.scratch:
                    self.scratch.cleanup();self.scratch=None
