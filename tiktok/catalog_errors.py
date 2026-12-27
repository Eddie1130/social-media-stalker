"""Stable classifications without retaining private exception text."""
from dataclasses import dataclass
import json,re,traceback,sqlite3
from pathlib import Path
@dataclass(frozen=True)
class Failure:
    category: str
    safe_code: str
    retryable: bool

def sqlite_busy(error):
    code = getattr(error, 'sqlite_errorcode', None)
    return (isinstance(error, sqlite3.OperationalError) and isinstance(code, int)
            and (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


def classify_failure(error,response_meta=None):
    if sqlite_busy(error):return Failure('storage_busy','TIKTOK_SQLITE_BUSY',True)
    if isinstance(error,sqlite3.Error):return Failure('database','TIKTOK_SQLITE_FAILED',False)
    if isinstance(error,OSError) and getattr(error,'errno',None) in (13,28,30):return Failure('storage','TIKTOK_STORAGE_FAILED',False)
    if isinstance(error,json.JSONDecodeError):return Failure('parse_contract','TIKTOK_RESPONSE_INVALID',False)
    text=str(error)
    if (
        text == "TIKTOK_NETWORK_FAILED"
        or isinstance(error,TimeoutError)
        or any('timeout' in cls.__name__.lower() for cls in type(error).__mro__)
        or 'net::ERR_' in text
    ):
        return Failure('network','TIKTOK_NETWORK_FAILED',False)
    if text == 'TIKTOK_WAF_CHALLENGE':return Failure('captcha',text,False)
    if 'CAPTCHA' in text:return Failure('captcha','TIKTOK_CAPTCHA_REQUIRED',False)
    if any(x in text for x in ('LOGIN','COOKIE','SESSION_INVALID','AUTH')):return Failure('auth','TIKTOK_AUTH_REQUIRED',False)
    if (response_meta or {}).get('status')==429 or 'RATE_LIMIT' in text:return Failure('rate_limit','TIKTOK_RATE_LIMITED',False)
    if 'EMPTY_RESPONSE' in text:return Failure('empty_response','TIKTOK_EMPTY_RESPONSE',True)
    if 'BROWSER_START_FAILED' in text:return Failure('transport','TIKTOK_BROWSER_START_FAILED',True)
    if 'BROWSER_TRANSPORT' in text or type(error).__name__=='TargetClosedError':return Failure('transport','TIKTOK_BROWSER_TRANSPORT_FAILED',True)
    if 'POST_FETCH_FAILED' in text:return Failure('network','TIKTOK_POST_FETCH_FAILED',True)
    if 'HTTP_REJECTED' in text:return Failure('http','TIKTOK_HTTP_REJECTED',False)
    if text=='TIKTOK_STOPPING':return Failure('stopping','TIKTOK_STOPPING',False)
    upper=text.upper()
    if 'TIMEOUT' in upper or 'TIMED OUT' in upper:
        return Failure('network','TIKTOK_NETWORK_FAILED',False)
    return Failure('parse_contract',text if re.fullmatch(r'TIKTOK_[A-Z0-9_]{1,64}',text) else 'TIKTOK_PROVIDER_FAILED',False)


def safe_diagnostic(error):
    """Keep stack locations and exception type, never private exception text."""
    network = re.search(r'\bnet::(ERR_[A-Z_]+)\b', str(error))
    return {
        **({'postResponse': error.post_trace} if hasattr(error, 'post_trace') else {}),
        'exception': type(error).__name__,
        'errno': getattr(error, 'errno', None) if isinstance(error, OSError) else None,
        'sqliteCode': getattr(error, 'sqlite_errorcode', None) if isinstance(error, sqlite3.Error) else None,
        'networkError': network.group(1) if network else None,
        'frames': [{'file': Path(frame.filename).name, 'line': frame.lineno,
                    'function': frame.name}
                   for frame in traceback.extract_tb(error.__traceback__)[-8:]],
    }
