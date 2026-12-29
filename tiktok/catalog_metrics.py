"""Bounded, private aggregate metrics; never retain request payloads."""
import math,threading
from functools import wraps
def synchronized(fn):
    @wraps(fn)
    def wrapped(self,*args,**kwargs):
        with self.lock:return fn(self,*args,**kwargs)
    return wrapped
NAMES=set('settings_commit event_loop api_slot api_http reply_queue reply_total browser_query browser_navigation browser_restart media_download media_bytes media_fsync queue_added queue_completed queue_failed'.split())
DIMENSIONS={'reason':('transport','park','memory'),'platform':('ig','x','tt'),'lane':('interactive','media','notice','story','video','content'),'kind':('post','repost','story','profile','like','followers','following'),'outcome':('ok','error','retry','cancelled')}
BOUNDS=(1,5,10,25,50,100,250,500,1000,2000,5000,10000,30000,60000,180000,float('inf'))
class PerformanceMetrics:
    def __init__(self,max_series=128):
        self.max_series=max_series;self.data={};self.dropped=0;self.lock=threading.RLock()
    @synchronized
    def record(self,name,value,dimensions=None):
        tags=dimensions or {}
        if name not in NAMES or not math.isfinite(value) or any(v not in DIMENSIONS.get(k,()) for k,v in tags.items()):
            raise ValueError('INVALID_PERFORMANCE_METRIC')
        key=(name,tuple(sorted(tags.items())))
        if key not in self.data:
            if len(self.data)>=self.max_series:
                self.dropped+=1;return
            self.data[key]={'name':name,'dimensions':dict(key[1]),'count':0,'sum':0,'max':0,'buckets':[0]*len(BOUNDS)}
        row=self.data[key];value=max(0,value);row['count']+=1;row['sum']+=value;row['max']=max(row['max'],value)
        row['buckets'][next(i for i,b in enumerate(BOUNDS) if value<=b)]+=1
    @synchronized
    def snapshot(self):
        result=[]
        for row in self.data.values():
            item={k:v for k,v in row.items() if k!='buckets'}
            for label,p in [('p50',.5),('p95',.95)]:
                n=0
                for bound,count in zip(BOUNDS,row['buckets']):
                    n+=count
                    if n>=math.ceil(row['count']*p):item[label]=min(bound,row['max']);break
            result.append(item)
        return {'dropped':self.dropped,'series':result}
metrics=PerformanceMetrics()
record=metrics.record
snapshot=metrics.snapshot


_MAX_COUNTER = 2**53 - 1
_LIFECYCLE_FIELDS = {
    "launches": None, "launchFailures": None, "closeFailures": None,
    "closes": dict.fromkeys(("idle", "age", "memory", "transport", "challenge",
                             "fresh", "shutdown", "identity", "park", "other")),
    "reclaim": dict.fromkeys(("triggers", "parks", "failures")),
    "navigation": dict.fromkeys(("chrome_spawns", "goto_attempts", "goto_successes")),
    "queries": {
        kind: dict.fromkeys(("count", "errors", "elapsedMs", "pythonCpuMs", "pageReuses"))
        for kind in DIMENSIONS["kind"]
    },
    "supervisor": dict.fromkeys(("starts", "startFailures", "timeouts", "disconnects",
                                 "invalidSnapshots")),
}


def validated_browser_lifecycle(data):
    """Copy only anonymous, bounded counters. Shared by IPC and the NAS sampler."""
    def checked(value, schema):
        if schema is None:
            if type(value) is int and 0 <= value <= _MAX_COUNTER:
                return value
        elif isinstance(value, dict) and value.keys() <= schema.keys():
            return {key: checked(item, schema[key]) for key, item in value.items()}
        raise ValueError("TIKTOK_INVALID_BROWSER_LIFECYCLE")

    return checked(data, _LIFECYCLE_FIELDS)


def _add_snapshot(base, current, previous):
    """Reject regressions inside one epoch and never change published dictionaries."""
    if not isinstance(current, dict):
        if current < previous or base + current > _MAX_COUNTER:
            raise ValueError("TIKTOK_INVALID_BROWSER_LIFECYCLE")
        return base + current
    if not previous.keys() <= current.keys():
        raise ValueError("TIKTOK_INVALID_BROWSER_LIFECYCLE")
    result = base.copy()
    for key, value in current.items():
        empty = {} if isinstance(value, dict) else 0
        result[key] = _add_snapshot(base.get(key, empty), value, previous.get(key, empty))
    return result


class BrowserLifecycle:
    """Accumulate absolute child snapshots once per worker epoch."""
    def __init__(self):
        self._supervisor = dict.fromkeys(_LIFECYCLE_FIELDS["supervisor"], 0)
        self._total = {}
        self._base = {}
        self._previous = {}

    def increment(self, key):
        self._supervisor[key] += 1

    def new_epoch(self):
        self.increment("starts")
        self._base = self._total
        self._previous = {}

    def observe(self, data):
        try:
            current = validated_browser_lifecycle(data)
            if "supervisor" in current:
                raise ValueError("TIKTOK_INVALID_BROWSER_LIFECYCLE")
            self._total = _add_snapshot(self._base, current, self._previous)
            self._previous = current
        except ValueError:
            # Telemetry must never discard an otherwise valid query or its error.
            self.increment("invalidSnapshots")

    def snapshot(self):
        return validated_browser_lifecycle({**self._total, "supervisor": self._supervisor})
