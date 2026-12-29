"""Private stdin/stdout protocol. Exactly one owner of the persistent profile."""
import json,os,re,select,signal,sys
from catalog_errors import classify_failure, safe_diagnostic
from catalog_metrics import validated_browser_lifecycle
from catalog_regular_browser import set_chrome_pgid_callback


def _snapshot(session):
    try:
        return validated_browser_lifecycle(session.lifecycle_snapshot())
    except (ValueError, TypeError, AttributeError):
        # The parent counts rejected snapshots without losing the query.
        return None


def _write_ipc(writer, payload):
    writer.write(json.dumps(payload) + "\n")
    writer.flush()


def _close_update(writer, session, epoch):
    if epoch is not None and hasattr(session, "lifecycle_snapshot"):
        _write_ipc(writer, {"epoch": epoch, "lifecycleOnly": True,
                            "browserLifecycle": _snapshot(session)})


def _chrome_pgid_update(writer, pgid, closed_pgid, epoch):
    if epoch is None:
        return
    payload = {"epoch": epoch, "chromePgidOnly": True, "chromePgid": pgid}
    if closed_pgid is not None:
        payload["closedPgid"] = closed_pgid
    _write_ipc(writer, payload)

def serve(reader,writer,session,idle_seconds=1):
    epoch = None
    previous_callback = set_chrome_pgid_callback(
        lambda pgid, closed_pgid=None: _chrome_pgid_update(writer, pgid, closed_pgid, epoch)
    )
    try:
        while True:
            ready,_,_=select.select([reader],[],[],idle_seconds)
            if not ready:
                had_browser = getattr(session, "browser", None) is not None
                session.idle()
                if had_browser and session.browser is None:
                    _close_update(writer, session, epoch)
                continue
            line=reader.readline(65537)
            if not line:break
            if len(line)>65536:raise ValueError('TIKTOK_QUERY_TOO_LARGE')
            job=json.loads(line)
            if not re.fullmatch(r'[a-z0-9_][a-z0-9_.]{0,23}',str(job.get('name',''))) or job.get('kind') not in ('story','post','repost','profile','like','followers','following'):raise ValueError('TIKTOK_QUERY_INVALID')
            row={'requestId':job['requestId'],'epoch':job['epoch']}
            epoch = job['epoch']
            try:row['result']=session(job['name'],job['kind'],job.get('cursor','0'),job.get('itemId'))
            except Exception as error:
                row['error']=classify_failure(error).safe_code
                row['diagnostic']=safe_diagnostic(error)
                retry=getattr(error,'retry_after',None)
                if isinstance(retry,(int,float)) and 0<retry<=604800:row['retryAfter']=retry
            row['manualRequired']=session.manual_required
            row['anonymousManualRequired']=getattr(session, 'anonymous_manual_required', False) is True
            if hasattr(session, 'policy'):
                row['fetchCounters'] = session.policy.snapshot()
            if hasattr(session, "lifecycle_snapshot"):
                row["browserLifecycle"] = _snapshot(session)
            _write_ipc(writer, row)
    finally:
        had_browser = getattr(session, "browser", None) is not None
        try:
            session.close()
        finally:
            set_chrome_pgid_callback(previous_callback)
            if had_browser:
                _close_update(writer, session, epoch)

def main():
    os.environ['TIKTOK_BROWSER_CHILD_PROCESS']='1'
    ipc_writer=sys.stdout
    sys.stdout=sys.stderr
    from catalog_worker import SessionProvider
    def stop(*_):raise SystemExit(0)
    signal.signal(signal.SIGTERM,stop)
    serve(sys.stdin,ipc_writer,SessionProvider())

if __name__=='__main__':main()
