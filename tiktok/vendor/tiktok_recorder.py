import errno
import html
import re
import subprocess
import time
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from threading import Thread
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from requests import RequestException

from upload.telegram import Telegram
from core.tiktok_api import TikTokAPI
from utils.logger_manager import logger
from utils.recorder_config import RecorderConfig
from utils.video_management import VideoManagement
from utils.custom_exceptions import LiveNotFound, UserLiveError, TikTokRecorderError
from utils.enums import Mode, Error, TimeOut, TikTokError


_URL_QUERY_RE = re.compile(r'(https?://[^\s"\'<>?#]+)\?[^\s"\'<>]+')
_SENSITIVE_KV_RE = re.compile(
    r'(?i)\b(sessionid(?:_ss)?|sid_tt|sid_guard|sid_ucp_v1|ssid_ucp_v1|'
    r'msToken|ttwid|X-Bogus|X-Gnarly|X-Dynosaur|sign|signature|token|csrfToken|tt_csrf_token)'
    r'(\s*[=:]\s*)([^\s;,&"\'\)\]}]+)'
)
_COOKIE_HEADER_RE = re.compile(r'(?i)\b(cookie|set-cookie|authorization)\s*:\s*[^\r\n]+')
_HTTP_STATUS_RE = re.compile(
    r'(?:Server returned|HTTP error|status(?:_code)?[=\s]+)\s*(\d{3})\b|\b(\d{3})\s+(?:Client|Server)\s+Error',
    re.IGNORECASE,
)


def sanitize_log_text(text) -> str:
    """Remove URL query parameters, cookies, and tokens from diagnostic strings."""
    cleaned = str(text or '')
    cleaned = _COOKIE_HEADER_RE.sub(lambda m: f'{m.group(1)}: [REDACTED]', cleaned)
    cleaned = _URL_QUERY_RE.sub(r'\1?[REDACTED]', cleaned)
    cleaned = _SENSITIVE_KV_RE.sub(r'\1\2[REDACTED]', cleaned)
    return cleaned


def extract_http_status(error) -> int | None:
    """Extract an HTTP status code from StreamError, requests HTTPError, or error text."""
    status = getattr(error, 'http_status', None)
    if isinstance(status, int):
        return status
    response = getattr(error, 'response', None)
    code = getattr(response, 'status_code', None)
    if isinstance(code, int):
        return code
    match = _HTTP_STATUS_RE.search(sanitize_log_text(error))
    if match:
        raw = match.group(1) or match.group(2)
        if raw and raw.isdigit():
            return int(raw)
    return None


class StreamError(Exception):
    """Unified stream read/HTTP failure across FLV and HLS."""

    def __init__(self, message, protocol='flv', http_status=None, return_code=None):
        super().__init__(sanitize_log_text(message))
        self.protocol = protocol
        self.http_status = http_status
        self.return_code = return_code


class TikTokRecorder:
    RECONNECT_BACKOFFS = (2, 5, 10, 15)
    OBSERVATION_WINDOW_SECONDS = 75
    PAUSE_POLL_INTERVAL_SECONDS = 12
    MAX_PARTS_PER_SESSION = 10

    def __init__(self, config: RecorderConfig):
        self.tiktok = TikTokAPI(proxy=config.proxy, cookies=config.cookies)

        self.url = config.url
        self.user = config.user
        self.room_id = config.room_id
        self.mode = config.mode
        self.automatic_interval = config.automatic_interval
        self.duration = config.duration
        self.output = config.output
        self.bitrate = config.bitrate
        self.ffmpeg_path = config.ffmpeg_path
        self.use_telegram = config.use_telegram
        self._proxy = config.proxy
        self._cookies = config.cookies

        # Recording failure Telegram alerts.
        # Same user + same error is limited to
        # one alert every 10 minutes.
        self._failure_notify_times = {}
        self._failure_notify_cooldown_seconds = 600

    def _notify_recording_failure(
        self,
        user,
        reason,
    ):
        """
        Send a Telegram alert for recording failures.

        Repeated identical failures are rate-limited
        to avoid a notification every polling cycle.
        """
        if not self.use_telegram:
            return

        username = str(
            user or self.user or "unknown"
        )

        reason_text = " ".join(
            str(reason).split()
        )

        if not reason_text:
            reason_text = "Unknown recording error"

        # Keep messages reasonably short and
        # avoid using signed URLs in Telegram.
        reason_text = reason_text[:700]

        key = (
            username,
            reason_text[:180],
        )

        now = time.monotonic()

        last = self._failure_notify_times.get(
            key,
            0,
        )

        if (
            now - last
            < self._failure_notify_cooldown_seconds
        ):
            return

        self._failure_notify_times[key] = now

        safe_user = html.escape(username)
        safe_reason = html.escape(
            reason_text
        )

        try:
            Telegram().send_message(
                "⚠️ <b>TikTok recording failed</b>\n\n"
                f"👤 @{safe_user}\n"
                f"❌ {safe_reason}\n\n"
                "🔁 Automatic monitoring will continue."
            )

            logger.info(
                f"Recording failure notification sent "
                f"for @{username}."
            )

        except Exception as error:
            logger.warning(
                "Unable to send recording failure "
                f"notification: {error}"
            )

    def _tiktok_alert(self, kind, reason, stage=None):
        """Send deduplicated, HTML-escaped notifications without leaking URLs."""
        import html as _html
        import re as _re

        if not self.use_telegram:
            return

        now = time.monotonic()
        times = getattr(self, '_tiktok_alert_times', None)
        if times is None:
            times = {}
            self._tiktok_alert_times = times

        room = str(getattr(self, 'room_id', '') or '')
        key = (kind, room if kind in ('failed', 'interrupted') else '')
        cooldown = 1800 if kind == 'monitoring' else (600 if kind in ('failed', 'interrupted') else 0)
        if now - times.get(key, -1e12) < cooldown:
            return

        titles = {
            'monitoring': '⚠️ <b>TikTok monitoring failed</b>',
            'recovered': '✅ <b>TikTok monitoring recovered</b>',
            'failed': '🚨 <b>TikTok recording failed</b>',
            'interrupted': '🚨 <b>TikTok recording interrupted</b>',
        }
        title = titles.get(kind)
        if not title:
            return

        # No signed URLs or query-string secrets in Telegram alerts.
        detail = _re.sub(r'https?://\S+', '[URL]', str(reason))
        detail = _re.sub(r'(?i)(sessionid|msToken|X-Bogus|X-Gnarly|X-Dynosaur)\s*[=:]\s*\S+', r'\1=[REDACTED]', detail)
        detail = _html.escape(' '.join(detail.split())[:400])
        user = _html.escape(str(self.user or 'unknown'))
        stage_text = _html.escape(str(stage or ''))
        lines = [title, '', f'👤 @{user}']
        if stage_text:
            lines.append(f'📍 Stage: {stage_text}')
        if kind != 'recovered':
            lines.append(f'❌ {detail}')
        if kind == 'monitoring':
            lines.append('🔁 Automatic monitoring retries will continue.')
        elif kind == 'failed':
            lines.append('🔁 LIVE detected; automatic retry will continue.')
        elif kind == 'interrupted':
            lines.append('💾 Any partial recording will be preserved if possible.')
        else:
            lines.append('✅ LIVE monitoring is working again.')

        try:
            Telegram().send_message('\n'.join(lines))
            times[key] = now
            logger.info(f'Telegram {kind} alert sent for @{self.user}.')
        except Exception as e:
            logger.warning(f'Could not send {kind} alert: {type(e).__name__}')

    def _monitor_check_failed(self, stage, error):
        self._monitor_failures = getattr(self, '_monitor_failures', 0) + 1
        logger.warning(
            f'Monitoring @{self.user}: {stage} failed '
            f'({type(error).__name__}), consecutive={self._monitor_failures}'
        )
        if self._monitor_failures >= 3:
            self._monitor_alert_raised = True
            self._tiktok_alert(
                'monitoring',
                f'{type(error).__name__}: {error}',
                stage=stage,
            )

    def _monitor_check_ok(self):
        if getattr(self, '_monitor_alert_raised', False):
            self._tiktok_alert('recovered', 'Monitor API requests succeeded')
        self._monitor_alert_raised = False
        self._monitor_failures = 0

    def _wait(self, seconds: float):
        wait_fn = getattr(self, 'wait', None)
        if callable(wait_fn):
            wait_fn(seconds)
        else:
            time.sleep(seconds)

    def _tiktok_info_notice(self, message: str, identity_suffix: str = 'info'):
        """Hook for low-severity informational notices (overridden by integration worker)."""
        logger.info(sanitize_log_text(message))

    def _finish_session(self):
        """Hook invoked when a recording session (including observation) concludes."""
        return None

    def _call_finalize(self, output: str, continuing: bool = False):
        try:
            self.finalize(output, continuing=continuing)
        except TypeError:
            self.finalize(output)

    def _check_live_room_state(self, user, room_id) -> dict:
        """Query fresh TikTok user/room API and classify ended/paused/active/unknown."""
        try:
            response = self.tiktok.http_client.get(
                self.tiktok.API_URL,
                params={
                    'aid': '1988',
                    'sourceType': '54',
                    'uniqueId': user,
                    'user_is_login': 'true',
                },
                timeout=12,
            )
            http_status = getattr(response, 'status_code', None)
            if http_status in (401, 403):
                logger.warning(
                    f'@{user}: LIVE room state check blocked (http={http_status}).'
                )
                return {
                    'state': 'unknown',
                    'status': '',
                    'http_status': http_status,
                    'room_id': '',
                    'stream_id': '',
                    'waf_or_auth': True,
                }
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and str(payload.get('statusCode')) == '0':
                data = payload.get('data') or {}
                user_data = data.get('user') or {}
                live_room = data.get('liveRoom') or {}
                raw_status = live_room.get('status')
                status = str(raw_status) if raw_status is not None else ''
                observed_room = str(user_data.get('roomId') or '')
                stream_id = str(live_room.get('streamId') or '')

                if status == '4':
                    state = 'ended'
                elif observed_room and observed_room != '0' and str(room_id) and observed_room != str(room_id):
                    state = 'ended'
                elif user_data and observed_room in ('', '0') and status not in ('2', '3'):
                    state = 'ended'
                elif status == '3':
                    state = 'paused'
                elif status == '2':
                    state = 'active'
                else:
                    state = 'unknown'

                logger.info(
                    f'@{user}: LIVE room check state={state} '
                    f'(native status={status or "none"}, http={http_status})'
                )
                return {
                    'state': state,
                    'status': status,
                    'http_status': http_status,
                    'room_id': observed_room,
                    'stream_id': stream_id,
                    'waf_or_auth': False,
                }

            api_status_code = payload.get('statusCode') if isinstance(payload, dict) else None
            logger.warning(
                f'@{user}: LIVE room check unexpected statusCode={api_status_code} '
                f'(http={http_status})'
            )
            return {
                'state': 'unknown',
                'status': '',
                'http_status': http_status,
                'room_id': '',
                'stream_id': '',
                'waf_or_auth': str(api_status_code) in ('4003110', '10000', '10202'),
            }
        except Exception as error:
            http_status = extract_http_status(error)
            waf_or_auth = http_status in (401, 403)
            logger.warning(
                f'@{user}: cannot verify LIVE state: '
                f'{type(error).__name__} (http={http_status if http_status is not None else "n/a"})'
            )
            return {
                'state': 'unknown',
                'status': '',
                'http_status': http_status,
                'room_id': '',
                'stream_id': '',
                'waf_or_auth': waf_or_auth,
                'error': type(error).__name__,
            }

    def _tiktok_live_ended_after_stream_error(self, user, room_id):
        """Confirm this LIVE has really ended before claiming an interruption."""
        for attempt in range(3):
            info = self._check_live_room_state(user, room_id)
            if info['state'] == 'ended':
                logger.info(
                    f'@{user}: LIVE confirmed ended '
                    f'(native status={info["status"] or "4"}, http={info["http_status"]}); '
                    'do not send interruption alert.'
                )
                return True
            if info['state'] in ('active', 'paused'):
                logger.info(
                    f'@{user}: LIVE state={info["state"]} '
                    f'(native status={info["status"]}); checking again ({attempt + 1}/3).'
                )
            if attempt < 2 and not self.stopping():
                self._wait(2)
        return False

    def _setup(self):
        """Resolve user/room data and validate prerequisites via network calls."""
        if self.mode == Mode.FOLLOWERS:
            self.check_country_blacklisted()

            self.sec_uid = self.tiktok.get_sec_uid()
            if self.sec_uid is None:
                raise TikTokRecorderError("Failed to retrieve sec_uid.")

            logger.info("Followers mode activated\n")
        else:
            if self.url:
                self.user, self.room_id = self.tiktok.get_room_and_user_from_url(
                    self.url
                )

            if not self.user:
                self.user = self.tiktok.get_user_from_room_id(self.room_id)

            if not self.room_id:
                self.room_id = self.tiktok.get_room_id_from_user(self.user)

            self.check_country_blacklisted()

            logger.info(f"USERNAME: {self.user}" + ("\n" if not self.room_id else ""))
            if self.room_id:
                logger.info(
                    f"ROOM_ID:  {self.room_id}"
                    + ("\n" if not self.tiktok.is_room_alive(self.room_id) else "")
                )

        # If proxy was used for the initial checks, switch to a direct connection
        # for the actual stream download to avoid proxy bottlenecks
        if self._proxy:
            self.tiktok = TikTokAPI(proxy=None, cookies=self._cookies)

    def run(self):
        """Retry startup checks instead of silently exiting during an API outage."""
        if self.mode == Mode.AUTOMATIC:
            while True:
                try:
                    self._setup()
                    self._monitor_check_ok()
                    break
                except (KeyboardInterrupt, SystemExit):
                    raise
                except Exception as error:
                    self._monitor_check_failed('startup', error)
                    time.sleep(60)
            self.automatic_mode()
            return

        self._setup()
        if self.mode == Mode.MANUAL:
            self.manual_mode()
        elif self.mode == Mode.FOLLOWERS:
            self.followers_mode()

    def manual_mode(self):
        if not self.tiktok.is_room_alive(self.room_id):
            raise UserLiveError(f"@{self.user}: {TikTokError.USER_NOT_CURRENTLY_LIVE}")

        self.start_recording(self.user, self.room_id)

    def automatic_mode(self):
        """Monitor independently of streaming, with actionable alert classes."""
        while True:
            stage = 'room_id_lookup'
            try:
                self.room_id = self.tiktok.get_room_id_from_user(self.user)
                if not self.room_id:
                    raise RuntimeError('Room ID unavailable')

                stage = 'live_status_check'
                alive = self.tiktok.is_room_alive(self.room_id)
                self._monitor_check_ok()

            except (UserLiveError, LiveNotFound) as error:
                if str(TikTokError.USER_NOT_CURRENTLY_LIVE) in str(error):
                    self._monitor_check_ok()
                else:
                    self._monitor_check_failed(stage, error)
                logger.info(
                    f'Waiting {self.automatic_interval} minutes before recheck'
                )
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)
                continue

            except Exception as error:
                self._monitor_check_failed(stage, error)
                time.sleep(TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE)
                continue

            if not alive:
                logger.info(f'@{self.user}: {TikTokError.USER_NOT_CURRENTLY_LIVE}')
                logger.info(
                    f'Waiting {self.automatic_interval} minutes before recheck'
                )
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)
                continue

            # Reaching this point means the LIVE was confirmed, not merely
            # that a monitor request failed.
            self._recording_bytes = 0
            self._recording_phase = 'starting'
            self._stream_retry_failures = 0
            try:
                self.start_recording(self.user, self.room_id)
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as error:
                interrupted = (
                    self._recording_bytes >= 4096
                    and self._recording_phase == 'recording'
                )
                self._tiktok_alert(
                    'interrupted' if interrupted else 'failed',
                    f'{type(error).__name__}: {error}',
                    stage=self._recording_phase,
                )
                logger.error(
                    f'Recording @{self.user} failed: {type(error).__name__}',
                    exc_info=True,
                )
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

    def followers_mode(self):
        active_recordings = {}  # follower -> Thread

        while True:
            try:
                followers = self.tiktok.get_followers_list(self.sec_uid)

                for follower in followers:
                    if follower in active_recordings:
                        if not active_recordings[follower].is_alive():
                            logger.info(f"Recording of @{follower} finished.")
                            del active_recordings[follower]
                        else:
                            continue

                    try:
                        room_id = self.tiktok.get_room_id_from_user(follower)

                        if not room_id or not self.tiktok.is_room_alive(room_id):
                            continue

                        logger.info(f"@{follower} is live. Starting recording...")

                        thread = Thread(
                            target=self.start_recording,
                            args=(follower, room_id),
                            daemon=True,
                        )
                        thread.start()
                        active_recordings[follower] = thread

                        time.sleep(2.5)

                    except TikTokRecorderError as e:
                        logger.error(f"Error while processing @{follower}: {e}")
                        continue

                    except Exception as e:
                        logger.error(
                            f"Unexpected error processing @{follower}: {e}",
                            exc_info=True,
                        )
                        continue

                print()
                logger.info(
                    f"Waiting {self.automatic_interval} minutes for the next check..."
                )
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

            except (UserLiveError, LiveNotFound) as ex:
                logger.info(ex)
                logger.info(
                    f"Waiting {self.automatic_interval} minutes before recheck\n"
                )
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

            except (ConnectionError, RequestException, HTTPException):
                logger.error(Error.CONNECTION_CLOSED_AUTOMATIC)
                time.sleep(TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE)

    def _build_output_path(
        self,
        user: str,
        protocol: str = "flv",
        timestamp: str | None = None,
    ) -> str:
        timestamp = timestamp or time.strftime("%Y.%m.%d_%H-%M-%S", time.localtime())
        suffix = "_hls.ts" if protocol == "hls" else "_flv.mp4"
        filename = f"TK_{user}_{timestamp}{suffix}"
        if self.output:
            return str(Path(self.output) / filename)
        return filename

    def _download_hls_stream(self, live_url: str):
        """Yield MPEG-TS bytes from FFmpeg while capturing and redacting stderr."""
        cmd = [
            self.ffmpeg_path or "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-nostats",
            "-rw_timeout",
            "15000000",
        ]
        request_headers = dict(self.tiktok.get_stream_headers() or {})
        user_agent = request_headers.pop("User-Agent", None)
        if user_agent:
            cmd.extend(["-user_agent", user_agent])
        if request_headers:
            header_lines = "".join(
                f"{name}: {value}\r\n" for name, value in request_headers.items()
            )
            cmd.extend(["-headers", header_lines])
        cmd.extend(["-i", live_url, "-c", "copy", "-f", "mpegts"])
        if self.duration:
            cmd.extend(["-t", str(self.duration)])
        cmd.append("pipe:1")

        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stderr_chunks = []

        def _drain_stderr():
            total = 0
            try:
                while process.stderr:
                    data = process.stderr.read(512)
                    if not data:
                        break
                    if total < 4096:
                        stderr_chunks.append(data[: max(0, 4096 - total)])
                        total += len(data)
            except Exception:
                pass

        stderr_thread = Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        try:
            while process.stdout:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                yield chunk

            return_code = process.wait()
            stderr_thread.join(timeout=2)
            if return_code and not self.stopping():
                raw_stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")
                safe_stderr = sanitize_log_text(raw_stderr).strip()
                http_status = extract_http_status(safe_stderr)
                detail = f"FFmpeg HLS reader exited with code {return_code}"
                if http_status is not None:
                    detail += f" (http={http_status})"
                if safe_stderr:
                    first_line = next(
                        (line.strip() for line in safe_stderr.splitlines() if line.strip()),
                        "",
                    )
                    if first_line:
                        detail += f": {first_line[:200]}"
                raise StreamError(
                    detail,
                    protocol="hls",
                    http_status=http_status,
                    return_code=return_code,
                )
        finally:
            if process.stdout:
                process.stdout.close()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            stderr_thread.join(timeout=2)
            if process.stderr:
                process.stderr.close()

    def _download_stream(self, live_url: str, protocol: str):
        if protocol == "hls":
            return self._download_hls_stream(live_url)
        return self.tiktok.download_flv_stream(live_url)

    def _order_candidates_for_reconnect(
        self,
        urls: list[str],
        failed_protocol: str | None = None,
    ) -> list[str]:
        """Alternate protocols (FLV <-> HLS) during reconnect so fallback is tried promptly."""
        if not urls or failed_protocol not in ("flv", "hls"):
            return list(urls)
        other_proto = []
        same_proto = []
        for url in urls:
            proto = "hls" if self.tiktok.is_hls_url(url) else "flv"
            if proto != failed_protocol:
                other_proto.append(url)
            else:
                same_proto.append(url)
        ordered = []
        max_len = max(len(other_proto), len(same_proto))
        for idx in range(max_len):
            if idx < len(other_proto):
                ordered.append(other_proto[idx])
            if idx < len(same_proto):
                ordered.append(same_proto[idx])
        return ordered

    def _refresh_room_and_candidates(
        self,
        user: str,
        room_id: str,
        failed_protocol: str | None = None,
    ) -> tuple[str, list[str]]:
        """Re-resolve room_id and fresh stream URL candidates (including user-room fallback)."""
        try:
            fresh_room = self.tiktok.get_room_id_from_user(user)
            if fresh_room and str(fresh_room) != "0" and str(room_id) and str(fresh_room) != str(room_id):
                logger.info(f"@{user}: room_id changed during reconnect; treating prior LIVE as ended.")
                return "ended", []
            active_room = str(fresh_room) if fresh_room and str(fresh_room) != "0" else str(room_id)
        except UserLiveError as error:
            if str(TikTokError.USER_NOT_CURRENTLY_LIVE) in str(error):
                return "ended", []
            logger.warning(f"@{user}: room lookup during reconnect raised UserLiveError.")
            return "waf", []
        except Exception as error:
            http_status = extract_http_status(error)
            logger.warning(
                f"@{user}: room lookup failed during reconnect: "
                f"{type(error).__name__} (http={http_status if http_status is not None else 'n/a'})"
            )
            active_room = str(room_id)

        try:
            try:
                urls = self.tiktok.get_live_url_candidates(
                    active_room,
                    user=user,
                    include_user_room_fallback=True,
                )
            except TypeError:
                urls = self.tiktok.get_live_url_candidates(active_room, user=user)
        except UserLiveError as error:
            if str(TikTokError.USER_NOT_CURRENTLY_LIVE) in str(error):
                return "ended", []
            logger.warning(f"@{user}: stream candidate lookup blocked during reconnect.")
            return "waf", []
        except Exception as error:
            http_status = extract_http_status(error)
            logger.warning(
                f"@{user}: stream candidate refresh failed: "
                f"{type(error).__name__} (http={http_status if http_status is not None else 'n/a'})"
            )
            if http_status in (401, 403):
                return "waf", []
            return "empty", []

        ordered = self._order_candidates_for_reconnect(urls or [], failed_protocol=failed_protocol)
        return ("ok" if ordered else "empty"), ordered

    def _record_part(
        self,
        user: str,
        room_id: str,
        live_urls: list[str],
        part_index: int = 1,
        max_open_attempts: int = 3,
    ) -> dict:
        """Record a single part into its own file; never append a new stream onto a prior file."""
        min_stream_bytes = 4096
        recording_timestamp = time.strftime("%Y.%m.%d_%H-%M-%S", time.localtime())
        self._part_index = part_index
        telegram_start_notified = (part_index > 1)
        http_statuses = []
        waf_or_auth = False
        all_404 = True
        last_protocol = "flv"
        last_error = ""

        for index, live_url in enumerate(live_urls, start=1):
            if self.stopping():
                break
            protocol = "hls" if self.tiktok.is_hls_url(live_url) else "flv"
            last_protocol = protocol
            # Reset per-candidate retry counter so a failed candidate does not starve later ones.
            self._stream_retry_failures = 0
            output = self._build_output_path(
                user,
                protocol=protocol,
                timestamp=recording_timestamp,
            )
            Path(output).unlink(missing_ok=True)

            part_label = f"part {part_index}, " if part_index > 1 else ""
            if self.duration:
                logger.info(
                    f"Started recording for {self.duration} seconds "
                    f"({part_label}stream {index}/{len(live_urls)}, {protocol.upper()})"
                )
            else:
                logger.info(
                    f"Started recording ({part_label}stream {index}/{len(live_urls)}, "
                    f"{protocol.upper()})..."
                )

            buffer_size = 512 * 1024  # 512 KB buffer
            buffer = bytearray()
            bytes_written = 0
            part_start_time = time.time()
            stop_reason = "eof"
            part_http_status = None
            part_error = ""
            hit_duration_limit = False

            with open(output, "wb") as out_file:
                while not self.stopping():
                    try:
                        if bytes_written == 0 and not self.tiktok.is_room_alive(room_id):
                            logger.info("User is no longer live. Stopping recording.")
                            stop_reason = "not_live"
                            all_404 = False
                            break

                        start_time = time.time()
                        stream = self._download_stream(live_url, protocol)
                        try:
                            for chunk in stream:
                                if self.stopping():
                                    stop_reason = "stopping"
                                    break
                                buffer.extend(chunk)
                                bytes_written += len(chunk)
                                self._recording_bytes = bytes_written
                                self._stream_retry_failures = 0
                                if bytes_written >= min_stream_bytes:
                                    self._recording_phase = 'recording'
                                if (self.use_telegram and not telegram_start_notified and bytes_written > 0):
                                    Telegram().send_message(
                                        "🔴 <b>TikTok LIVE detected</b>\n\n"
                                        + f"👤 @{user}\n"
                                        + "🎬 Recording started"
                                    )
                                    telegram_start_notified = True
                                if len(buffer) >= buffer_size:
                                    out_file.write(buffer)
                                    buffer.clear()

                                elapsed_time = time.time() - start_time
                                if self.duration and elapsed_time >= self.duration:
                                    hit_duration_limit = True
                                    stop_reason = "duration_limit"
                                    break
                            else:
                                stop_reason = "eof"
                        finally:
                            close_stream = getattr(stream, "close", None)
                            if close_stream:
                                close_stream()

                        # Any clean EOF or stop after writing viable bytes closes this part cleanly.
                        break

                    except StreamError as ex:
                        self._stream_retry_failures += 1
                        part_http_status = ex.http_status
                        part_error = sanitize_log_text(ex)
                        if part_http_status is not None:
                            http_statuses.append(part_http_status)
                        if part_http_status in (401, 403):
                            waf_or_auth = True
                        if part_http_status != 404:
                            all_404 = False
                        attempt_limit = min(max_open_attempts, 2) if (bytes_written == 0 and part_http_status == 404) else max_open_attempts
                        logger.warning(
                            f"Stream {ex.protocol.upper()} error "
                            f"({self._stream_retry_failures}/{attempt_limit}, "
                            f"protocol={ex.protocol}, "
                            f"http={part_http_status if part_http_status is not None else 'n/a'}, "
                            f"rc={ex.return_code if ex.return_code is not None else 'n/a'}): "
                            f"{part_error}"
                        )
                        stop_reason = f"{ex.protocol}_error"
                        if bytes_written >= min_stream_bytes or self._stream_retry_failures >= attempt_limit or waf_or_auth:
                            break
                        self._wait(2)

                    except ConnectionError as ex:
                        self._stream_retry_failures += 1
                        all_404 = False
                        part_error = type(ex).__name__
                        logger.warning(
                            f"Stream connection error ({self._stream_retry_failures}/{max_open_attempts}, "
                            f"protocol={protocol}): {type(ex).__name__}"
                        )
                        stop_reason = "connection_error"
                        if bytes_written >= min_stream_bytes or self._stream_retry_failures >= max_open_attempts:
                            break
                        self._wait(5 if bytes_written == 0 else 2)

                    except (RequestException, HTTPException) as ex:
                        self._stream_retry_failures += 1
                        part_http_status = extract_http_status(ex)
                        part_error = f"{type(ex).__name__}" + (f" (http={part_http_status})" if part_http_status is not None else "")
                        if part_http_status is not None:
                            http_statuses.append(part_http_status)
                        if part_http_status in (401, 403):
                            waf_or_auth = True
                        if part_http_status != 404:
                            all_404 = False
                        attempt_limit = min(max_open_attempts, 2) if (bytes_written == 0 and part_http_status == 404) else max_open_attempts
                        logger.warning(
                            f"Stream HTTP error ({self._stream_retry_failures}/{attempt_limit}, "
                            f"protocol={protocol}, "
                            f"http={part_http_status if part_http_status is not None else 'n/a'}): "
                            f"{type(ex).__name__}"
                        )
                        stop_reason = "http_error"
                        if bytes_written >= min_stream_bytes or self._stream_retry_failures >= attempt_limit or waf_or_auth:
                            break
                        self._wait(2)

                    except KeyboardInterrupt:
                        logger.info("Recording stopped by user.")
                        stop_reason = "stopping"
                        break

                    except OSError as ex:
                        if ex.errno in {
                            errno.ENOSPC,
                            errno.EDQUOT,
                            errno.EACCES,
                            errno.EPERM,
                            errno.EROFS,
                            errno.EIO,
                        }:
                            logger.error(
                                f"Storage OSError during recording (errno={ex.errno}, protocol={protocol})"
                            )
                            raise
                        self._stream_retry_failures += 1
                        all_404 = False
                        part_error = type(ex).__name__
                        logger.warning(
                            f"Stream OS error ({self._stream_retry_failures}/{max_open_attempts}, "
                            f"protocol={protocol}): {type(ex).__name__}"
                        )
                        stop_reason = "connection_error"
                        if bytes_written >= min_stream_bytes or self._stream_retry_failures >= max_open_attempts:
                            break
                        self._wait(5 if bytes_written == 0 else 2)

                    except Exception as ex:
                        all_404 = False
                        part_error = f"{type(ex).__name__}: {sanitize_log_text(ex)}"
                        logger.error(
                            f"Unexpected error during recording (protocol={protocol}): {part_error}",
                            exc_info=True,
                        )
                        stop_reason = "unexpected"
                        break

                    finally:
                        if buffer:
                            out_file.write(buffer)
                            buffer.clear()
                        out_file.flush()

            if bytes_written >= min_stream_bytes:
                return {
                    'ok': True,
                    'output': output,
                    'bytes_written': bytes_written,
                    'protocol': protocol,
                    'duration': max(1, int(time.time() - part_start_time)),
                    'stop_reason': stop_reason,
                    'http_status': part_http_status,
                    'error': part_error,
                    'waf_or_auth': waf_or_auth,
                    'stopping': self.stopping(),
                    'duration_limit': hit_duration_limit,
                }

            last_error = part_error or stop_reason
            logger.warning(
                f"Stream {index}/{len(live_urls)} ({protocol.upper()}) returned only "
                f"{bytes_written} bytes. Trying another CDN/quality..."
            )
            Path(output).unlink(missing_ok=True)
            if stop_reason == "not_live":
                break

        return {
            'ok': False,
            'bytes_written': 0,
            'all_404': bool(http_statuses) and all_404,
            'http_statuses': http_statuses,
            'waf_or_auth': waf_or_auth,
            'last_protocol': last_protocol,
            'error': last_error,
        }

    def start_recording(self, user, room_id):
        """
        Start recording live, with room-state-aware reconnect, part rotation,
        and graded interruption notifications.
        """
        try:
            live_urls = self.tiktok.get_live_url_candidates(room_id, user=user)
        except UserLiveError:
            raise
        if not live_urls:
            try:
                live_urls = self.tiktok.get_live_url_candidates(
                    room_id,
                    user=user,
                    include_user_room_fallback=True,
                )
            except TypeError:
                live_urls = []
        if not live_urls:
            state_info = self._check_live_room_state(user, room_id)
            if state_info['state'] in ('ended', 'paused') and not state_info.get('waf_or_auth'):
                raise UserLiveError(TikTokError.USER_NOT_CURRENTLY_LIVE)
            raise LiveNotFound(TikTokError.RETRIEVE_LIVE_URL)

        part_index = 1
        part = self._record_part(user, room_id, live_urls, part_index=part_index)
        if not part['ok']:
            if self.stopping():
                return
            state_info = self._check_live_room_state(user, room_id)
            if not part['waf_or_auth'] and not state_info.get('waf_or_auth') and state_info['state'] in ('ended', 'paused'):
                logger.info(
                    f"@{user}: initial stream returned 0 bytes while LIVE state={state_info['state']} "
                    f"(native status={state_info['status'] or 'none'}); treating as not currently streaming."
                )
                raise UserLiveError(TikTokError.USER_NOT_CURRENTLY_LIVE)
            if part['waf_or_auth'] or state_info.get('waf_or_auth'):
                raise TikTokRecorderError(
                    f"TIKTOK_STREAM_AUTH_OR_WAF_BLOCKED (http={part.get('http_statuses')})"
                )
            raise LiveNotFound(TikTokError.RETRIEVE_LIVE_URL)

        total_duration_seconds = 0
        while True:
            total_duration_seconds += part['duration']

            # Immediate finalize on clean shutdown or configured duration limit.
            if part['stopping'] or part['duration_limit'] or self.stopping():
                self._recording_phase = 'postprocessing'
                logger.info(f"Recording finished: {Path(part['output']).resolve()}\n")
                self._call_finalize(part['output'], continuing=False)
                return

            # Immediate room state check: normal LIVE end finalizes with ZERO delay.
            check = self._check_live_room_state(user, room_id)
            if check['state'] == 'ended':
                logger.info(
                    f"@{user}: LIVE confirmed ended "
                    f"(native status={check['status'] or '4'}, http={check['http_status']}); "
                    "finalize recording immediately."
                )
                self._recording_phase = 'postprocessing'
                logger.info(f"Recording finished: {Path(part['output']).resolve()}\n")
                self._call_finalize(part['output'], continuing=False)
                return

            # Preserve the completed part immediately so part 2+ never collides or overwrites.
            self._recording_phase = 'postprocessing'
            logger.info(
                f"Preserving part {part_index} before reconnect observation: "
                f"{Path(part['output']).resolve()}"
            )
            self._call_finalize(part['output'], continuing=True)

            last_protocol = part['protocol']
            last_http_status = part['http_status']
            saw_paused = (check['state'] == 'paused')
            saw_waf_or_auth = bool(part['waf_or_auth'] or check.get('waf_or_auth'))

            if saw_waf_or_auth:
                self._tiktok_alert(
                    'interrupted',
                    f"Stream/API blocked (protocol={last_protocol}, http={last_http_status or check.get('http_status') or 'n/a'})",
                    stage=f'downloading_{last_protocol}',
                )
                self._finish_session()
                return

            if part_index >= self.MAX_PARTS_PER_SESSION:
                self._tiktok_alert(
                    'interrupted',
                    f"Exceeded max parts ({self.MAX_PARTS_PER_SESSION}) after stream drops",
                    stage=f'downloading_{last_protocol}',
                )
                self._finish_session()
                return

            # Reconnect & observation window: 2s -> 5s -> 10s -> 15s (up to ~75s total).
            deadline = time.monotonic() + self.OBSERVATION_WINDOW_SECONDS
            attempt = 0
            last_state = check
            recovered_part = None

            while not self.stopping():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if last_state['state'] == 'paused':
                    delay = self.PAUSE_POLL_INTERVAL_SECONDS
                else:
                    delay = self.RECONNECT_BACKOFFS[min(attempt, len(self.RECONNECT_BACKOFFS) - 1)]
                self._wait(min(delay, remaining))
                if self.stopping():
                    break

                attempt += 1
                last_state = self._check_live_room_state(user, room_id)
                if last_state['state'] == 'paused':
                    saw_paused = True
                if last_state.get('waf_or_auth'):
                    saw_waf_or_auth = True
                    break

                if last_state['state'] == 'ended':
                    end_jst = datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%Y-%m-%d %H:%M:%S JST')
                    self._tiktok_info_notice(
                        f"ℹ️ TikTok @{user} 直播串流中斷後房間已結束（已保留約 {total_duration_seconds} 秒，結束時間 {end_jst}）；非本機故障，錄影檔已交付。",
                        identity_suffix='ended-after-drop',
                    )
                    self._finish_session()
                    return

                if last_state['state'] == 'paused':
                    logger.info(
                        f"@{user}: LIVE paused (native status=3); continuing observation."
                    )
                    continue

                refresh_status, fresh_urls = self._refresh_room_and_candidates(
                    user,
                    room_id,
                    failed_protocol=last_protocol,
                )
                if refresh_status == 'ended':
                    end_jst = datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%Y-%m-%d %H:%M:%S JST')
                    self._tiktok_info_notice(
                        f"ℹ️ TikTok @{user} 直播串流中斷後房間已結束（已保留約 {total_duration_seconds} 秒，結束時間 {end_jst}）；非本機故障，錄影檔已交付。",
                        identity_suffix='ended-after-drop',
                    )
                    self._finish_session()
                    return
                if refresh_status == 'waf':
                    saw_waf_or_auth = True
                    break
                if not fresh_urls:
                    continue

                candidate_part = self._record_part(
                    user,
                    room_id,
                    fresh_urls,
                    part_index=part_index + 1,
                    max_open_attempts=1,
                )
                if candidate_part['ok']:
                    part_index += 1
                    recovered_part = candidate_part
                    break

                if candidate_part['http_statuses']:
                    last_http_status = candidate_part['http_statuses'][-1]
                last_protocol = candidate_part['last_protocol']
                if candidate_part['waf_or_auth']:
                    saw_waf_or_auth = True
                    break

            if recovered_part is not None:
                part = recovered_part
                continue

            if self.stopping():
                self._finish_session()
                return

            final_state = last_state if saw_waf_or_auth else self._check_live_room_state(user, room_id)
            if not saw_waf_or_auth and final_state['state'] == 'ended':
                end_jst = datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%Y-%m-%d %H:%M:%S JST')
                self._tiktok_info_notice(
                    f"ℹ️ TikTok @{user} 直播串流中斷後房間已結束（已保留約 {total_duration_seconds} 秒，結束時間 {end_jst}）；非本機故障，錄影檔已交付。",
                    identity_suffix='ended-after-drop',
                )
            elif not saw_waf_or_auth and (final_state['state'] == 'paused' or saw_paused and final_state['state'] != 'active'):
                check_jst = datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%Y-%m-%d %H:%M:%S JST')
                self._tiktok_info_notice(
                    f"ℹ️ TikTok @{user} 直播處於暫停狀態（native status=3，已保留約 {total_duration_seconds} 秒，確認時間 {check_jst}），稍後將自動監控續錄。",
                    identity_suffix='paused-timeout',
                )
            else:
                reason = (
                    f"LIVE still active (status={final_state['status'] or 'unknown'}) "
                    f"but reconnect failed after {self.OBSERVATION_WINDOW_SECONDS}s "
                    f"(protocol={last_protocol}, http={last_http_status if last_http_status is not None else 'n/a'})"
                )
                if saw_waf_or_auth or final_state.get('waf_or_auth'):
                    reason = f"WAF/auth blocked during reconnect ({reason})"
                self._tiktok_alert(
                    'interrupted',
                    reason,
                    stage=f'downloading_{last_protocol}',
                )
            self._finish_session()
            return

    def check_country_blacklisted(self):
        is_blacklisted = self.tiktok.is_country_blacklisted()
        if not is_blacklisted:
            return False

        if self.room_id is None:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED)

        if self.mode == Mode.AUTOMATIC:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED_AUTO_MODE)

        elif self.mode == Mode.FOLLOWERS:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED_FOLLOWERS_MODE)

        return is_blacklisted
