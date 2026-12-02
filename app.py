#!/usr/bin/env python3
"""TTS服务 - 支持 Edge、火山引擎、腾讯云、小米MiMo

为开源阅读 (Legado) 量身打造的聚合语音合成服务。
单一接口，后端根据音色参数自动分发请求。
"""

import os
import errno
import json
import copy
import base64
import uuid
import hmac
import hashlib
import time
import asyncio
import io
import logging
import math
import atexit
import signal
import re
import threading
import subprocess
import queue
import platform
import ipaddress
import shutil
import contextlib
from collections import OrderedDict, deque
try:
    import fcntl
except ImportError:
    fcntl = None
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from itertools import chain
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlencode, urlsplit

from flask import (
    Flask, request, Response, render_template, jsonify, after_this_request,
    has_request_context,
)
from flask_cors import CORS
import requests
import edge_tts
try:
    import aiohttp
except ImportError:  # pragma: no cover - edge-tts installs aiohttp
    aiohttp = None
import gzip
import functools

__version__ = '1.9.1'

def gzipped(f):
    """Decorator to gzip responses for clients that support it."""
    @functools.wraps(f)
    def view_func(*args, **kwargs):
        @after_this_request
        def zipper(response):
            accept_encoding = request.headers.get('Accept-Encoding', '')
            if 'gzip' not in accept_encoding.lower():
                return response
            if (response.status_code < 200 or response.status_code >= 300 or
                'Content-Encoding' in response.headers):
                return response
            # Never buffer a streamed/passthrough response just to compress it
            if response.direct_passthrough or response.is_streamed:
                return response
            # Don't compress small responses or audio
            if response.content_length is not None and response.content_length < 1000:
                return response
            if response.content_type and response.content_type.startswith('audio/'):
                return response
            # Compress response
            gzip_buffer = io.BytesIO()
            gzip_file = gzip.GzipFile(mode='wb', compresslevel=6, fileobj=gzip_buffer)
            gzip_file.write(response.data)
            gzip_file.close()
            response.data = gzip_buffer.getvalue()
            response.headers['Content-Encoding'] = 'gzip'
            response.headers['Content-Length'] = str(len(response.data))
            return response
        return f(*args, **kwargs)
    return view_func


# Metrics
_metrics = {
    'requests_total': 0,
    'requests_success': 0,
    'requests_failed': 0,
    'chars_total': 0,
    'cache_hits_total': 0,
    'cache_lookups_total': 0,  # denominator for the hit ratio (same granularity as hits)
    'provider_retries_total': 0,
    'fallback_attempts_total': 0,
    'fallback_success_total': 0,
    'response_time_ms': deque(maxlen=1000),
    '_start_time': time.time(),
}
_metrics_lock = threading.Lock()

# ──────────────────────────────────────────────
# Request audit log (ring buffer of recent requests)
AUDIT_LOG_SIZE = int(os.environ.get('AUDIT_LOG_SIZE', '200'))
# An actual ring buffer: deque(maxlen=N) drops the oldest entry in O(1) on
# append, where the previous list + `del log[:len(log)-N]` was O(n) per request.
_audit_log = deque(maxlen=AUDIT_LOG_SIZE)
_audit_lock = threading.Lock()

def _audit_record(method, path, status, provider=None, voice=None, chars=0,
                  ms=0, ip='', request_id='', retries=0, fallback=False):
    """Append a request record to the audit ring buffer."""
    rec = {
        'ts': datetime.now().isoformat(),
        'method': method,
        'path': path,
        'status': status,
        'provider': provider,
        'voice': voice,
        'chars': chars,
        'ms': round(ms, 1),
        'ip': ip,
        'request_id': request_id,
        'retries': retries,
        'fallback': fallback,
        'outcome': 'success' if 200 <= status < 300 else 'failed',
    }
    with _audit_lock:
        _audit_log.append(rec)  # deque(maxlen=AUDIT_LOG_SIZE) self-trims
    # Publish to SSE subscribers
    try:
        _sse_publish('tts_request', rec)
    except Exception:
        pass
    return rec


def _mark_stream_failure(stream_state, error):
    """Reclassify a response whose streamed body failed after HTTP headers."""
    if not stream_state or stream_state.get('failed'):
        return
    stream_state['failed'] = True
    if not stream_state.get('counted_success'):
        return
    with _metrics_lock:
        if _metrics['requests_success'] > 0:
            _metrics['requests_success'] -= 1
        _metrics['requests_failed'] += 1
    updated_record = None
    with _audit_lock:
        record = stream_state.get('audit_record')
        if record is not None:
            record['outcome'] = 'stream_failed'
            record['stream_error'] = str(error)[:500]
            updated_record = dict(record)
    if updated_record is not None:
        try:
            _sse_publish('tts_request_update', updated_record)
        except Exception:
            pass

# ──────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────
LOG_JSON = os.environ.get('LOG_JSON', '0') == '1'

if LOG_JSON:
    class _JsonFormatter(logging.Formatter):
        def format(self, record):
            return json.dumps({
                'ts': self.formatTime(record),
                'level': record.levelname,
                'msg': record.getMessage(),
                'module': record.module,
            }, ensure_ascii=False)
    _handler = logging.StreamHandler()
    _handler.setFormatter(_JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[_handler])
else:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
log = logging.getLogger('tts-server')

# ──────────────────────────────────────────────
# Flask App
# ──────────────────────────────────────────────
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = int(os.environ.get('MAX_CONTENT_LENGTH', str(10 * 1024 * 1024)))  # 10MB default
CORS(app, resources={
    r"/api/*": {"origins": "*"},
    r"/speech/*": {"origins": "*"},
    r"/v1/*": {"origins": "*"},
    r"/health": {"origins": "*"},
    r"/metrics": {"origins": "*"},
})


@app.errorhandler(404)
def handle_404(e):
    return _error_response('Not found', 404, 'not_found')

@app.errorhandler(405)
def handle_405(e):
    return _error_response('Method not allowed', 405, 'method_not_allowed')

@app.errorhandler(500)
def handle_500(e):
    log.error('Internal server error: %s', e)
    return _error_response('Internal server error', 500, 'server_error')


@app.before_request
def _before_request():
    # Only trust forwarding headers from explicitly configured proxy networks.
    request._proxy_trusted = False
    request._peer_is_local = False
    peer = request.environ.get('REMOTE_ADDR', '')
    try:
        peer_ip = ipaddress.ip_address(peer)
        request._peer_is_local = bool(peer_ip.is_loopback or peer_ip.is_private)
        if any(peer_ip in network for network in TRUSTED_PROXIES):
            request._proxy_trusted = True
            forwarded = request.headers.get('X-Forwarded-For', '')
            if forwarded:
                chain = [ipaddress.ip_address(part.strip())
                         for part in forwarded.split(',')]
                chain.append(peer_ip)
                while len(chain) > 1 and any(
                        chain[-1] in network for network in TRUSTED_PROXIES):
                    chain.pop()
                request.remote_addr = str(chain[-1])
                request.environ['REMOTE_ADDR'] = request.remote_addr
    except ValueError:
        # A malformed chain must not grant control over the client address.
        pass
    request._start_time = time.time()
    request._request_id = request.headers.get('X-Request-ID', uuid.uuid4().hex[:12])
    request._rate_limit_info = {'limit': RATE_LIMIT_RPM, 'remaining': -1, 'reset': -1}
    request._tts_retry_count = 0
    request._tts_stream_state = {}


@app.after_request
def _after_request(response):
    # _start_time is missing when the request is rejected before before_request runs
    # (e.g. 413 from MAX_CONTENT_LENGTH), so fall back rather than raising in the hook.
    rt_ms = (time.time() - getattr(request, '_start_time', time.time())) * 1000
    if ('/speech/stream' in request.path
            or '/v1/audio/speech' in request.path
            or '/api/speech/batch' in request.path
            or '/api/tts/preview' in request.path):
        with _metrics_lock:
            _metrics['requests_total'] += 1
            if 200 <= response.status_code < 300:
                _metrics['requests_success'] += 1
            else:
                _metrics['requests_failed'] += 1
            _metrics['response_time_ms'].append(int(rt_ms))  # deque(maxlen=1000) self-trims
        # Audit log for TTS requests
        try:
            retry_count = int(response.headers.get(
                'X-TTS-Retry-Count', getattr(request, '_tts_retry_count', 0)))
        except (TypeError, ValueError):
            retry_count = getattr(request, '_tts_retry_count', 0)
        audit_record = _audit_record(
            method=request.method,
            path=request.path,
            status=response.status_code,
            provider=(response.headers.get('X-TTS-Provider')
                      or getattr(request, '_tts_provider', None)),
            voice=(response.headers.get('X-TTS-Voice')
                   or getattr(request, '_tts_voice', None)),
            chars=getattr(request, '_tts_chars', 0),
            ms=rt_ms,
            ip=request.remote_addr or '',
            request_id=getattr(request, '_request_id', ''),
            retries=retry_count,
            fallback=response.headers.get('X-TTS-Fallback') == 'true',
        )
        stream_state = getattr(request, '_tts_stream_state', None)
        if stream_state is not None:
            stream_state['audit_record'] = audit_record
            stream_state['counted_success'] = 200 <= response.status_code < 300
    response.headers['X-Response-Time'] = str(int(rt_ms)) + 'ms'
    response.headers['X-Request-ID'] = getattr(request, '_request_id', '')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    # Rate limit headers
    rl_info = getattr(request, '_rate_limit_info', None)
    if rl_info:
        response.headers['X-RateLimit-Limit'] = str(rl_info.get('limit', ''))
        response.headers['X-RateLimit-Remaining'] = str(rl_info.get('remaining', ''))
        response.headers['X-RateLimit-Reset'] = str(rl_info.get('reset', ''))
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Server'] = f'Legado-TTS/{__version__}'
    return response

# ──────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────
CONFIG_FILE = os.environ.get('CONFIG_FILE', '/opt/doubao-tts/config.json')
STATS_FILE = os.environ.get('STATS_FILE', '/opt/doubao-tts/stats.json')
MAX_TEXT_LENGTH = int(os.environ.get('MAX_TEXT_LENGTH', '5000'))
BATCH_MAX_TEXTS = int(os.environ.get('BATCH_MAX_TEXTS', '20'))  # max texts per batch request
LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO')
TEXT_NORMALIZE = os.environ.get('TEXT_NORMALIZE', '1') == '1'  # enable text normalization
AUDIO_CACHE_SIZE = int(os.environ.get('AUDIO_CACHE_SIZE', '100'))  # max cached items
AUDIO_CACHE_MAX_MB = int(os.environ.get('AUDIO_CACHE_MAX_MB', '200'))  # max cache memory MB
CHUNK_SIZE = int(os.environ.get('CHUNK_SIZE', '500'))  # chars per chunk for long text
RATE_LIMIT_RPM = int(os.environ.get('RATE_LIMIT_RPM', '120'))  # requests per minute, 0=unlimited
RATE_LIMIT_WHITELIST = set(filter(None, (ip.strip() for ip in os.environ.get('RATE_LIMIT_WHITELIST', '').split(','))))
TRUSTED_PROXIES = tuple(ipaddress.ip_network(value.strip(), strict=False)
                        for value in os.environ.get('TRUSTED_PROXIES', '').split(',')
                        if value.strip())
DAILY_CHAR_QUOTA = int(os.environ.get('DAILY_CHAR_QUOTA', '0'))  # daily char limit per IP, 0=unlimited
ADMIN_TOKEN = os.environ.get('ADMIN_TOKEN', '')  # protect config/stats/cache endpoints
API_KEYS = set(filter(None, os.environ.get('API_KEYS', '').split(',')))  # optional: restrict TTS access
API_KEYS_REQUIRED = os.environ.get('API_KEYS_REQUIRED', '0') == '1'  # require API key for TTS
ALLOW_SSML = os.environ.get('ALLOW_SSML', '1') == '1'  # allow SSML input
FALLBACK_TO_EDGE = os.environ.get('FALLBACK_TO_EDGE', '1') == '1'  # auto-fallback to Edge on failure
FALLBACK_VOICE = os.environ.get('FALLBACK_VOICE', 'zh-CN-XiaoxiaoNeural')  # voice to use when fallback to Edge
# Keep the imported defaults so tests/embedding applications that deliberately
# patch the legacy globals remain compatible; persisted UI values take priority
# during normal operation.
_FALLBACK_ENV_ENABLED = FALLBACK_TO_EDGE
_FALLBACK_ENV_VOICE = FALLBACK_VOICE
try:
    FALLBACK_RETRY_COUNT = max(0, min(3, int(os.environ.get('FALLBACK_RETRY_COUNT', '1'))))
except (TypeError, ValueError):
    FALLBACK_RETRY_COUNT = 1
try:
    FALLBACK_RETRY_DELAY_MS = max(0, min(5000, int(os.environ.get('FALLBACK_RETRY_DELAY_MS', '500'))))
except (TypeError, ValueError):
    FALLBACK_RETRY_DELAY_MS = 500
WEBHOOK_URL = os.environ.get('WEBHOOK_URL', '')  # optional webhook for error notifications
WEBHOOK_EVENTS = os.environ.get('WEBHOOK_EVENTS', 'error')  # comma-separated: error,synthesis,startup
REQUEST_TIMEOUT = int(os.environ.get('REQUEST_TIMEOUT', '30'))  # seconds per provider request
FFMPEG_TIMEOUT = int(os.environ.get('FFMPEG_TIMEOUT', '30'))  # seconds per ffmpeg invocation

if LOG_LEVEL != 'INFO':
    log.setLevel(getattr(logging, LOG_LEVEL.upper(), logging.INFO))

# Shared HTTP session with connection pooling. Retries are exclusively handled
# by the application policy so request counts, delays, headers, and metrics agree.
_http_session = requests.Session()
_http_session.headers.update({'User-Agent': f'LegadoTTS/{__version__}'})
_adapter_kwargs = dict(pool_connections=10, pool_maxsize=20, max_retries=0, pool_block=False)
_http_session.mount('https://', requests.adapters.HTTPAdapter(**_adapter_kwargs))
_http_session.mount('http://', requests.adapters.HTTPAdapter(**_adapter_kwargs))

# Thread pool for async edge-tts execution
_edge_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='edge-tts')

# LRU audio cache: key=(text,voice,rate_pct) -> bytes
_audio_cache: OrderedDict = OrderedDict()
_audio_cache_lock = threading.Lock()
_audio_cache_bytes = 0  # total bytes in cache

# Rate limiter: sliding window per IP
_rate_limits: dict = {}  # ip -> list of timestamps
_rate_lock = threading.Lock()
_rate_limits_cleanup = 0  # counter to periodically clean up stale IPs
_daily_char_usage = {}  # {ip: {date: chars}}
_daily_char_lock = threading.Lock()
_daily_cleanup_counter = 0


def _provider_config_fingerprint(provider, voice, config=None):
    """Hash provider settings that can change the rendered audio.

    Keeping the raw credentials out of the cache key avoids retaining secrets
    in diagnostics while still isolating cache entries across key/reference
    changes and across workers that reload the same config file.
    """
    fields = {
        'doubao': ('doubao_api_key',),
        'tencent': ('tencent_secret_id', 'tencent_secret_key', 'tencent_region'),
        'xiaomi': ('xiaomi_api_key',),
        'fishaudio': ('fishaudio_api_key', 'fishaudio_reference_id'),
    }.get(provider)
    if not fields:
        return ''
    config = load_config() if config is None else config
    values = [str(config.get(field, '')) for field in fields]
    if provider == 'doubao':
        # A custom voice can use either protocol. Never reuse audio rendered
        # with a different model, including a per-request OpenAI selection.
        values.append(_doubao_model_for_voice(voice, config))
    if provider == 'fishaudio' and voice != 'custom':
        # Presets never use the saved custom reference.
        values[-1] = ''
    payload = json.dumps(values, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:20]


def _cache_key(provider, text, voice, pct, style=None, volume='+0%', pitch='+0Hz', config=None):
    """Cache key covering every parameter that changes the rendered audio.

    style/volume/pitch must be part of the key: otherwise two requests for the
    same text and voice with different prosody return each other's audio.
    """
    fingerprint = _provider_config_fingerprint(provider, voice, config)
    rate = (pct if provider == 'doubao'
            and _doubao_model_for_voice(voice, config) == DOUBAO_V3_MODEL
            else int(round(pct)))
    return (provider, fingerprint, voice, rate, style or '',
            volume or '', pitch or '', text)


def _cache_get(key):
    with _audio_cache_lock:
        if key in _audio_cache:
            _audio_cache.move_to_end(key)
            return _audio_cache[key]
    return None


def _cache_put(key, data):
    global _audio_cache_bytes
    if not data:
        return
    max_bytes = AUDIO_CACHE_MAX_MB * 1024 * 1024
    data_size = len(data)
    with _audio_cache_lock:
        # Drop any existing entry first so its bytes are accounted for exactly once
        old = _audio_cache.pop(key, None)
        if old is not None:
            _audio_cache_bytes -= len(old)
        # A single item larger than the whole budget is never cached: storing it
        # would evict the entire cache and still leave us over the limit.
        if data_size > max_bytes:
            return
        while _audio_cache and (_audio_cache_bytes + data_size > max_bytes
                                or len(_audio_cache) >= AUDIO_CACHE_SIZE):
            _, evicted = _audio_cache.popitem(last=False)
            _audio_cache_bytes -= len(evicted)
        _audio_cache[key] = data
        _audio_cache_bytes += data_size


def _cache_clear():
    global _audio_cache_bytes
    with _audio_cache_lock:
        _audio_cache.clear()
        _audio_cache_bytes = 0


def _cache_info():
    with _audio_cache_lock:
        count, nbytes = len(_audio_cache), _audio_cache_bytes
    return {
        'count': count,
        'bytes': nbytes,
        'max_items': AUDIO_CACHE_SIZE,
        'max_mb': AUDIO_CACHE_MAX_MB,
        # Back-compat aliases
        'size': count,
        'max_size': AUDIO_CACHE_SIZE,
    }


def _check_rate_limit(ip):
    """Return True if rate limit exceeded, False otherwise.
    Sets request._rate_limit_info for response headers."""
    global _rate_limits, _rate_limits_cleanup
    if RATE_LIMIT_RPM <= 0:
        request._rate_limit_info = {'limit': 0, 'remaining': -1, 'reset': -1}
        return False
    # Whitelist IPs bypass rate limiting
    if ip in RATE_LIMIT_WHITELIST:
        request._rate_limit_info = {'limit': 0, 'remaining': -1, 'reset': -1}
        return False
    # Authenticated requests (valid ADMIN_TOKEN) bypass rate limiting
    if ADMIN_TOKEN and _is_admin():
        request._rate_limit_info = {'limit': 0, 'remaining': -1, 'reset': -1}
        return False
    now = time.time()
    cutoff = now - 60
    with _rate_lock:
        times = _rate_limits.get(ip, [])
        times = [t for t in times if t > cutoff]
        remaining = max(0, RATE_LIMIT_RPM - len(times) - 1)
        reset_at = int(times[0] + 60) if times else int(now + 60)
        if len(times) >= RATE_LIMIT_RPM:
            _rate_limits[ip] = times
            request._rate_limit_info = {'limit': RATE_LIMIT_RPM, 'remaining': 0, 'reset': reset_at}
            return True
        times.append(now)
        _rate_limits[ip] = times
        request._rate_limit_info = {'limit': RATE_LIMIT_RPM, 'remaining': remaining, 'reset': reset_at}
        # Evict stale IPs periodically (every 100 checks) to prevent memory leak
        _rate_limits_cleanup += 1
        if _rate_limits_cleanup >= 100:
            _rate_limits_cleanup = 0
            stale_cutoff = now - 300
            stale = [k for k, v in _rate_limits.items() if v[-1] <= stale_cutoff]
            for k in stale:
                del _rate_limits[k]
    return False


# ──────────────────────────────────────────────
# Text chunking for long text synthesis
# ──────────────────────────────────────────────

# Zero-width split after sentence-final punctuation. It must NOT consume anything
# (an earlier `\s*` suffix silently swallowed whitespace, so ''.join(chunks) != text).
_SPLIT_RE = re.compile(r'(?<=[。！？.!?\n])(?=.)', re.DOTALL)

# Secondary break points, highest priority first, used when a sentence-level chunk
# is still longer than max_chunk. Falls back to a hard cut if none is found.
_SUB_SEPARATORS = ('\n', '；', ';', '，', ',', '、', '：', ':', ' ')


def _split_text_chunks(text, max_chunk=None):
    """Split text into chunks at natural break points, each at most max_chunk chars.

    ``''.join(_split_text_chunks(t)) == t`` always holds: nothing is stripped or
    dropped, so joining the synthesized audio reproduces the original text.
    """
    if max_chunk is None:
        max_chunk = CHUNK_SIZE
    max_chunk = max(1, int(max_chunk))
    if len(text) <= max_chunk:
        return [text]
    # First pass: group whole sentences up to max_chunk
    chunks = []
    current = ''
    for s in _SPLIT_RE.split(text):
        if not s:
            continue
        if current and len(current) + len(s) > max_chunk:
            chunks.append(current)
            current = s
        else:
            current += s
    if current:
        chunks.append(current)
    # Second pass: an over-long sentence is broken at the latest secondary
    # separator inside the window, and only hard-cut when there is none.
    final = []
    for c in chunks:
        while len(c) > max_chunk:
            cut = -1
            for sep in _SUB_SEPARATORS:
                pos = c.rfind(sep, 0, max_chunk)
                if pos >= 0:
                    cut = max(cut, pos + len(sep))
                    if sep == '\n':
                        break
            if cut <= 0:
                cut = max_chunk
            final.append(c[:cut])
            c = c[cut:]
        if c:
            final.append(c)
    return final if final else [text]


def _concat_mp3(segments):
    """Concatenate MP3 byte segments. Simple append works for MP3 frames."""
    return b''.join(segments)


_FFMPEG_AVAILABLE = shutil.which('ffmpeg') is not None
_FORMAT_MIME = {
    'mp3': 'audio/mpeg',
    'wav': 'audio/wav',
    'ogg': 'audio/ogg; codecs=opus',
    'aac': 'audio/aac',
    'flac': 'audio/flac',
    'pcm': 'audio/pcm',
    'opus': 'audio/ogg; codecs=opus',
}


# ffmpeg output muxer + codec args per requested format. Note 'opus' must name
# the codec explicitly: the ogg muxer defaults to vorbis, which would contradict
# the 'audio/ogg; codecs=opus' content type we advertise for it.
_FFMPEG_ARGS = {
    'wav': ['-f', 'wav'],
    'ogg': ['-c:a', 'libopus', '-f', 'ogg'],
    'opus': ['-c:a', 'libopus', '-f', 'ogg'],
    'aac': ['-f', 'adts'],
    'flac': ['-f', 'flac'],
    'pcm': ['-ar', '24000', '-ac', '1', '-f', 's16le'],
}


def _convert_audio(audio_bytes: bytes, fmt: str):
    """Convert audio to the requested format using ffmpeg.

    Returns (bytes, actual_format). On any failure — ffmpeg missing, unknown
    format, non-zero exit, timeout — the original MP3 bytes are returned along
    with 'mp3', so callers never advertise a content type the payload doesn't
    match.
    """
    if fmt == 'mp3' or not _FFMPEG_AVAILABLE or fmt not in _FFMPEG_ARGS:
        return audio_bytes, 'mp3'
    try:
        proc = subprocess.run(
            ['ffmpeg', '-hide_banner', '-loglevel', 'error',
             '-i', 'pipe:0'] + _FFMPEG_ARGS[fmt] + ['-y', 'pipe:1'],
            input=audio_bytes, capture_output=True, timeout=FFMPEG_TIMEOUT,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout, fmt
        log.debug("Audio conversion to %s failed (rc=%d): %s", fmt, proc.returncode,
                  proc.stderr[:200] if proc.stderr else '')
    except subprocess.TimeoutExpired:
        log.warning("Audio conversion to %s timed out after %ss", fmt, FFMPEG_TIMEOUT)
    except Exception as e:
        log.debug("Audio conversion to %s failed: %s", fmt, e)
    return audio_bytes, 'mp3'


def _shutdown_edge_executor():
    global _edge_executor
    if _edge_executor is None:
        return
    executor = _edge_executor
    _edge_executor = None
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        executor.shutdown(wait=False)


# Registered via _graceful_shutdown (below), which calls this; a second
# atexit.register here would run the whole shutdown path twice.


# ──────────────────────────────────────────────
# Admin auth helper
# ──────────────────────────────────────────────

def _send_webhook(event_type, data):
    """Send webhook notification in background thread."""
    if not WEBHOOK_URL:
        return
    events = [e.strip() for e in WEBHOOK_EVENTS.split(',')]
    if event_type not in events:
        return
    def _do_send():
        payload = {
            'event': event_type,
            'timestamp': datetime.now().isoformat(),
            'version': __version__,
            'data': data,
        }
        for attempt in range(3):
            try:
                response = _http_session.post(
                    WEBHOOK_URL, json=payload, timeout=(5, 10))
                response.close()
                return
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == 2:
                    log.debug('Webhook send failed after retries: %s', e)
                    return
                time.sleep(0.5 * (attempt + 1))
            except Exception as e:
                log.debug('Webhook send failed: %s', e)
                return
    threading.Thread(target=_do_send, daemon=True).start()


def _check_api_key():
    """Check if request has a valid API key. Returns error Response or None."""
    # Required authentication must fail closed even when an operator forgot to
    # configure API_KEYS. ADMIN_TOKEN can still be used as a synthesis key.
    if not API_KEYS_REQUIRED:
        return None
    auth = request.headers.get('Authorization', '')
    token = request.args.get('api_key', '') or request.args.get('token', '')
    key = None
    if auth[:7].lower() == 'bearer ':
        key = auth[7:].strip()
    elif token:
        key = token
    if not key or key not in API_KEYS:
        # ADMIN_TOKEN also works as API key
        if ADMIN_TOKEN and key == ADMIN_TOKEN:
            return None
        return _error_response('Invalid or missing API key', 401, 'authentication_error')
    return None


def _check_daily_quota(ip, chars):
    """Check and update daily character quota. Returns error Response or None."""
    global _daily_cleanup_counter
    if DAILY_CHAR_QUOTA <= 0:
        return None
    today = datetime.now().strftime('%Y-%m-%d')
    exceeded = False
    with _daily_char_lock:
        usage = _daily_char_usage.get(ip, {})
        current = usage.get(today, 0)
        if current + chars > DAILY_CHAR_QUOTA:
            # Build the response outside the lock (below); Response construction
            # touches the request context and has no business running under it.
            exceeded = True
            remaining = max(0, DAILY_CHAR_QUOTA - current)
        else:
            usage[today] = current + chars
            _daily_char_usage[ip] = usage
            # Clean old dates
            for d in [d for d in usage if d != today]:
                del usage[d]
        # Also expire records belonging to IPs that never return. Looking only
        # for empty dictionaries leaves yesterday's nonempty records forever.
        # Run on rejected checks as well so exhausted clients don't postpone GC.
        _daily_cleanup_counter += 1
        if _daily_cleanup_counter >= 100:
            _daily_cleanup_counter = 0
            for address, recorded in list(_daily_char_usage.items()):
                for day in [day for day in recorded if day != today]:
                    del recorded[day]
                if not recorded:
                    del _daily_char_usage[address]
    if exceeded:
        return _error_response(
            f'Daily quota exceeded ({DAILY_CHAR_QUOTA} chars/day)', 429, 'quota_exceeded',
            headers={'X-DailyQuota-Limit': str(DAILY_CHAR_QUOTA),
                     'X-DailyQuota-Remaining': str(remaining),
                     'Retry-After': '86400'},
            remaining=remaining)
    return None


def _int_arg(name, default, minimum=None, maximum=None):
    """Read an integer query parameter, clamped, without raising on garbage.

    ``?limit=abc`` used to reach int() directly and surface as a 500.
    """
    try:
        value = int(str(request.args.get(name, default)).strip())
    except (TypeError, ValueError):
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _error_response(message, status=400, error_type='invalid_request_error',
                    headers=None, **extra):
    """Return standardized error JSON response.

    Any keyword arguments beyond the named ones are merged into the ``error``
    object (e.g. ``remaining=`` on a quota rejection).
    """
    body = {
        'message': message,
        'type': error_type,
        'request_id': getattr(request, '_request_id', None),
    }
    body.update(extra)
    return Response(
        json.dumps({'error': body}, ensure_ascii=False),
        status=status,
        mimetype='application/json',
        headers=headers or {},
    )


def _extract_bearer_token():
    """Extract header auth; never accept credentials in logged request URLs."""
    auth = request.headers.get('Authorization', '')
    if auth[:7].lower() == 'bearer ':
        token = auth[7:].strip()
    else:
        token = auth.strip()
    return token


def _is_admin():
    """Return True if admin auth is satisfied (or not required)."""
    if not ADMIN_TOKEN:
        return True
    return hmac.compare_digest(_extract_bearer_token(), ADMIN_TOKEN)


def _admin_origin_allowed():
    """Block browser cross-site access when admin auth is intentionally disabled.

    Command-line clients do not send Origin/Sec-Fetch-Site and keep the legacy
    no-token behavior. Browser requests must originate from the same host, which
    prevents wildcard CORS from exposing or mutating settings from another site.
    """
    if request.headers.get('Sec-Fetch-Site', '').lower() == 'cross-site':
        return False
    origin = request.headers.get('Origin', '').strip()
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (parsed.scheme in ('http', 'https')
            and parsed.netloc.lower() == request.host.lower())


def _check_admin():
    """Return error Response if ADMIN_TOKEN is set but request lacks auth."""
    if not ADMIN_TOKEN and not _admin_origin_allowed():
        return _error_response(
            'Cross-site admin requests are not allowed', 403,
            'permission_error')
    if _is_admin():
        return None
    return _error_response('Unauthorized', 401, 'authentication_error')


def _can_view_custom_voices():
    """Allow private catalog metadata to authenticated or same-origin clients."""
    return _is_admin() and (bool(ADMIN_TOKEN) or _admin_origin_allowed())

FISH_AUDIO_DEFAULT_VOICE = 'fish-default'
DOUBAO_DEFAULT_VOICE = 'zh_female_cancan_uranus_bigtts'


DEFAULT_CONFIG = {
    'provider': 'edge',
    'doubao_api_key': '',
    # Built-in voice IDs select their own model; this preference disambiguates
    # custom/cloned IDs that do not contain a model version.
    'doubao_model': 'auto',
    # Kept under its historical key for compatibility; this is the Doubao
    # provider's saved voice, not the cross-provider request default.
    'default_voice': DOUBAO_DEFAULT_VOICE,
    'tencent_secret_id': '',
    'tencent_secret_key': '',
    'tencent_voice': '501002',
    'tencent_region': 'ap-guangzhou',
    'edge_voice': 'zh-CN-XiaoxiaoNeural',
    'xiaomi_api_key': '',
    'xiaomi_voice': 'mimo_default',
    'fishaudio_api_key': '',
    'fishaudio_voice': FISH_AUDIO_DEFAULT_VOICE,
    'fishaudio_reference_id': '',
    'custom_voices': {
        'doubao': [],
        'fishaudio': [],
    },
    # These values are persisted by the admin UI. The legacy environment
    # variables above are used only as defaults for older config files.
    'fallback_enabled': FALLBACK_TO_EDGE,
    'fallback_voice': FALLBACK_VOICE,
    'fallback_retry_count': FALLBACK_RETRY_COUNT,
    'fallback_retry_delay_ms': FALLBACK_RETRY_DELAY_MS,
    'pronunciation_dict': {},  # custom word->replacement mapping
    'voice_favorites': [],  # list of voice IDs the user has bookmarked
}

# ──────────────────────────────────────────────
# Voice catalogs
# ──────────────────────────────────────────────
DOUBAO_RESOURCE_ID = 'seed-tts-2.0'
DOUBAO_V3_MODEL = 'doubao-seed-tts-3.0'
DOUBAO_V3_TEXT_LIMIT = 10000
DOUBAO_MODELS = ('auto', DOUBAO_RESOURCE_ID, DOUBAO_V3_MODEL)

DOUBAO_V2_VOICES = [
    {"id": "zh_female_cancan_uranus_bigtts", "name": "知性灿灿 2.0"},
    {"id": "zh_female_shuangkuaisisi_uranus_bigtts", "name": "爽快思思 2.0"},
    {"id": "zh_female_tiexinnvsheng_uranus_bigtts", "name": "贴心女声 2.0"},
    {"id": "zh_female_jitangmei_uranus_bigtts", "name": "鸡汤妹妹 2.0"},
    {"id": "zh_female_mengyatou_uranus_bigtts", "name": "萌丫头 2.0"},
    {"id": "zh_male_shaonianzixin_uranus_bigtts", "name": "少年梓辛 2.0"},
    {"id": "zh_male_wennuanahu_uranus_bigtts", "name": "温暖阿虎 2.0"},
    {"id": "zh_male_cixingjieshuonan_uranus_bigtts", "name": "磁性解说男声 2.0"},
    {"id": "zh_male_xuanyijieshuo_uranus_bigtts", "name": "悬疑解说 2.0"},
    {"id": "zh_male_baqiqingshu_uranus_bigtts", "name": "霸气青叔 2.0"},
    {"id": "zh_female_shaoergushi_uranus_bigtts", "name": "少儿故事 2.0"},
]

# Official TTS 3.0 catalog (deduplicated by voice_type), including Chinese,
# English, narration, conversational, and dialect voices.
DOUBAO_V3_DEFAULT_VOICE = 'multi_female_tuanzi_v3_uranus_bigtts'
DOUBAO_V3_VOICES = [
    {'id': 'multi_female_tuanzi_v3_uranus_bigtts', 'name': '团子 3.0'},
    {'id': 'multi_male_taocheng_v3_uranus_bigtts', 'name': '小天 3.0'},
    {'id': 'multi_male_m191_v3_uranus_bigtts', 'name': '云舟 3.0'},
    {'id': 'multi_female_zhixingnv_v3_uranus_bigtts', 'name': '知性女声 3.0'},
    {'id': 'multi_female_xinlingjitang_v3_uranus_bigtts', 'name': '心灵鸡汤 3.0'},
    {'id': 'multi_male_jamie_v3_uranus_bigtts', 'name': 'Jamie 3.0'},
    {'id': 'multi_female_wenrouxiaoya_v3_uranus_bigtts', 'name': '温柔小雅 3.0'},
    {'id': 'multi_male_youyoujunzi_v3_uranus_bigtts', 'name': '悠悠君子 3.0'},
    {'id': 'multi_female_wenroushunv_v3_uranus_bigtts', 'name': '温柔淑女 3.0'},
    {'id': 'multi_male_yangguangqingnian_v3_uranus_bigtts', 'name': '阳光青年 3.0'},
    {'id': 'multi_female_kefunvsheng_v3_uranus_bigtts', 'name': '暖阳女声 3.0'},
    {'id': 'multi_female_huoliyingxiao_nv_v3_uranus_bigtts', 'name': '活力小满 3.0'},
    {'id': 'multi_female_wenroucuishou_lingling_v3_uranus_bigtts', 'name': '外呼凌凌 3.0'},
    {'id': 'multi_female_jietingkefu_wanjun_v3_uranus_bigtts', 'name': '客服婉君 3.0'},
    {'id': 'multi_female_yingxiaokefu_xiaonan_v3_uranus_bigtts', 'name': '营销小楠 3.0'},
    {'id': 'multi_female_sarah_v3_uranus_bigtts', 'name': 'Sarah 3.0'},
    {'id': 'multi_female_wenrouzhishijieshuonv_v3_uranus_bigtts', 'name': 'Megan 3.0'},
    {'id': 'multi_female_scarlet_p1_v3_uranus_bigtts', 'name': 'Scarlet 3.0'},
    {'id': 'multi_female_lana_del_rey_parky_s_p1_v3_uranus_bigtts', 'name': 'Ivy 3.0'},
    {'id': 'multi_female_jenny_v3_uranus_bigtts', 'name': 'Jenny 3.0'},
    {'id': 'multi_female_yingyujiaoxue_v3_uranus_bigtts', 'name': 'Tina老师 3.0'},
    {'id': 'multi_female_zendaya_p1_v3_uranus_bigtts', 'name': 'Zendaya 3.0'},
    {'id': 'multi_female_myra_cmb_v3_uranus_bigtts', 'name': 'Sunny 3.0'},
    {'id': 'multi_female_myra_v3_uranus_bigtts', 'name': 'Myra 3.0'},
    {'id': 'multi_male_michael_kevin_v3_uranus_bigtts', 'name': 'Michael_Kevin 3.0'},
    {'id': 'multi_male_michael_v3_uranus_bigtts', 'name': 'Hank 3.0'},
    {'id': 'multi_female_mel_v3_uranus_bigtts', 'name': 'Mel 3.0'},
    {'id': 'multi_male_kevin_v3_uranus_bigtts', 'name': 'Kevin 3.0'},
    {'id': 'multi_male_josh_coery_v3_uranus_bigtts', 'name': 'Josiah 3.0'},
    {'id': 'multi_female_xiaoxue_v3_uranus_bigtts', 'name': '儿童绘本 3.0'},
    {'id': 'multi_male_xuanyijieshuo_v3_uranus_bigtts', 'name': '悬疑解说 3.0'},
    {'id': 'multi_female_shaoergushi_v3_uranus_bigtts', 'name': '少儿故事 3.0'},
    {'id': 'multi_male_shenyeboke_v3_uranus_bigtts', 'name': '深夜播客 3.0'},
    {'id': 'multi_male_qingcang_v3_uranus_bigtts', 'name': '擎苍 3.0'},
    {'id': 'multi_male_m208_v3_uranus_bigtts', 'name': 'Levi 3.0'},
    {'id': 'multi_male_audiobooknick_v3_uranus_bigtts', 'name': 'Peter 3.0'},
    {'id': 'multi_male_mpho_v3_uranus_bigtts', 'name': 'Owen 3.0'},
    {'id': 'multi_male_benukaudiobook_v3_uranus_bigtts', 'name': 'Tobias 3.0'},
    {'id': 'multi_male_marcus_v3_uranus_bigtts', 'name': 'Marcus 3.0'},
    {'id': 'multi_female_tvbnv_v3_uranus_bigtts', 'name': 'TVB女声 3.0'},
    {'id': 'multi_male_yizhipiannan_v3_uranus_bigtts', 'name': '译制片男 3.0'},
    {'id': 'multi_female_qiaopinv_v3_uranus_bigtts', 'name': '俏皮女声 3.0'},
    {'id': 'multi_male_sunwukong_v3_uranus_bigtts', 'name': '猴哥 3.0'},
    {'id': 'multi_female_peiqi_v3_uranus_bigtts', 'name': '佩奇猪 3.0'},
    {'id': 'multi_male_ruyayichen_v3_uranus_bigtts', 'name': '儒雅逸辰 3.0'},
    {'id': 'multi_female_mizai_v3_uranus_bigtts', 'name': '黑猫侦探社咪仔 3.0'},
    {'id': 'multi_male_liangsangmengzai_v3_uranus_bigtts', 'name': '亮嗓萌仔 3.0'},
    {'id': 'multi_female_liuchangnv_v3_uranus_bigtts', 'name': '流畅女声 3.0'},
    {'id': 'multi_male_lanyinmianbao_v3_uranus_bigtts', 'name': '懒音绵宝 3.0'},
    {'id': 'multi_female_chunribu_v3_uranus_bigtts', 'name': '春日部姐姐 3.0'},
    {'id': 'multi_female_xiaohe_taiwan_v3_uranus_bigtts', 'name': '小何 3.0'},
    {'id': 'multi_male_kailangdidi_v3_uranus_bigtts', 'name': '开朗弟弟 3.0'},
    {'id': 'multi_male_tim_v3_uranus_bigtts', 'name': 'Tim 3.0'},
    {'id': 'multi_female_stokie_v3_uranus_bigtts', 'name': 'Stokie 3.0'},
    {'id': 'multi_female_lisa_v3_uranus_bigtts', 'name': 'Lisa 3.0'},
    {'id': 'multi_female_lisaamused_v3_uranus_bigtts', 'name': 'Grace 3.0'},
    {'id': 'multi_female_dacey_v3_uranus_bigtts', 'name': 'Dacey 3.0'},
    {'id': 'multi_male_emompho_v3_uranus_bigtts', 'name': 'Mpho 3.0'},
    {'id': 'multi_female_emosarah_v3_uranus_bigtts', 'name': 'Naomi 3.0'},
    {'id': 'multi_female_changshadialectfemalevoicedb_1_v3_uranus_bigtts', 'name': '长沙小湘 3.0'},
    {'id': 'multi_male_cantonesemalevoicedb_3_v3_uranus_bigtts', 'name': '粤语小滨 3.0'},
    {'id': 'multi_female_henandialectfemalevoicedb_1_v3_uranus_bigtts', 'name': '豫州小妮 3.0'},
    {'id': 'multi_female_sichuandialectfemalevoicedb_3_v3_uranus_bigtts', 'name': '安逸川妹 3.0'},
    {'id': 'multi_female_cantonesefemalevoicedb_4_v3_uranus_bigtts', 'name': '粤语小洁 3.0'},
    {'id': 'multi_female_sharron_v3_uranus_bigtts', 'name': 'Sharron 3.0'},
    {'id': 'multi_male_motivational-coach_v3_uranus_bigtts', 'name': 'Rory 3.0'},
    {'id': 'multi_female_rachel_p1_v3_uranus_bigtts', 'name': 'Rachel 3.0'},
    {'id': 'multi_male_michael-mouse_v3_uranus_bigtts', 'name': 'Chip 3.0'},
    {'id': 'multi_male_joker_v3_uranus_bigtts', 'name': 'Joker 3.0'},
]
# Preserve the historical 2.0 ordering and saved default when upgrading.
DOUBAO_VOICES = DOUBAO_V2_VOICES + DOUBAO_V3_VOICES

# Public Doubao voices currently use these prefixes. A configured custom speaker
# may use another identifier (for example a cloned voice), which is handled by
# the explicit provider path below instead of relying on prefix inference.
_DOUBAO_VOICE_PREFIXES = ('zh_', 'en_', 'multi_', 'ICL_', 'saturn_')
_CUSTOM_VOICE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')
# Fish Audio reference IDs are commonly 32 hexadecimal characters.  Keep this
# narrow so an arbitrary typo is not silently treated as a Fish voice.
_FISH_AUDIO_REFERENCE_ID_RE = re.compile(r'^[A-Fa-f0-9]{32}$')

LEGACY_DOUBAO_VOICE_MAP = {
    'zh_female_cancan_mars_bigtts': 'zh_female_cancan_uranus_bigtts',
    'zh_female_shuangkuaisisi_moon_bigtts': 'zh_female_shuangkuaisisi_uranus_bigtts',
    'zh_female_tiexinnvsheng_mars_bigtts': 'zh_female_tiexinnvsheng_uranus_bigtts',
    'zh_female_jitangmeimei_mars_bigtts': 'zh_female_jitangmei_uranus_bigtts',
    'zh_female_mengyatou_mars_bigtts': 'zh_female_mengyatou_uranus_bigtts',
    'zh_male_shaonianzixin_moon_bigtts': 'zh_male_shaonianzixin_uranus_bigtts',
    'zh_male_wennuanahu_moon_bigtts': 'zh_male_wennuanahu_uranus_bigtts',
    'zh_male_jieshuonansheng_mars_bigtts': 'zh_male_cixingjieshuonan_uranus_bigtts',
}

# These names were previously backed by invalid placeholder reference IDs.
# Keep old configs and copied request URLs working by mapping them to Fish
# Audio's reference-free default voice.
LEGACY_FISH_AUDIO_VOICE_MAP = {
    'fish-animated': FISH_AUDIO_DEFAULT_VOICE,
    'fish-speech-zh': FISH_AUDIO_DEFAULT_VOICE,
    'fish-audio-male': FISH_AUDIO_DEFAULT_VOICE,
    'fish-narrator': FISH_AUDIO_DEFAULT_VOICE,
}


# These Azure-only voices were previously listed in EDGE_VOICES, but Microsoft's
# free Edge Read Aloud endpoint rejects them with NoAudioReceived. Map saved
# configs, favorites, and old client URLs to active Edge voices of matching
# language and gender.
LEGACY_EDGE_VOICE_MAP = {
    'zh-CN-XiaochenNeural': 'zh-CN-XiaoxiaoNeural',
    'zh-CN-XiaohanNeural': 'zh-CN-XiaoxiaoNeural',
    'zh-CN-XiaomengNeural': 'zh-CN-XiaoxiaoNeural',
    'zh-CN-XiaomoNeural': 'zh-CN-XiaoxiaoNeural',
    'zh-CN-XiaoqiuNeural': 'zh-CN-XiaoxiaoNeural',
    'zh-CN-XiaoruiNeural': 'zh-CN-XiaoxiaoNeural',
    'zh-CN-XiaoshuangNeural': 'zh-CN-XiaoyiNeural',
    'zh-CN-XiaoyanNeural': 'zh-CN-XiaoxiaoNeural',
    'zh-CN-XiaoyouNeural': 'zh-CN-XiaoyiNeural',
    'zh-CN-YunfengNeural': 'zh-CN-YunxiNeural',
    'zh-CN-YunhaoNeural': 'zh-CN-YunxiNeural',
    'zh-CN-YunyeNeural': 'zh-CN-YunxiNeural',
    'zh-CN-YunzeNeural': 'zh-CN-YunxiNeural',
    'en-US-DavisNeural': 'en-US-GuyNeural',
}


def _migrate_legacy_voice_id(voice):
    voice = LEGACY_DOUBAO_VOICE_MAP.get(voice, voice)
    voice = LEGACY_FISH_AUDIO_VOICE_MAP.get(voice, voice)
    return LEGACY_EDGE_VOICE_MAP.get(voice, voice)

TENCENT_VOICES = [
    {"id": "501002", "name": "智菊 - 阅读女声"},
    {"id": "501000", "name": "智斌 - 阅读男声"},
    {"id": "501001", "name": "智兰 - 资讯女声"},
    {"id": "501003", "name": "智宇 - 阅读男声"},
    {"id": "601009", "name": "爱小芊 - 多情感女声"},
    {"id": "601008", "name": "爱小豪 - 多情感男声"},
    {"id": "601010", "name": "爱小娇 - 多情感女声"},
]

EDGE_VOICES = [
    # Chinese Mainland
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓 - 女声"},
    {"id": "zh-CN-YunxiNeural", "name": "云希 - 男声"},
    {"id": "zh-CN-YunjianNeural", "name": "云健 - 男声"},
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊 - 女声"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬 - 新闻"},
    {"id": "zh-CN-YunxiaNeural", "name": "云夏 - 男声"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北 - 东北女声"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "name": "晓妮 - 陕西女声"},
    # Chinese Taiwan
    {"id": "zh-TW-HsiaoChenNeural", "name": "曉臻 - 台湾女声"},
    {"id": "zh-TW-YunJheNeural", "name": "雲哲 - 台湾男声"},
    {"id": "zh-TW-HsiaoYuNeural", "name": "曉雨 - 台湾女声"},
    # Chinese HK (Cantonese)
    {"id": "zh-HK-HiuMaanNeural", "name": "曉曼 - 粤语女声"},
    {"id": "zh-HK-WanLungNeural", "name": "雲龍 - 粤语男声"},
    {"id": "zh-HK-HiuGaaiNeural", "name": "曉佳 - 粤语女声"},
    # English
    {"id": "en-US-JennyNeural", "name": "Jenny - English F"},
    {"id": "en-US-GuyNeural", "name": "Guy - English M"},
    {"id": "en-US-AriaNeural", "name": "Aria - English F"},
    {"id": "en-US-AndrewNeural", "name": "Andrew - English M"},
    {"id": "en-US-AvaNeural", "name": "Ava - English F"},
    {"id": "en-US-EmmaNeural", "name": "Emma - English F"},
    {"id": "en-US-BrianNeural", "name": "Brian - English M"},
    {"id": "en-GB-SoniaNeural", "name": "Sonia - British F"},
    {"id": "en-GB-RyanNeural", "name": "Ryan - British M"},
    # Japanese
    {"id": "ja-JP-NanamiNeural", "name": "Nanami - Japanese F"},
    {"id": "ja-JP-KeitaNeural", "name": "Keita - Japanese M"},
    # Korean
    {"id": "ko-KR-SunHiNeural", "name": "SunHi - Korean F"},
    {"id": "ko-KR-InJoonNeural", "name": "InJoon - Korean M"},
]

XIAOMI_VOICES = [
    {"id": "mimo_default", "name": "MiMo默认语音"},
    {"id": "default_zh", "name": "中文女声"},
    {"id": "default_eh", "name": "英文女声"},
]

FISH_AUDIO_VOICES = [
    {"id": FISH_AUDIO_DEFAULT_VOICE, "name": "默认音色"},
    {"id": "custom", "name": "自定义声音模型 (Reference ID)"},
]

ALL_PROVIDERS = ['doubao', 'tencent', 'edge', 'xiaomi', 'fishaudio']
OPENAI_TTS_MODELS = (
    'gpt-4o-mini-tts',
    'gpt-4o-mini-tts-2025-12-15',
    'tts-1',
    'tts-1-hd',
)
# Provider-specific model IDs make the server's non-OpenAI backends usable by
# clients that only send the standard OpenAI ``model``/``voice`` fields.  The
# IDs are aliases for routing; the upstream provider still supplies the audio.
OPENAI_PROVIDER_MODELS = {
    'legado-edge-tts': 'edge',
    'legado-volcengine-tts': 'doubao',
    DOUBAO_V3_MODEL: 'doubao',
    'legado-tencent-tts': 'tencent',
    'legado-xiaomi-mimo-tts': 'xiaomi',
    'legado-fish-audio-tts': 'fishaudio',
}
OPENAI_PROVIDER_MODEL_ALIASES = {
    **OPENAI_PROVIDER_MODELS,
    # Short/brand aliases are accepted for clients where model IDs are typed
    # manually.  Canonical IDs above are the ones advertised by /v1/models.
    'edge-tts': 'edge',
    'edge': 'edge',
    'doubao-tts': 'doubao',
    'volcengine-tts': 'doubao',
    'volcengine': 'doubao',
    DOUBAO_RESOURCE_ID: 'doubao',
    'seed-tts-3.0': 'doubao',
    'doubao': 'doubao',
    'tencent-tts': 'tencent',
    'tencent': 'tencent',
    'mimo-v2-tts': 'xiaomi',
    'mimo-v2': 'xiaomi',
    'xiaomi-mimo-tts': 'xiaomi',
    'xiaomi-mimo': 'xiaomi',
    'xiaomi-tts': 'xiaomi',
    'mimo': 'xiaomi',
    'fishaudio-tts': 'fishaudio',
    'fish-audio-tts': 'fishaudio',
    'fish-tts': 'fishaudio',
    'fish-audio': 'fishaudio',
    'fish-speech': 'fishaudio',
    'fishaudio': 'fishaudio',
}
OPENAI_TTS_MODELS = OPENAI_TTS_MODELS + tuple(OPENAI_PROVIDER_MODELS)
_DOUBAO_MODEL_ALIASES = {
    DOUBAO_RESOURCE_ID: DOUBAO_RESOURCE_ID,
    DOUBAO_V3_MODEL: DOUBAO_V3_MODEL,
    'seed-tts-3.0': DOUBAO_V3_MODEL,
}
CUSTOM_VOICE_PROVIDERS = ('doubao', 'fishaudio')
MAX_CUSTOM_VOICES_PER_PROVIDER = 100
MAX_CUSTOM_VOICE_NAME_LENGTH = 80
_PROVIDER_DISPLAY_NAMES = {
    'doubao': '火山引擎',
    'tencent': '腾讯云 TTS',
    'edge': 'Edge TTS',
    'xiaomi': '小米 MiMo',
    'fishaudio': 'Fish Audio',
}
_PROVIDER_VOICE_CATALOGS = {
    'doubao': DOUBAO_VOICES,
    'tencent': TENCENT_VOICES,
    'edge': EDGE_VOICES,
    'xiaomi': XIAOMI_VOICES,
    'fishaudio': FISH_AUDIO_VOICES,
}
_ALL_VOICE_IDS = set()
# ──────────────────────────────────────────────
# Voice name -> ID lookup (for OpenAI compat)
# ──────────────────────────────────────────────

_VOICE_NAME_TO_ID = {}
for _voices in [EDGE_VOICES, DOUBAO_VOICES, TENCENT_VOICES, XIAOMI_VOICES, FISH_AUDIO_VOICES]:
    for _v in _voices:
        _ALL_VOICE_IDS.add(_v['id'])
        _VOICE_NAME_TO_ID[_v['name'].lower()] = _v['id']

# Common aliases for easier configuration
_VOICE_ALIASES = {
    # OpenAI compatible aliases
    'alloy': 'zh-CN-XiaoxiaoNeural',
    'ash': 'zh-CN-YunxiaNeural',
    'ballad': 'zh-CN-XiaoyiNeural',
    'coral': 'zh-CN-XiaoxiaoNeural',
    'echo': 'zh-CN-YunxiNeural',
    'fable': 'zh-CN-XiaoyiNeural',
    'onyx': 'zh-CN-YunjianNeural',
    'nova': 'zh-CN-XiaoxiaoNeural',
    'sage': 'zh-CN-YunyangNeural',
    'shimmer': 'zh-CN-XiaoyiNeural',
    'verse': 'zh-CN-YunyangNeural',
    'marin': 'zh-CN-XiaoxiaoNeural',
    'cedar': 'zh-CN-YunjianNeural',
    # Chinese shorthand
    '晓晓': 'zh-CN-XiaoxiaoNeural',
    '云希': 'zh-CN-YunxiNeural',
    '晓伊': 'zh-CN-XiaoyiNeural',
    '云健': 'zh-CN-YunjianNeural',
    '云扬': 'zh-CN-YunyangNeural',
    '云夏': 'zh-CN-YunxiaNeural',
    '晓北': 'zh-CN-liaoning-XiaobeiNeural',
    '晓妮': 'zh-CN-shaanxi-XiaoniNeural',
    '晓辰': 'zh-CN-XiaoxiaoNeural',
    '晓涵': 'zh-CN-XiaoxiaoNeural',
    # Doubao shorthand
    '灿灿': 'zh_female_cancan_uranus_bigtts',
    '思思': 'zh_female_shuangkuaisisi_uranus_bigtts',
    # Display names used before the official "2.0" suffix was added.
    '知性灿灿': 'zh_female_cancan_uranus_bigtts',
    '爽快思思': 'zh_female_shuangkuaisisi_uranus_bigtts',
    '贴心女声': 'zh_female_tiexinnvsheng_uranus_bigtts',
    '鸡汤妹妹': 'zh_female_jitangmei_uranus_bigtts',
    '萌丫头': 'zh_female_mengyatou_uranus_bigtts',
    '少年梓辛': 'zh_male_shaonianzixin_uranus_bigtts',
    '温暖阿虎': 'zh_male_wennuanahu_uranus_bigtts',
    '磁性解说男声': 'zh_male_cixingjieshuonan_uranus_bigtts',
    '悬疑解说': 'zh_male_xuanyijieshuo_uranus_bigtts',
    '霸气青叔': 'zh_male_baqiqingshu_uranus_bigtts',
    '少儿故事': 'zh_female_shaoergushi_uranus_bigtts',
    # Historical typo retained as a display-name alias, but it now resolves to
    # the supported 2.0 voice rather than the removed Mars voice.
    '甸甘': 'zh_female_cancan_uranus_bigtts',
}
_VOICE_ALIASES.update(LEGACY_DOUBAO_VOICE_MAP)
_VOICE_ALIASES.update(LEGACY_FISH_AUDIO_VOICE_MAP)
_VOICE_ALIASES.update(LEGACY_EDGE_VOICE_MAP)
# Aliases must resolve to a real voice ID, otherwise resolve_provider() sends the
# request to a provider that will reject it.
_VOICE_ALIASES = {k: v for k, v in _VOICE_ALIASES.items() if v in _ALL_VOICE_IDS}
_VOICE_NAME_TO_ID.update({k.lower(): v for k, v in _VOICE_ALIASES.items()})


def _sanitize_voice(value):
    """Strip header-injection characters and whitespace from a voice parameter."""
    if value is None:
        return ''
    return str(value).strip().replace('\r', '').replace('\n', '').replace('\x00', '')


def _normalize_custom_voice_entry(provider, item, *, reject_builtin=True):
    """Return a canonical custom voice entry and a validation error, if any."""
    if provider not in CUSTOM_VOICE_PROVIDERS:
        return None, f'服务商 {provider or "(空)"} 不支持自定义音色'
    if not isinstance(item, dict):
        return None, '自定义音色条目必须是 JSON 对象'
    unknown_fields = set(item) - {'id', 'name'}
    if unknown_fields:
        return None, f'自定义音色包含未知字段: {sorted(unknown_fields)[0]}'
    voice_id = item.get('id')
    name = item.get('name')
    if not isinstance(voice_id, str):
        return None, '音色 ID 必须是字符串'
    if not isinstance(name, str):
        return None, '音色名称必须是字符串'
    voice_id = voice_id.strip()
    name = name.strip()
    if not voice_id or not _CUSTOM_VOICE_ID_RE.fullmatch(voice_id):
        return None, '音色 ID 格式无效（最多 128 个字母、数字或 ._:-）'
    if not name:
        return None, '音色名称不能为空'
    if len(name) > MAX_CUSTOM_VOICE_NAME_LENGTH:
        return None, f'音色名称不能超过 {MAX_CUSTOM_VOICE_NAME_LENGTH} 个字符'
    if any(ord(char) < 32 for char in name):
        return None, '音色名称不能包含控制字符'
    if reject_builtin:
        builtins = {
            voice['id']
            for voices in _PROVIDER_VOICE_CATALOGS.values()
            for voice in voices
        }
        if voice_id in builtins:
            return None, '内置音色无需添加到自定义音色库'
        inferred = resolve_provider(voice_id)
        if provider == 'doubao' and inferred not in (None, 'doubao'):
            return None, f'音色 {voice_id} 不属于服务商 doubao'
        if (provider == 'fishaudio' and inferred is not None
                and not _FISH_AUDIO_REFERENCE_ID_RE.fullmatch(voice_id)):
            return None, f'音色 {voice_id} 不能作为 Fish Audio Reference ID'
    return {'id': voice_id, 'name': name}, None


def _normalize_custom_voice_library(value, *, strict=False):
    """Normalize the persisted provider -> [{id, name}] custom voice mapping."""
    result = {provider: [] for provider in CUSTOM_VOICE_PROVIDERS}
    if not isinstance(value, dict):
        return (None, 'custom_voices 必须是 JSON 对象') if strict else (result, None)
    unknown = set(value) - set(CUSTOM_VOICE_PROVIDERS)
    if strict and unknown:
        return None, f'不支持自定义音色的服务商: {sorted(unknown)[0]}'
    for provider in CUSTOM_VOICE_PROVIDERS:
        entries = value.get(provider, [])
        if not isinstance(entries, list):
            if strict:
                return None, f'custom_voices.{provider} 必须是数组'
            continue
        if strict and len(entries) > MAX_CUSTOM_VOICES_PER_PROVIDER:
            return None, (
                f'{provider} 自定义音色最多 {MAX_CUSTOM_VOICES_PER_PROVIDER} 条'
            )
        seen = set()
        for raw_entry in entries:
            entry, error = _normalize_custom_voice_entry(provider, raw_entry)
            if error:
                if strict:
                    return None, f'custom_voices.{provider}: {error}'
                continue
            if entry['id'] in seen:
                if strict:
                    return None, f'{provider} 自定义音色 ID 重复: {entry["id"]}'
                continue
            if len(result[provider]) >= MAX_CUSTOM_VOICES_PER_PROVIDER:
                break
            seen.add(entry['id'])
            result[provider].append(entry)
    return result, None


def _custom_voice_library(config=None):
    config = load_config() if config is None else config
    library, _ = _normalize_custom_voice_library(
        config.get('custom_voices', {}), strict=False)
    return library


def _add_migrated_custom_voice(library, provider, voice_id, name):
    entry, error = _normalize_custom_voice_entry(
        provider, {'id': voice_id, 'name': name})
    if error:
        return False
    entries = library[provider]
    if any(item['id'] == entry['id'] for item in entries):
        return True
    if len(entries) >= MAX_CUSTOM_VOICES_PER_PROVIDER:
        return False
    entries.append(entry)
    return True


def _migrate_custom_voice_config(config):
    """Normalize the library and preserve legacy single custom voice settings."""
    original_library = config.get('custom_voices')
    library, _ = _normalize_custom_voice_library(original_library, strict=False)
    changed = original_library != library

    fish_reference = config.get('fishaudio_reference_id', '')
    if isinstance(fish_reference, str):
        fish_reference = fish_reference.strip()
        if config.get('fishaudio_reference_id') != fish_reference:
            config['fishaudio_reference_id'] = fish_reference
            changed = True
        if fish_reference and _add_migrated_custom_voice(
                library, 'fishaudio', fish_reference, '未命名自定义音色'):
            if config.get('fishaudio_voice') == 'custom':
                config['fishaudio_voice'] = fish_reference
                changed = True

    doubao_voice = config.get('default_voice')
    all_builtin_ids = {
        voice['id']
        for voices in _PROVIDER_VOICE_CATALOGS.values()
        for voice in voices
    }
    if (isinstance(doubao_voice, str)
            and _CUSTOM_VOICE_ID_RE.fullmatch(doubao_voice)
            and doubao_voice not in all_builtin_ids):
        _add_migrated_custom_voice(
            library, 'doubao', doubao_voice, '未命名自定义音色')

    if config.get('custom_voices') != library:
        config['custom_voices'] = library
        changed = True
    return changed


def _resolve_voice_alias(voice):
    """Map a display name or alias to a canonical voice ID.

    Known IDs are returned untouched so a voice whose ID also appears as some
    other voice's display name can never be rewritten.
    """
    if not voice or voice in _ALL_VOICE_IDS:
        return voice
    return _VOICE_NAME_TO_ID.get(voice.lower(), voice)


_OPENAI_VOICE_PROVIDER_ALIASES = {
    'edge': 'edge',
    'doubao': 'doubao',
    'volcengine': 'doubao',
    'tencent': 'tencent',
    'xiaomi': 'xiaomi',
    'mimo': 'xiaomi',
    'fishaudio': 'fishaudio',
    'fish': 'fishaudio',
    'fish-audio': 'fishaudio',
}


def _openai_provider_for_model(model):
    """Return the fixed Provider selected by an OpenAI-compatible model ID."""
    normalized = _sanitize_voice(model).lower()
    return OPENAI_PROVIDER_MODEL_ALIASES.get(normalized)


def _split_openai_voice_namespace(value):
    """Support ``provider:voice`` (or ``provider/voice``) in standard clients.

    OpenAI's public speech schema has no provider field.  A namespace is useful
    for generic model IDs and for custom Fish/Volcengine voice IDs that cannot
    be inferred from their raw identifier.  Only known provider prefixes are
    stripped; colons inside the actual voice ID remain untouched.
    """
    voice = _sanitize_voice(value)
    for separator in (':', '/'):
        prefix, marker, remainder = voice.partition(separator)
        if not marker or not remainder:
            continue
        provider = _OPENAI_VOICE_PROVIDER_ALIASES.get(prefix.lower())
        if provider:
            return remainder, provider
    return voice, None


def _openai_voice_from_model(model, config=None):
    """Resolve a recognizable provider voice supplied in OpenAI's ``model``.

    Some OpenAI-compatible clients expose only a model field when configuring a
    TTS target.  Keep normal model IDs untouched, but allow a real provider
    voice ID (including a Fish Audio Reference ID) to serve as that model
    value.  Unknown tokens are deliberately ignored so a typo still follows
    the normal model/default-voice path.
    """
    token = _sanitize_voice(model)
    if (not token or token in OPENAI_TTS_MODELS
            or _openai_provider_for_model(token)):
        return '', None

    config = load_config() if config is None else config
    candidate, namespaced_provider = _split_openai_voice_namespace(token)
    library = _custom_voice_library(config)

    def _saved_custom_provider(voice):
        for provider in CUSTOM_VOICE_PROVIDERS:
            if any(item.get('id') == voice for item in library.get(provider, [])):
                return provider
            field = _ACTIVE_VOICE_FIELDS.get(provider)
            if (field and config.get(field) == voice
                    and _is_valid_provider_voice(provider, voice, config)):
                return provider
        return None

    # Preserve a saved custom ID before expanding aliases such as ``nova``;
    # the same text may intentionally be a Volcengine/Fish custom voice.
    saved_provider = _saved_custom_provider(candidate)
    if saved_provider:
        if not namespaced_provider or namespaced_provider == saved_provider:
            return candidate, saved_provider
        return '', None

    candidate = _resolve_voice_alias(candidate)
    if namespaced_provider:
        if _is_valid_provider_voice(namespaced_provider, candidate, config):
            return candidate, namespaced_provider
        return '', None

    inferred = resolve_provider(candidate)
    if inferred and _is_valid_provider_voice(inferred, candidate, config):
        return candidate, inferred

    saved_provider = _saved_custom_provider(candidate)
    if saved_provider:
        return candidate, saved_provider
    return '', None


def _tts_headers(audio, requested_provider, requested_voice,
                 final_provider, final_voice, chars):
    """Standard audio response headers, including fallback disclosure."""
    headers = {
        'Content-Length': str(len(audio)),
        'X-TTS-Chars': str(chars),
        'Cache-Control': 'no-store',
    }
    headers.update(_tts_metadata_headers(
        requested_provider, requested_voice, final_provider, final_voice))
    return headers


def _tts_retry_headers():
    """Expose the application-level retry count on success and failure."""
    count = (getattr(request, '_tts_retry_count', 0)
             if has_request_context() else 0)
    return {'X-TTS-Retry-Count': str(count)}


def _tts_metadata_headers(requested_provider, requested_voice,
                          final_provider, final_voice):
    """Describe the actual synthesis target without assuming an audio body."""
    headers = {
        'X-TTS-Provider': final_provider,
        'X-TTS-Voice': final_voice,
        **_tts_retry_headers(),
    }
    if final_provider != requested_provider or final_voice != requested_voice:
        headers['X-TTS-Requested-Provider'] = requested_provider
        headers['X-TTS-Requested-Voice'] = requested_voice
        headers['X-TTS-Fallback'] = 'true'
    return headers

# ──────────────────────────────────────────────
# File helpers
# ──────────────────────────────────────────────

def _read_json(path, default):
    """Read JSON file, return default on any error."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError) as e:
        if os.path.exists(path):
            log.warning("Failed to read %s: %s", path, e)
        return default


def _write_json(path, data):
    """Write JSON atomically and keep credential-bearing files private."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + '.tmp'
    fd = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, 'O_NOFOLLOW'):
            flags |= os.O_NOFOLLOW
        fd = os.open(tmp, flags, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            fd = None
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        if fd is not None:
            os.close(fd)
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ──────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────

# In-memory config cache with mtime check
_config_cache = {'data': None, 'mtime': None}
_config_cache_lock = threading.Lock()
_config_update_lock = threading.Lock()


@contextlib.contextmanager
def _config_transaction():
    """Serialize config read-modify-write operations across threads/processes."""
    lock_handle = None
    with _config_update_lock:
        try:
            if fcntl is not None:
                lock_path = CONFIG_FILE + '.lock'
                parent = os.path.dirname(lock_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                flags = os.O_RDWR | os.O_CREAT
                if hasattr(os, 'O_NOFOLLOW'):
                    flags |= os.O_NOFOLLOW
                fd = os.open(lock_path, flags, 0o600)
                os.fchmod(fd, 0o600)
                lock_handle = os.fdopen(fd, 'a+')
                fcntl.flock(lock_handle, fcntl.LOCK_EX)
            yield
        finally:
            if lock_handle is not None:
                try:
                    fcntl.flock(lock_handle, fcntl.LOCK_UN)
                finally:
                    lock_handle.close()


def _copy_config(cfg):
    """Deep-copy config so nested voice entries cannot mutate cached state."""
    return copy.deepcopy(cfg)


def load_config():
    """Load config with mtime caching and migrate retired provider settings."""
    try:
        st = os.stat(CONFIG_FILE)
        # Include size and inode: mtime alone has coarse granularity on some
        # filesystems, so two writes in the same tick could go unnoticed.
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        stamp = None
    with _config_cache_lock:
        if _config_cache['data'] is not None and _config_cache['mtime'] == stamp:
            return _copy_config(_config_cache['data'])
    # Cache miss or file changed
    raw = _read_json(CONFIG_FILE, None)
    cfg = raw.copy() if isinstance(raw, dict) else {}
    changed = False
    for key in ('appid', 'access_token', 'cluster', 'doubao_resource_id'):
        if key in cfg:
            cfg.pop(key, None)
            changed = True
    old_voice = cfg.get('default_voice')
    if old_voice in LEGACY_DOUBAO_VOICE_MAP:
        cfg['default_voice'] = LEGACY_DOUBAO_VOICE_MAP[old_voice]
        changed = True
    elif old_voice == 'zh-CN-XiaoxiaoNeural':
        # Older releases initialized this provider-specific field with the
        # generic Edge default. It became the Doubao voice field later, so the
        # old value can never be a usable saved Doubao target.
        cfg['default_voice'] = DOUBAO_DEFAULT_VOICE
        changed = True
    old_fish_voice = cfg.get('fishaudio_voice')
    if old_fish_voice in LEGACY_FISH_AUDIO_VOICE_MAP:
        cfg['fishaudio_voice'] = LEGACY_FISH_AUDIO_VOICE_MAP[old_fish_voice]
        changed = True
    for edge_field in ('edge_voice', 'fallback_voice'):
        old_edge_voice = cfg.get(edge_field)
        if old_edge_voice in LEGACY_EDGE_VOICE_MAP:
            cfg[edge_field] = LEGACY_EDGE_VOICE_MAP[old_edge_voice]
            changed = True
    favorites = cfg.get('voice_favorites')
    if isinstance(favorites, list):
        migrated = [_migrate_legacy_voice_id(voice) for voice in favorites]
        if migrated != favorites:
            cfg['voice_favorites'] = migrated
            changed = True
    if not isinstance(cfg, dict):
        cfg = {}
    for k, v in DEFAULT_CONFIG.items():
        if k not in cfg:
            cfg[k] = copy.deepcopy(v)
    if _migrate_custom_voice_config(cfg):
        changed = True
    if changed and os.path.exists(CONFIG_FILE):
        try:
            _write_json(CONFIG_FILE, cfg)
            st = os.stat(CONFIG_FILE)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError as e:
            log.warning("Failed to persist migrated config: %s", e)
    with _config_cache_lock:
        _config_cache['data'] = cfg
        _config_cache['mtime'] = stamp
    return _copy_config(cfg)


def save_config(config):
    clean = _copy_config(config)
    for key in ('appid', 'access_token', 'cluster', 'doubao_resource_id'):
        clean.pop(key, None)
    old_voice = clean.get('default_voice')
    if old_voice in LEGACY_DOUBAO_VOICE_MAP:
        clean['default_voice'] = LEGACY_DOUBAO_VOICE_MAP[old_voice]
    old_fish_voice = clean.get('fishaudio_voice')
    if old_fish_voice in LEGACY_FISH_AUDIO_VOICE_MAP:
        clean['fishaudio_voice'] = LEGACY_FISH_AUDIO_VOICE_MAP[old_fish_voice]
    for edge_field in ('edge_voice', 'fallback_voice'):
        old_edge_voice = clean.get(edge_field)
        if old_edge_voice in LEGACY_EDGE_VOICE_MAP:
            clean[edge_field] = LEGACY_EDGE_VOICE_MAP[old_edge_voice]
    favorites = clean.get('voice_favorites')
    if isinstance(favorites, list):
        clean['voice_favorites'] = [
            _migrate_legacy_voice_id(voice) for voice in favorites
        ]
    _migrate_custom_voice_config(clean)
    _write_json(CONFIG_FILE, clean)
    # Invalidate cache
    with _config_cache_lock:
        _config_cache['data'] = None
        _config_cache['mtime'] = None


# ──────────────────────────────────────────────
# Stats (file-locked)
# ──────────────────────────────────────────────

_empty_provider_stats = {'total_chars': 0, 'total_requests': 0, 'history': []}
_stats_update_lock = threading.Lock()


@contextlib.contextmanager
def _stats_transaction():
    """Lock a stable path across atomic replacements of the statistics file."""
    with _stats_update_lock:
        handle = None
        try:
            if fcntl is not None:
                lock_path = STATS_FILE + '.lock'
                parent = os.path.dirname(lock_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                flags = os.O_RDWR | os.O_CREAT
                if hasattr(os, 'O_NOFOLLOW'):
                    flags |= os.O_NOFOLLOW
                fd = os.open(lock_path, flags, 0o600)
                handle = os.fdopen(fd, 'a+')
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            if handle is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                finally:
                    handle.close()


def _new_provider_stats():
    """Return a fresh empty stats dict (deep copy to prevent shared references)."""
    return {'total_chars': 0, 'total_requests': 0, 'history': []}


def load_stats():
    # Writers use atomic replacement, so a reader sees either complete version.
    data = _read_json(STATS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    for p in ALL_PROVIDERS:
        if p not in data or not isinstance(data[p], dict):
            data[p] = _new_provider_stats()
        for k in _empty_provider_stats:
            if k not in data[p]:
                data[p][k] = [] if k == 'history' else _empty_provider_stats[k]
    return data


def _apply_stats_update(stats, chars, provider, voice=None):
    # The on-disk file may be corrupt or hold a non-dict at this key
    ps = stats.get(provider)
    if not isinstance(ps, dict):
        ps = _new_provider_stats()
    if not isinstance(ps.get('history'), list):
        ps['history'] = []
    if not isinstance(ps.get('voice_stats'), dict):
        ps.pop('voice_stats', None)
    ps['total_chars'] = ps.get('total_chars', 0) + chars
    ps['total_requests'] = ps.get('total_requests', 0) + 1
    today = datetime.now().strftime('%Y-%m-%d')
    history = ps.get('history', [])
    day_entry = next((d for d in history if d.get('date') == today), None)
    if day_entry:
        day_entry['chars'] = day_entry.get('chars', 0) + chars
        day_entry['requests'] = day_entry.get('requests', 0) + 1
    else:
        history.append({'date': today, 'chars': chars, 'requests': 1})
    ps['history'] = history[-30:]
    # Per-voice stats (top 20 voices)
    if voice:
        voice_stats = ps.get('voice_stats', {})
        vs = voice_stats.get(voice, {'chars': 0, 'requests': 0})
        vs['chars'] = vs.get('chars', 0) + chars
        vs['requests'] = vs.get('requests', 0) + 1
        voice_stats[voice] = vs
        # Keep only top 20 voices by request count
        if len(voice_stats) > 20:
            sorted_vs = sorted(voice_stats.items(), key=lambda x: x[1].get('requests', 0), reverse=True)
            voice_stats = dict(sorted_vs[:20])
        ps['voice_stats'] = voice_stats
    stats[provider] = ps
    return stats


# Path errors that will never resolve by themselves: a wrong owner, a read-only
# mount, a typo'd directory. Distinct from transient IO, which is worth retrying.
_STATS_FATAL_ERRORS = (PermissionError, FileNotFoundError, NotADirectoryError,
                       IsADirectoryError)


def _update_stats_with_retry(chars, provider, voice=None, retries=3, delay=0.1):
    for attempt in range(1, retries + 1):
        try:
            with _stats_transaction():
                stats = load_stats()
                _write_json(STATS_FILE, _apply_stats_update(stats, chars, provider, voice=voice))
            return
        except _STATS_FATAL_ERRORS:
            raise           # retrying an unfixable path problem just adds latency
        except OSError as e:
            if e.errno == errno.EROFS or attempt == retries:
                raise
            log.warning("Stats update retry %d/%d after error: %s", attempt, retries, e)
            time.sleep(delay * attempt)


# Set once if STATS_FILE turns out to be unwritable. Without this latch a
# read-only or wrong-owner stats path logged an ERROR and burned three sleeping
# retries on *every* request -- for a condition only an operator can fix.
# Synthesis itself does not depend on stats, so we degrade to the in-memory
# counters (/metrics stays correct) and say so exactly once.
_stats_readonly = False


def update_stats(chars, provider, voice=None):
    global _stats_readonly
    if not provider:
        return
    with _metrics_lock:
        _metrics['chars_total'] += chars
    if _stats_readonly:
        return
    try:
        _update_stats_with_retry(chars, provider, voice=voice)
    except OSError as e:
        if isinstance(e, _STATS_FATAL_ERRORS) or e.errno == errno.EROFS:
            _stats_readonly = True
            log.error("Stats path unusable (%s); persistence disabled for this "
                      "process. Set STATS_FILE to a writable path or fix ownership. "
                      "In-memory counters and /metrics are unaffected.", e)
        else:
            log.error("Failed to update stats: %s", e)
    except Exception as e:
        log.error("Failed to update stats: %s", e)


# ──────────────────────────────────────────────
# Retry helper
# ──────────────────────────────────────────────

def _retry_delay_seconds(base_delay_ms, retry_number):
    """Return capped exponential backoff for a one-based retry number."""
    if base_delay_ms <= 0:
        return 0.0
    multiplier = 2 ** max(0, retry_number - 1)
    return min(5000, base_delay_ms * multiplier) / 1000.0


def _retry_after_seconds(response):
    """Parse an HTTP Retry-After value, capped to avoid tying up a worker."""
    headers = getattr(response, 'headers', None) if response is not None else None
    raw = headers.get('Retry-After') if headers else None
    if raw is None:
        return None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(str(raw).strip())
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return min(60.0, max(0.0, seconds))


def _retry_wait_seconds(base_delay_ms, retry_number, retry_after=None):
    """Combine local exponential backoff with an upstream retry hint."""
    local_delay = _retry_delay_seconds(base_delay_ms, retry_number)
    if retry_after is None:
        return local_delay
    return max(local_delay, min(60.0, max(0.0, retry_after)))


def _retry(func, retries=None, delay=None, provider='provider', config=None):
    policy = _fallback_policy(config)
    if retries is None or delay is None:
        if retries is None:
            retries = policy['retry_count'] + 1
    base_delay_ms = (policy['retry_delay_ms'] if delay is None
                     else max(0, float(delay) * 1000.0))
    for attempt in range(1, retries + 1):
        try:
            return func()
        except requests.RequestException as e:
            status_code = getattr(getattr(e, 'response', None), 'status_code', None)
            retryable = (
                isinstance(e, (
                    requests.ConnectionError,
                    requests.Timeout,
                    requests.exceptions.ChunkedEncodingError,
                    requests.exceptions.ContentDecodingError,
                ))
                or (isinstance(e, requests.HTTPError)
                    and status_code is not None
                    and _is_retryable_http_status(status_code))
            )
            failed_response = getattr(e, 'response', None)
            retry_after = _retry_after_seconds(failed_response)
            close = getattr(failed_response, 'close', None)
            if close:
                close()
            if not retryable or attempt == retries:
                raise
            _record_provider_retry(provider)
            log.warning("Request failed; retrying provider=%s attempt=%d/%d: %s",
                        provider, attempt + 1, retries, e)
            sleep_seconds = _retry_wait_seconds(
                base_delay_ms, attempt, retry_after=retry_after)
            if sleep_seconds:
                time.sleep(sleep_seconds)


def _record_provider_retry(provider='doubao'):
    """Record one upstream retry for metrics and the current HTTP response."""
    with _metrics_lock:
        _metrics['provider_retries_total'] += 1
    if has_request_context():
        request._tts_retry_count = getattr(request, '_tts_retry_count', 0) + 1
    log.info("TTS provider retry: provider=%s retry_count=%s",
             provider,
             getattr(request, '_tts_retry_count', '?') if has_request_context() else '?')


def _record_fallback(success=False):
    """Record a fallback attempt and, when applicable, a successful handoff."""
    with _metrics_lock:
        _metrics['fallback_attempts_total'] += 1
        if success:
            _metrics['fallback_success_total'] += 1


# ──────────────────────────────────────────────
# TTS Providers
# ──────────────────────────────────────────────

DOUBAO_TTS_URL = 'https://openspeech.bytedance.com/api/v3/tts/unidirectional'
DOUBAO_V3_TTS_URL = 'https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice_id}/streaming'


_RETRYABLE_TRANSPORT_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)


def _is_retryable_http_status(status_code):
    """Return whether an HTTP response normally represents a transient error."""
    return status_code in (408, 425, 429) or 500 <= status_code < 600


class ProviderStreamError(RuntimeError):
    """Raised when an upstream streaming TTS response cannot be completed.

    ``retryable`` deliberately describes the upstream failure, not whether the
    current request is allowed to retry it. The caller still enforces its own
    retry budget and the streaming first-byte boundary.
    """

    def __init__(self, message, *, retryable=False, status_code=None,
                 provider_code=None, retry_after=None):
        super().__init__(message)
        self.retryable = bool(retryable)
        self.status_code = status_code
        self.status = status_code
        self.provider_code = provider_code
        self.retry_after = retry_after


def stream_doubao(text, voice, speech_rate=0, section_id=None, config=None,
                  style=None, volume='+0%'):
    """Yield MP3 using the API matching the selected Doubao voice generation."""
    config = load_config() if config is None else config
    if _doubao_model_for_voice(voice, config) == DOUBAO_V3_MODEL:
        yield from stream_doubao_v3(
            text, voice, speech_rate=speech_rate, section_id=section_id,
            config=config, style=style, volume=volume)
        return
    api_key = config.get('doubao_api_key', '')
    if not api_key:
        raise ProviderStreamError("未配置火山引擎 API Key", retryable=False)
    request_id = str(uuid.uuid4())
    headers = {
        "Content-Type": "application/json",
        "Connection": "keep-alive",
        "X-Api-Key": api_key,
        "X-Api-Resource-Id": DOUBAO_RESOURCE_ID,
        "X-Api-Request-Id": request_id,
    }
    req_params = {
        "text": text,
        "speaker": voice,
        "audio_params": {
            "format": "mp3",
            "sample_rate": 24000,
            "speech_rate": int(max(-50, min(100, round(speech_rate)))),
        },
    }
    if section_id:
        req_params["section_id"] = section_id
    payload = {
        "req_params": req_params,
    }
    resp = None
    logid = ''
    received_audio = False
    completed = False
    try:
        resp = _http_session.post(
            DOUBAO_TTS_URL,
            headers=headers,
            json=payload,
            stream=True,
            timeout=(min(REQUEST_TIMEOUT, 10), REQUEST_TIMEOUT),
        )
        logid = resp.headers.get('X-Tt-Logid', '')
        if resp.status_code < 200 or resp.status_code >= 300:
            detail = (resp.text or '').strip()[:500]
            suffix = f" logid={logid}" if logid else ''
            raise ProviderStreamError(
                f"火山引擎 HTTP {resp.status_code}: "
                f"{detail or getattr(resp, 'reason', 'Unknown')}{suffix}",
                retryable=_is_retryable_http_status(resp.status_code),
                status_code=resp.status_code,
                retry_after=_retry_after_seconds(resp),
            )
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            if isinstance(raw_line, bytes):
                raw_line = raw_line.decode('utf-8')
            try:
                event = json.loads(raw_line)
            except (TypeError, ValueError) as e:
                raise ProviderStreamError(f"火山引擎返回了无效 JSON: {e}") from e
            try:
                code = int(event.get('code', 0))
            except (TypeError, ValueError) as e:
                raise ProviderStreamError("火山引擎返回了无效状态码") from e
            if code == 20000000:
                completed = True
                break
            if code != 0:
                message = event.get('message', 'Unknown error')
                suffix = f" logid={logid}" if logid else ''
                raise ProviderStreamError(
                    f"火山引擎 API 错误 {code}: {message}{suffix}",
                    retryable=False,
                    provider_code=code,
                )
            encoded = event.get('data')
            if not encoded:
                continue
            try:
                audio_chunk = base64.b64decode(encoded, validate=True)
            except Exception as e:
                raise ProviderStreamError(f"火山引擎返回了无效音频数据: {e}") from e
            if audio_chunk:
                received_audio = True
                yield audio_chunk
        if not completed:
            suffix = f" logid={logid}" if logid else ''
            raise ProviderStreamError(
                f"火山引擎流式响应未正常结束{suffix}", retryable=True)
        if not received_audio:
            suffix = f" logid={logid}" if logid else ''
            raise ProviderStreamError(f"火山引擎返回空音频{suffix}", retryable=True)
    except Exception as e:
        if isinstance(e, ProviderStreamError):
            raise
        suffix = f" logid={logid}" if logid else ''
        raise ProviderStreamError(
            f"火山引擎请求失败: {e}{suffix}",
            retryable=isinstance(e, _RETRYABLE_TRANSPORT_ERRORS),
        ) from e
    finally:
        if resp is not None:
            resp.close()


def _doubao_v3_error(event, *, status_code=None, detail='', request_id='',
                     retry_after=None):
    """Keep the documented error code and request ID in diagnostics."""
    error = event.get('error', {}) if isinstance(event, dict) else {}
    if not isinstance(error, dict):
        error = {}
    code = error.get('code')
    error_type = error.get('type')
    message = str(error.get('message') or detail or 'Unknown error')[:500]
    request_id = error.get('request_id') or request_id
    suffix = f' request_id={request_id}' if request_id else ''
    if error.get('param'):
        suffix = f" param={error['param']}{suffix}"
    label = f'HTTP {status_code}' if status_code is not None else 'API'
    if code:
        label += f' {code}'
    return ProviderStreamError(
        f'火山引擎 TTS 3.0 {label}: {message}{suffix}',
        retryable=(
            _is_retryable_http_status(status_code) if status_code is not None
            else error_type in ('rate_limit_error', 'internal_error')
            or code in ('rate_limit_exceeded', 'concurrent_limit_exceeded', 'internal_error')
        ),
        status_code=status_code, provider_code=code, retry_after=retry_after,
    )


def stream_doubao_v3(text, voice, speech_rate=0, section_id=None, config=None,
                     style=None, volume='+0%'):
    """Decode Seed TTS 3.0 JSONL events into ordered MP3 audio chunks."""
    config = load_config() if config is None else config
    api_key = config.get('doubao_api_key', '')
    if not api_key:
        raise ProviderStreamError('未配置火山引擎 API Key')
    if len(text) > DOUBAO_V3_TEXT_LIMIT:
        raise ProviderStreamError('火山引擎 TTS 3.0 单次文本不能超过 10000 字符')
    settings = {'speed': max(0.5, min(2.0, 1.0 + speech_rate / 100))}
    if volume not in (None, ''):
        match = re.fullmatch(r'([+-]?\d+(?:\.\d+)?)%', str(volume).strip())
        if match is None:
            raise ProviderStreamError('火山引擎 TTS 3.0 音量须使用百分比，例如 +20%')
        settings['volume'] = max(0.5, min(2.0, 1.0 + float(match[1]) / 100))
    if style:
        settings['instructions'] = [style]
    # Our pitch field is in Hz; the 3.0 API expects a relative integer in
    # [-12, 12]. Keep the native default, rather than misinterpreting Hz.
    payload = {
        'text': text,
        'model_id': DOUBAO_V3_MODEL,
        'language_code': 'auto',
        'output_format': {'format': 'mp3', 'sample_rate': 24000, 'bit_rate': 64000},
        'voice_settings': settings,
    }
    if section_id:
        payload['session_id'] = section_id
    request_id = str(uuid.uuid4())
    headers = {
        'Content-Type': 'application/json',
        'X-Api-Key': api_key,
        'X-Request-Id': request_id,
    }
    response = None
    received_audio = False
    completed = False
    try:
        response = _http_session.post(
            DOUBAO_V3_TTS_URL.format(voice_id=quote(voice, safe='')),
            # Never forward our custom credential header to a redirect target.
            headers=headers, json=payload, stream=True, allow_redirects=False,
            timeout=(min(REQUEST_TIMEOUT, 10), REQUEST_TIMEOUT),
        )
        request_id = response.headers.get('X-Request-Id', request_id)
        if not 200 <= response.status_code < 300:
            detail = (response.text or '').strip()
            try:
                event = json.loads(detail)
            except (TypeError, ValueError):
                event = None
            raise _doubao_v3_error(
                event, status_code=response.status_code,
                detail=detail or getattr(response, 'reason', 'Unknown'),
                request_id=request_id, retry_after=_retry_after_seconds(response),
            )
        # requests buffers partial lines across network chunks and splits chunks
        # containing several events. Decode UTF-8 after those lines are complete.
        for raw_line in response.iter_lines(decode_unicode=False):
            if not raw_line or not raw_line.strip():
                continue
            try:
                if isinstance(raw_line, bytes):
                    raw_line = raw_line.decode('utf-8')
                event = json.loads(raw_line)
            except (TypeError, ValueError) as e:
                raise ProviderStreamError(f'火山引擎 TTS 3.0 返回了无效 JSON: {e}') from e
            if not isinstance(event, dict):
                raise ProviderStreamError('火山引擎 TTS 3.0 返回了无效事件')
            kind = event.get('event')
            if kind == 'error':
                raise _doubao_v3_error(event, request_id=request_id)
            if kind == 'final':
                if (event.get('reason') != 'TTS_STREAM_FINAL_REASON_CLOSED'
                        or event.get('is_final', True) is not True):
                    raise ProviderStreamError(
                        f"火山引擎 TTS 3.0 流式响应未正常结束: {event.get('reason')}",
                        retryable=True,
                    )
                completed = True
                break
            if kind in ('ready', 'alignment'):
                continue
            if kind != 'audio':
                raise ProviderStreamError(f'火山引擎 TTS 3.0 返回了未知事件: {kind}')
            encoded = event.get('audio')
            if not isinstance(encoded, str):
                raise ProviderStreamError('火山引擎 TTS 3.0 返回了无效音频数据')
            try:
                audio = base64.b64decode(encoded, validate=True)
            except (TypeError, ValueError) as e:
                raise ProviderStreamError(f'火山引擎 TTS 3.0 返回了无效音频数据: {e}') from e
            if audio:
                received_audio = True
                yield audio
        if not completed:
            raise ProviderStreamError(
                f'火山引擎 TTS 3.0 流式响应未正常结束 request_id={request_id}',
                retryable=True,
            )
        if not received_audio:
            raise ProviderStreamError(
                f'火山引擎 TTS 3.0 返回空音频 request_id={request_id}', retryable=True)
    except ProviderStreamError:
        raise
    except Exception as e:
        raise ProviderStreamError(
            f'火山引擎 TTS 3.0 请求失败: {e} request_id={request_id}',
            retryable=isinstance(e, _RETRYABLE_TRANSPORT_ERRORS),
        ) from e
    finally:
        if response is not None:
            response.close()


def _provider_attempts(provider, config, operation):
    """Retry a buffered operation, or just opening a stream, never its live body."""
    policy = _fallback_policy(config)
    attempts = policy['retry_count'] + 1
    for attempt in range(attempts):
        try:
            return operation()
        except ProviderStreamError as e:
            if (not e.retryable) or attempt >= attempts - 1:
                raise
            _record_provider_retry(provider)
            log.warning(
                "Retrying %s synthesis: attempt=%d/%d status=%s code=%s error=%s",
                provider, attempt + 2, attempts, e.status_code, e.provider_code, e,
            )
            sleep_seconds = _retry_wait_seconds(
                policy['retry_delay_ms'], attempt + 1,
                retry_after=e.retry_after)
            if sleep_seconds:
                time.sleep(sleep_seconds)


def _stream_doubao_text(text, voice, speech_rate, config, style, volume):
    """Associate consecutive parts of one utterance, never independent requests."""
    section_id = str(uuid.uuid4())
    v3 = _doubao_model_for_voice(voice, config) == DOUBAO_V3_MODEL
    limit = min(CHUNK_SIZE, DOUBAO_V3_TEXT_LIMIT) if v3 else CHUNK_SIZE
    for part in _split_text_chunks(text, limit):
        if part.strip():
            yield from stream_doubao(part, voice, speech_rate=speech_rate,
                                     section_id=section_id, config=config,
                                     style=style, volume=volume)


def synthesize_doubao(text, voice, speech_rate=0, config=None, style=None, volume='+0%'):
    """Collect the streaming Volcengine response for non-streaming callers."""
    config = load_config() if config is None else config
    try:
        # Retry the entire buffered utterance with a new session, not a failed
        # part in the same session: the upstream may already have accepted it.
        return _provider_attempts('doubao', config, lambda: b''.join(
            _stream_doubao_text(text, voice, speech_rate, config, style, volume))), None
    except ProviderStreamError as e:
        return None, str(e)


def _tencent_sign(secret_key, date, service, string_to_sign):
    def h256(key, msg):
        return hmac.new(key, msg.encode('utf-8'), hashlib.sha256).digest()
    sd = h256(('TC3' + secret_key).encode('utf-8'), date)
    ss = h256(sd, service)
    si = h256(ss, 'tc3_request')
    return hmac.new(si, string_to_sign.encode('utf-8'), hashlib.sha256).hexdigest()


def synthesize_tencent(text, voice, speed=0, config=None):
    config = load_config() if config is None else config
    sid, skey = config.get('tencent_secret_id', ''), config.get('tencent_secret_key', '')
    if not sid or not skey:
        return None, "未配置腾讯云SecretId或SecretKey"
    if not voice.isdigit():
        return None, f"腾讯云VoiceType必须为数字，当前值: {voice}"
    svc, host, act, ver = 'tts', 'tts.tencentcloudapi.com', 'TextToVoice', '2019-08-23'
    region, algo = config.get('tencent_region', 'ap-guangzhou'), 'TC3-HMAC-SHA256'
    ts = int(time.time())
    date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d')
    payload = json.dumps({"Text": text, "SessionId": str(uuid.uuid4()),
                         "VoiceType": int(voice), "Codec": "mp3",
                         "SampleRate": 16000, "Speed": speed})
    ct = 'application/json; charset=utf-8'
    ch = f'content-type:{ct}\nhost:{host}\nx-tc-action:{act.lower()}\n'
    sh = 'content-type;host;x-tc-action'
    hp = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    cr = f'POST\n/\n\n{ch}\n{sh}\n{hp}'
    cs = f'{date}/{svc}/tc3_request'
    hc = hashlib.sha256(cr.encode('utf-8')).hexdigest()
    sts = f'{algo}\n{ts}\n{cs}\n{hc}'
    sig = _tencent_sign(skey, date, svc, sts)
    auth = f'{algo} Credential={sid}/{cs}, SignedHeaders={sh}, Signature={sig}'
    hdrs = {'Authorization': auth, 'Content-Type': ct, 'Host': host,
            'X-TC-Action': act, 'X-TC-Timestamp': str(ts),
            'X-TC-Version': ver, 'X-TC-Region': region}
    def _do():
        resp = _http_session.post(f'https://{host}', headers=hdrs, data=payload, timeout=(min(REQUEST_TIMEOUT, 10), REQUEST_TIMEOUT))
        status_code = getattr(resp, 'status_code', 200)
        if _is_retryable_http_status(status_code):
            raise requests.HTTPError(
                f'Tencent HTTP {status_code}', response=resp)
        result = resp.json()
        if 'Response' in result and 'Audio' in result['Response']:
            return base64.b64decode(result['Response']['Audio']), None
        err = result.get('Response', {}).get('Error', {})
        return None, f"腾讯云错误: {err.get('Message', str(result))}"
    try:
        return _retry(_do, provider='tencent', config=config)
    except Exception as e:
        return None, str(e)


_EDGE_MIN_VERSION = '7.3.1'
_EDGE_PCT_RE = re.compile(r'^([+-]?)(\d+)%$')
_EDGE_HZ_RE = re.compile(r'^([+-]?)(\d+)hz$', re.IGNORECASE)


def _edge_supports_v2_gec():
    """Return whether the installed edge-tts supports Microsoft's Sec-MS-GEC v2."""
    constants = getattr(edge_tts, 'constants', None)
    gec_version = getattr(constants, 'SEC_MS_GEC_VERSION', '')
    return isinstance(gec_version, str) and gec_version.startswith('2-')


def _edge_package_version():
    return getattr(edge_tts, '__version__', 'unknown')


if not _edge_supports_v2_gec():
    log.warning(
        "Installed edge-tts (%s) does not support Sec-MS-GEC v2; Edge TTS "
        "synthesis will fail with HTTP 403 until upgraded to edge-tts>=%s",
        _edge_package_version(),
        _EDGE_MIN_VERSION,
    )


def _normalize_edge_volume(volume):
    """Normalize volume into edge-tts's strict '[+-]N%' format."""
    if volume is None:
        return '+0%'
    raw = str(volume).strip()
    if not raw:
        return '+0%'
    m = _EDGE_PCT_RE.fullmatch(raw)
    if m:
        sign, digits = m.groups()
        return f'{sign or "+"}{digits}%'
    return raw


def _normalize_edge_pitch(pitch):
    """Normalize pitch into edge-tts's strict '[+-]NHz' format."""
    if pitch is None:
        return '+0Hz'
    raw = str(pitch).strip()
    if not raw:
        return '+0Hz'
    m = _EDGE_HZ_RE.fullmatch(raw)
    if m:
        sign, digits = m.groups()
        return f'{sign or "+"}{digits}Hz'
    return raw


def _edge_error_to_stream_error(exc):
    """Classify an Edge TTS failure for retry and user-facing diagnostics."""
    if isinstance(exc, ProviderStreamError):
        return exc
    if isinstance(exc, TimeoutError):
        return ProviderStreamError(
            f'Edge TTS timed out after {REQUEST_TIMEOUT}s',
            retryable=False,
        )

    edge_exc = getattr(edge_tts, 'exceptions', None)
    retryable_edge_types = tuple(
        cls for cls in (
            getattr(edge_exc, 'NoAudioReceived', None),
            getattr(edge_exc, 'WebSocketError', None),
            getattr(edge_exc, 'UnexpectedResponse', None),
            getattr(edge_exc, 'UnknownResponse', None),
        )
        if isinstance(cls, type)
    )
    if retryable_edge_types and isinstance(exc, retryable_edge_types):
        return ProviderStreamError(str(exc) or exc.__class__.__name__, retryable=True)

    status_code = getattr(exc, 'status', None)
    if not isinstance(status_code, int):
        status_code = None
    retry_after = _retry_after_seconds(exc)

    if status_code == 403 and not _edge_supports_v2_gec():
        return ProviderStreamError(
            f'Edge TTS 握手被拒绝 (403)：当前 edge-tts 版本过旧 ({_edge_package_version()})，'
            f'请升级到 edge-tts>={_EDGE_MIN_VERSION}',
            retryable=False,
            status_code=403,
        )

    if aiohttp is not None and isinstance(exc, aiohttp.ClientResponseError):
        return ProviderStreamError(
            str(exc) or f'Edge TTS HTTP {status_code}',
            retryable=status_code is not None and _is_retryable_http_status(status_code),
            status_code=status_code,
            retry_after=retry_after,
        )

    if (aiohttp is not None and isinstance(exc, aiohttp.ClientError)) or isinstance(exc, OSError):
        return ProviderStreamError(str(exc) or exc.__class__.__name__, retryable=True)

    return ProviderStreamError(
        str(exc) or exc.__class__.__name__,
        retryable=False,
        status_code=status_code,
        retry_after=retry_after,
    )


def _edge_communicate(text, voice, rate='+0%', style=None, volume='+0%', pitch='+0Hz'):
    """Build an edge_tts.Communicate for the given prosody settings."""
    voice = LEGACY_EDGE_VOICE_MAP.get(voice, voice)
    if ALLOW_SSML and text.strip().startswith('<speak'):
        # SSML carries its own prosody; passing rate/volume/pitch too is rejected
        return edge_tts.Communicate(text, voice)
    kwargs = {'rate': rate}
    # edge-tts exposes numeric prosody controls but no free-form ``style``
    # argument. Keep style in our internal call signature for compatibility
    # with existing clients, but never forward an unsupported keyword.
    norm_volume = _normalize_edge_volume(volume)
    norm_pitch = _normalize_edge_pitch(pitch)
    if norm_volume != '+0%':
        kwargs['volume'] = norm_volume
    if norm_pitch != '+0Hz':
        kwargs['pitch'] = norm_pitch
    return edge_tts.Communicate(text, voice, **kwargs)


def synthesize_edge(text, voice, rate='+0%', style=None, volume='+0%', pitch='+0Hz', config=None):
    config = load_config() if config is None else config

    def _once():
        async def _synth():
            comm = _edge_communicate(text, voice, rate, style, volume, pitch)
            buf = io.BytesIO()
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    buf.write(chunk["data"])
            return buf.getvalue()

        async def _timed_synth():
            return await asyncio.wait_for(_synth(), timeout=REQUEST_TIMEOUT)

        try:
            try:
                asyncio.get_running_loop()
                loop_running = True
            except RuntimeError:
                loop_running = False
            if loop_running:
                executor = _edge_executor
                if executor is None:
                    raise ProviderStreamError('Edge TTS executor is shut down', retryable=False)
                # The coroutine is created inside the branch that consumes it, so it
                # is never left un-awaited (which would emit a RuntimeWarning).
                fut = executor.submit(lambda: asyncio.run(_timed_synth()))
                try:
                    data = fut.result(timeout=REQUEST_TIMEOUT + 1)
                except TimeoutError:
                    fut.cancel()
                    raise
            else:
                data = asyncio.run(_timed_synth())
        except Exception as e:
            raise _edge_error_to_stream_error(e) from e
        if not data:
            raise ProviderStreamError('Edge TTS returned empty audio', retryable=True)
        return data

    try:
        return _provider_attempts('edge', config, _once), None
    except ProviderStreamError as e:
        return None, str(e)
    except Exception as e:
        return None, str(e)


_EDGE_VOICES_TTL = int(os.environ.get('EDGE_VOICES_TTL', '3600'))
_edge_live_cache = {'voices': None, 'ts': 0.0}
_edge_live_lock = threading.Lock()


def _edge_live_voices():
    """Return Microsoft's live voice list, cached for EDGE_VOICES_TTL seconds.

    The upstream list is ~320 entries and changes rarely; fetching it on every
    request added a network round trip to each page load of the admin UI.
    """
    now = time.time()
    with _edge_live_lock:
        if (_edge_live_cache['voices'] is not None
                and now - _edge_live_cache['ts'] < _EDGE_VOICES_TTL):
            return _edge_live_cache['voices']

    async def _fetch():
        return await asyncio.wait_for(edge_tts.list_voices(), timeout=REQUEST_TIMEOUT)

    try:
        asyncio.get_running_loop()
        loop_running = True
    except RuntimeError:
        loop_running = False
    if loop_running:
        executor = _edge_executor
        if executor is None:
            raise RuntimeError('Edge TTS executor is shut down')
        fut = executor.submit(lambda: asyncio.run(_fetch()))
        voices = fut.result(timeout=REQUEST_TIMEOUT + 1)
    else:
        voices = asyncio.run(_fetch())
    with _edge_live_lock:
        _edge_live_cache['voices'] = voices
        _edge_live_cache['ts'] = now
    return voices


def _edge_stream_iter(text, voice, rate='+0%', style=None, volume='+0%', pitch='+0Hz'):
    """Yield Edge TTS audio chunks as they arrive, without buffering the whole clip.

    edge-tts is async and Flask handlers are sync, so the async generator is
    drained one chunk at a time on a dedicated event loop owned by this
    iterator. Previously the 'streaming' path ran the coroutine to completion
    into a list first, so nothing was sent until synthesis had fully finished.
    """
    loop = asyncio.new_event_loop()
    agen = None
    try:
        comm = _edge_communicate(text, voice, rate, style, volume, pitch)
        agen = comm.stream()
        while True:
            try:
                chunk = loop.run_until_complete(
                    asyncio.wait_for(agen.__anext__(), timeout=REQUEST_TIMEOUT))
            except StopAsyncIteration:
                break
            if chunk.get('type') == 'audio' and chunk.get('data'):
                yield chunk['data']
    except Exception as e:
        raise _edge_error_to_stream_error(e) from e
    finally:
        try:
            if agen is not None:
                try:
                    loop.run_until_complete(asyncio.wait_for(agen.aclose(), timeout=5))
                except Exception:
                    pass
            try:
                loop.run_until_complete(asyncio.wait_for(loop.shutdown_asyncgens(), timeout=5))
            except Exception:
                pass
        finally:
            loop.close()


def stream_fishaudio(text, voice, config=None):
    """The Fish /v1/tts response is a chunked binary MP3, not a JSON document."""
    config = load_config() if config is None else config
    api_key = config.get('fishaudio_api_key', '')
    if not api_key:
        raise ProviderStreamError("未配置Fish Audio API Key")
    voice = LEGACY_FISH_AUDIO_VOICE_MAP.get(voice, voice)
    ref_id = None
    if voice == 'custom':
        raw_ref_id = config.get('fishaudio_reference_id', '')
        ref_id = raw_ref_id.strip() if isinstance(raw_ref_id, str) else ''
        if not ref_id:
            raise ProviderStreamError("自定义 Fish Audio 音色需要 Reference ID")
    elif voice != FISH_AUDIO_DEFAULT_VOICE:
        if not _is_valid_provider_voice('fishaudio', voice, config):
            raise ProviderStreamError(f"不支持的 Fish Audio 音色: {voice}")
        ref_id = voice
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    payload = {
        "text": text,
        "format": "mp3",
        "latency": "balanced",
    }
    # The API selects its default voice only when reference_id is omitted.
    if ref_id:
        payload["reference_id"] = ref_id
    try:
        with _http_session.post(
            "https://api.fish.audio/v1/tts",
            headers=headers, json=payload, stream=True,
            timeout=(min(REQUEST_TIMEOUT, 10), REQUEST_TIMEOUT),
        ) as resp:
            if resp.status_code != 200:
                detail = next(resp.iter_content(chunk_size=512), b'').decode('utf-8', 'replace')
                raise ProviderStreamError(
                    f"Fish Audio API错误 ({resp.status_code}): {detail[:200]}",
                    status_code=resp.status_code,
                    retryable=_is_retryable_http_status(resp.status_code),
                    retry_after=_retry_after_seconds(resp))
            content_type = resp.headers.get('Content-Type', '').lower()
            if 'json' in content_type or content_type.startswith('text/'):
                raise ProviderStreamError("Fish Audio 未返回 MP3 音频")
            received_audio = False
            for chunk in resp.iter_content(chunk_size=4096):
                if chunk:
                    received_audio = True
                    yield chunk
            if not received_audio:
                raise ProviderStreamError("Fish Audio 返回空音频", retryable=True)
    except requests.RequestException as e:
        raise ProviderStreamError(f"Fish Audio 请求失败: {e}",
                                  retryable=isinstance(e, _RETRYABLE_TRANSPORT_ERRORS)) from e


def synthesize_fishaudio(text, voice, config=None):
    config = load_config() if config is None else config
    try:
        return _provider_attempts('fishaudio', config, lambda: b''.join(
            stream_fishaudio(text, voice, config=config))), None
    except ProviderStreamError as e:
        return None, str(e)


def _build_xiaomi_style(speed_ratio):
    """Build style tag for Xiaomi MiMo TTS based on speed ratio."""
    if abs(speed_ratio - 1.0) < 0.05:
        return "<style>语速适中 吐字清晰 节奏稳定</style>"
    if speed_ratio > 1.0:
        if speed_ratio >= 1.8: return "<style>语速很快 节奏紧凑</style>"
        if speed_ratio >= 1.4: return "<style>语速偏快 表达流畅</style>"
        return "<style>语速稍快 自然流畅</style>"
    if speed_ratio <= 0.5: return "<style>语速很慢 咬字清晰</style>"
    if speed_ratio <= 0.8: return "<style>语速偏慢 语气舒缓</style>"
    return "<style>语速稍慢 清晰稳重</style>"


def synthesize_xiaomi(text, voice, speed_ratio=1.0, config=None):
    config = load_config() if config is None else config
    api_key = config.get('xiaomi_api_key', '')
    if not api_key:
        return None, "未配置小米API Key"
    style = _build_xiaomi_style(speed_ratio)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    payload = {
        "model": "mimo-v2-tts",
        "messages": [
            {"role": "user", "content": style + text},
            {"role": "assistant", "content": style + text},
        ],
        "audio": {"format": "mp3", "voice": voice},
    }
    def _do():
        resp = _http_session.post(
            "https://api.xiaomimimo.com/v1/chat/completions",
            headers=headers, json=payload, timeout=(min(REQUEST_TIMEOUT, 10), REQUEST_TIMEOUT))
        resp.raise_for_status()
        result = resp.json()
        choices = result.get('choices', [])
        if choices:
            audio = choices[0].get('message', {}).get('audio', {})
            if 'data' in audio:
                return base64.b64decode(audio['data']), None
        return None, f"小米API返回错误: {resp.text[:200]}"
    try:
        return _retry(_do, provider='xiaomi', config=config)
    except Exception as e:
        return None, str(e)


# ──────────────────────────────────────────────
# Voice routing & dispatch
# ──────────────────────────────────────────────

def resolve_provider(voice):
    """Determine TTS provider from voice ID."""
    if not voice:
        return None
    # Sanitize voice to prevent header injection
    voice = _sanitize_voice(voice)
    if 'Neural' in voice and '-' in voice:
        return 'edge'
    if voice.isdigit() and 1 <= int(voice) <= 999999:
        return 'tencent'
    if voice.startswith(_DOUBAO_VOICE_PREFIXES):
        return 'doubao'
    if voice in ('mimo_default', 'default_zh', 'default_eh') or voice.startswith('mimo_'):
        return 'xiaomi'
    if _FISH_AUDIO_REFERENCE_ID_RE.fullmatch(voice):
        return 'fishaudio'
    if voice.startswith('fish-') or voice == 'custom':
        return 'fishaudio'
    return None


# Speed presets for easy configuration
_SPEED_PRESETS = {
    'very-slow': -30, 'slow': -15, 'normal': 0, 'fast': 20, 'very-fast': 40,
    '很慢': -30, '慢速': -15, '正常': 0, '快速': 20, '很快': 40,
    '0.5x': -50, '0.75x': -25, '1x': 0, '1.25x': 25, '1.5x': 50, '2x': 100,
}

_LEGADO_RATE_RE = re.compile(r'^(\d+(?:\.\d+)?)([-+]\d+(?:\.\d+)?)%$')


def _pct_to_rate(pct):
    """Format a percentage offset as an Edge TTS rate string ('+10%' / '-10%')."""
    n = int(round(pct))
    return f'+{n}%' if n >= 0 else f'{n}%'


def parse_rate(rate_str):
    """Parse rate string to float percentage offset for TTS.

    Legado (开源阅读) speakSpeed format (confirmed from source code):
      speakSpeed = AppConfig.speechRatePlay + 5
      speechRatePlay SeekBar range: 0~20, default 10
      => speakSpeed range: 5~25, normal speed = 15
      URL template: {{String(speakSpeed)}}+0%  => e.g. "15+0%"

    Conversion formula:
      pct = (speakSpeed - 15) / 15 * 100
      e.g. speakSpeed=5  => -67% (slow)
           speakSpeed=15 => 0%   (normal)
           speakSpeed=25 => +67% (fast)

    Other supported formats:
    - '+50%', '-20%'  -> 50.0, -20.0  (direct percentage offset)
    - 'fast', 'slow'  -> preset values
    - '1.5x'          -> 50.0  (speed multiplier, 1.0=normal)
    """
    s = str(rate_str).strip().lower()
    if not s:
        return 0.0
    if s in _SPEED_PRESETS:
        return float(_SPEED_PRESETS[s])
    # Legado speakSpeed format: "<integer>+0%" or "<integer>-0%"
    # speakSpeed is an integer (5~25), normal=15
    legado_m = _LEGADO_RATE_RE.match(s)
    if legado_m:
        speak_speed = float(legado_m.group(1))
        base_offset = float(legado_m.group(2))
        # If speakSpeed looks like a Legado integer speed (1~30 range)
        # convert: (speakSpeed - 15) / 15 * 100 + base_offset
        # Normal speakSpeed=15 => 0%, speakSpeed=5 => -67%, speakSpeed=25 => +67%
        pct = (speak_speed - 15.0) / 15.0 * 100.0 + base_offset
        return max(-90.0, min(200.0, pct))
    # x-suffix multiplier: '1.5x' -> 50%
    if s.endswith('x'):
        try:
            multiplier = float(s[:-1])
            return max(-90.0, min(200.0, (multiplier - 1.0) * 100.0))
        except (ValueError, TypeError):
            pass
    # Direct percentage: '+50%', '-20%', '50'
    try:
        return float(s.replace('%', '').replace('+', '').strip())
    except (ValueError, TypeError):
        return 0.0


# ──────────────────────────────────────────────
# Text normalization tables and patterns.
# These are module-level and pre-compiled: they used to be rebuilt as dict
# literals (and ~40 regexes re-compiled) on every single synthesis request.
# ──────────────────────────────────────────────

_CONTROL_CHARS_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_BLANK_LINES_RE = re.compile(r'\n{3,}')
_HSPACE_RE = re.compile(r'(?<=\S)[ \t]+')
_LEADING_SPACE_RE = re.compile(r'^[ \t]+', re.MULTILINE)

# Common emoji -> Chinese description. Duplicate keys in the original literal
# silently shadowed each other; only the surviving (last) value is kept here.
_EMOJI_MAP = {
    '😊': '，微笑，', '😃': '，大笑，', '😄': '，微笑，', '😁': '，开心，',
    '😆': '，憨笑，', '😂': '，笑哭，', '🤣': '，大笑，',
    '😇': '，天使，', '🙂': '，微笑，', '🙃': '，颠倒，', '😉': '，眨眼，',
    '😌': '，松口气，', '😍': '，喜欢，', '🥰': '，爱慕，', '😘': '，亲亲，',
    '😗': '，亲亲，', '😙': '，亲亲，', '😚': '，亲亲，', '😜': '，调皮，',
    '🤪': '，搞怪，', '😝': '，吐舌，', '🤗': '，抱抱，', '🤭': '，偷笑，',
    '🤫': '，嘘，', '🤔': '，思考，', '🤐': '，闭嘴，', '🤨': '，疑惑，',
    '😐': '，中立，', '😑': '，无语，', '😒': '，不爽，', '🙄': '，白眼，',
    '😬': '，尴尬，', '🤥': '，说谎，', '😔': '，难过，',
    '😪': '，困，', '🤤': '，流口水，', '😴': '，睡觉，', '😷': '，口罩，',
    '🤒': '，生病，', '🤕': '，受伤，', '🤢': '，恶心，', '🤮': '，呕吐，',
    '🤧': '，感冒，', '🥶': '，冷，', '🥴': '，晕，',
    '😵': '，晕，', '🤠': '，牛仔，', '🥳': '，庆祝，',
    '😎': '，酷，', '🤓': '，书呆子，', '🧐': '，好奇，', '😕': '，困惑，',
    '🫤': '，失望，', '😟': '，担心，', '🙁': '，难过，', '☹️': '，难过，',
    '😮': '，惊讶，', '😯': '，惊讶，', '😲': '，震惊，',
    '🥺': '，恳求，', '😦': '，惊讶，', '😧': '，痛苦，', '😨': '，害怕，',
    '😰': '，冷汗，', '😥': '，失望，', '😢': '，哭，', '😭': '，大哭，',
    '😱': '，恐惧，', '😖': '，痛苦，', '😣': '，痛苦，', '😞': '，失望，',
    '😓': '，汗，', '😩': '，累，', '😫': '，累，', '🥱': '，困，',
    '😤': '，生气，', '😡': '，愤怒，', '😠': '，生气，', '🤬': '，骂脏话，',
    '🤯': '，头炸，', '😳': '，害羞，', '🥵': '，脸红发热，',
    '❤️': '，爱心，', '💔': '，心碎，', '💕': '，两颗心，', '💓': '，心跳，',
    '💗': '，爱心，', '💖': '，爱心，', '💘': '，丘比特，', '💝': '，礼物心，',
    '💟': '，爱心，', '❣️': '，爱心，', '💞': '，心心，',
    '👍🏻': '，赞，', '👏🏻': '，鼓掌，',
    '👍': '，赞，', '👎': '，踩，', '👌': '，好的，', '✌️': '，耶，',
    '🤞': '，好运，', '🤟': '，爱你，', '🤘': '，摇滚，', '👊': '，拳头，',
    '✊': '，加油，', '👋': '，再见，', '🤚': '，举手，', '🖐️': '，击掌，',
    '✋': '，停，', '🖖': '，挥手，', '🙌': '，举双手，', '👏': '，鼓掌，',
    '🙏': '，拜托，', '🤝': '，握手，',
}
# One pass instead of ~120 str.replace() calls. Longest key first so the
# skin-tone variants ('👍🏻') win over their base glyph ('👍').
_EMOJI_RE = re.compile('|'.join(re.escape(k) for k in
                                sorted(_EMOJI_MAP, key=len, reverse=True)))

# The map covers ~113 glyphs; there are thousands. Anything unmapped used to
# reach the provider verbatim, where each engine invents its own handling —
# Edge reads some aloud by CLDR name ("grinning face"), others produce a gap.
# Strip the rest instead, along with the invisible modifiers (variation
# selectors, skin-tone modifiers, ZWJ) that would otherwise be left orphaned
# once their base glyph is replaced.
_RESIDUAL_EMOJI_RE = re.compile(
    '['
    '\U0001F000-\U0001FAFF'   # pictographs, symbols, tiles, supplemental
    '\U00002600-\U000027BF'   # misc symbols + dingbats
    '\U00002190-\U000021FF'   # arrows
    '\U00002B00-\U00002BFF'   # misc symbols and arrows
    '\U0001F1E6-\U0001F1FF'   # regional indicators (flags)
    '\U0000FE00-\U0000FE0F'   # variation selectors
    '\U0001F3FB-\U0001F3FF'   # skin-tone modifiers
    '\U0000200D'              # zero-width joiner
    '\U000020E3'              # combining enclosing keycap-ish
    ']')

# An ellipsis carries meaning (trailing off, hesitation) that engines render as
# a pause, so fold the ASCII/CJK spellings onto '…' *before* the collapse below
# would flatten '...' to a single '.' and lose it. '…' is not in the collapse
# class, so it survives from here on.
_ELLIPSIS_RE = re.compile(r'\.{3,}|。{3,}|·{3,}')

# Runs of adjacent CJK/ASCII punctuation collapse to the single strongest mark,
# so an emoji-inserted '，' next to an existing '。' doesn't read as two pauses.
_PUNCT_RUN_RE = re.compile(r'[，。！？、；：,.!?;:]{2,}')
# Strongest first: a terminal stop beats a comma, and '！'/'？' beat '。'.
_PUNCT_RANK = ('！', '?', '？', '!', '。', '.', '；', ';', '：', ':', '、', '，', ',')


def _PUNCT_PRIORITY(run):
    """Return the single most emphatic punctuation mark present in ``run``."""
    for mark in _PUNCT_RANK:
        if mark in run:
            return mark
    return run[0]

_ABBREV_MAP = {
    'Mr.': '先生', 'Mrs.': '女士', 'Dr.': '博士',
    'vs.': '对', 'etc.': '等等', 'e.g.': '例如', 'i.e.': '也就是',
    'PS:': '附注：', 'P.S.': '附注：',
}
_ABBREV_RE = re.compile('|'.join(re.escape(k) for k in
                                 sorted(_ABBREV_MAP, key=len, reverse=True)))

_DATE_RE = re.compile(r'(?<!\d)(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?!\d)')
_TIME_RE = re.compile(r'(?<![\d:])(\d{1,2}):([0-5]\d)(?![\d:])')
_TEMP_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(?:°|℃|℉)([CF])?')
_PCT_RE = re.compile(r'(\d+(?:\.\d+)?)\s*%')
_LONG_NUM_RE = re.compile(r'(?<![\d.])(\d[\d\- ]{3,}\d)(?![\d.])')
_YEAR_RE = re.compile(r'(?<!\d)(\d{4})\s*年')
_CURRENCY_RE = re.compile(
    r'([¥￥$€£₩])\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(日元|美元|欧元|英镑|韩元|元)')
_ORDINAL_RE = re.compile(r'(第)(\d+(?:\.\d+)?)(章|节|页|条|款|部分|讲|集)?')

_CURRENCY_NAMES = {
    '¥': '元', '￥': '元', '元': '元', '$': '美元', '美元': '美元',
    '€': '欧元', '欧元': '欧元', '£': '英镑', '英镑': '英镑',
    '₩': '韩元', '韩元': '韩元', '日元': '日元',
}

_UNIT_MAP = {
    'km': '公里', 'kg': '公斤', 'cm': '厘米', 'mm': '毫米', 'ml': '毫升',
    'GB': 'G字节', 'MB': '兆字节', 'KB': '千字节',
    'min': '分钟', 'h': '小时', 's': '秒', 'm': '米', 'g': '克',
}
# Longest-first alternation in ONE regex, so 'min'/'km'/'kg' can never be
# pre-empted by the shorter 'm'/'k'/'g' the way sequential re.sub calls allowed.
_UNIT_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(' +
                      '|'.join(re.escape(u) for u in
                               sorted(_UNIT_MAP, key=len, reverse=True)) +
                      r')(?![a-zA-Z])')
# Unit tokens that may legitimately follow a long digit run (checked as a
# lookahead string, not a single character).
_NUM_UNIT_SUFFIXES = ('公里', '元', '年', '月', '日', '个', '人', '米', '克',
                      '吨', '秒', '分', '时', '℃', '℉', '°', '%',
                      'km', 'cm', 'mm', 'ml', 'kg', 'GB', 'MB', 'KB',
                      'min', 'g', 's', 'h')

_CURRENCY_SYMBOLS = '¥￥$€£₩'
# Tokens that, when they follow a number, mean a later rule will actually speak
# the digits (units, currency names, percent, temperature, decimal point). Only
# those -- _NUM_UNIT_SUFFIXES is a wider lookahead used to classify long digit
# runs, and includes tails like '人'/'个' that no rule converts, so reusing it
# here would strip the separators and leave bare digits behind.
_NUM_TAIL_TOKENS = (tuple(_UNIT_MAP) + tuple(_CURRENCY_NAMES) +
                    ('.', '%', '°', '℃', '℉'))

# Western thousands separators. Every numeric rule below matches
# `\d+(?:\.\d+)?`, which stops dead at a comma -- '¥1,000' used to normalize to
# '一元,000' ("one yuan, zero zero zero"), i.e. worse than leaving it alone.
# Groups of exactly three digits are an unambiguous enough signal to strip; a
# comma-separated list of 3-digit numbers ('100,200,300') is the rare loser and
# gets read as a single magnitude.
_THOUSANDS_RE = re.compile(r'(?<![\d,.])(\d{1,3}(?:,\d{3})+)(?![\d,])')

_ROMAN_MAP = {
    'Ⅰ': '一', 'Ⅱ': '二', 'Ⅲ': '三', 'Ⅳ': '四', 'Ⅴ': '五',
    'Ⅵ': '六', 'Ⅶ': '七', 'Ⅷ': '八', 'Ⅸ': '九', 'Ⅹ': '十',
    'Ⅺ': '十一', 'Ⅻ': '十二',
    'II': '二', 'III': '三', 'IV': '四', 'VI': '六', 'VII': '七',
    'VIII': '八', 'IX': '九', 'XI': '十一', 'XII': '十二',
}
_ROMAN_FULL_RE = re.compile(r'[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫ]')
# Half-width romans are only converted when at least two characters long.
# Single 'I'/'V'/'X'/'L' are ordinary English words or initials ("I have...",
# "V for victory", "X-ray") and must never be spoken as 一/五/十.
# Hyphens are excluded on both sides so "X-ray"/"II-A" stay intact.
_ROMAN_HALF_RE = re.compile(r'(?<![a-zA-Z0-9-])(?:III|VIII|XII|VII|II|IV|VI|IX|XI)(?![a-zA-Z0-9-])')

_SLANG_MAP = {
    'yyds': '永远的神', 'emo': '情绪低落', 'u1s1': '有一说一',
    'xswl': '笑死我了', 'awsl': '啊我死了', 'dbq': '对不起',
    'pyq': '朋友圈', 'ssfd': '瑟瑟发抖', 'gkd': '搞快点',
    'kdl': '磕到了', 'szd': '是真的', 'dddd': '懂的都懂',
}
# Case-insensitive single pass replaces the previous 24 separate re.sub calls
# (one per upper/lower spelling).
_SLANG_RE = re.compile(r'(?<![a-zA-Z0-9])(' +
                       '|'.join(re.escape(k) for k in
                                sorted(_SLANG_MAP, key=len, reverse=True)) +
                       r')(?![a-zA-Z0-9])', re.IGNORECASE)

_ABBR_MAP = {
    'AI': '人工智能', 'ML': '机器学习', 'DL': '深度学习', 'NLP': '自然语言处理',
    'API': '接口', 'SDK': '开发套件', 'UI': '界面', 'UX': '用户体验',
    'CPU': '处理器', 'GPU': '图形处理器', 'RAM': '内存', 'ROM': '只读存储器',
    'OS': '操作系统', 'PC': '个人电脑', 'APP': '应用', 'URL': '网址',
    'HTTP': '超文本传输协议', 'HTTPS': '安全超文本传输协议',
    'Wi-Fi': '无线网络', 'WiFi': '无线网络', 'WIFI': '无线网络',
    'GPS': '全球定位系统', 'VPN': '虚拟私人网络',
    'ID': '编号', 'IP': '网络地址', 'DNS': '域名系统',
    'CEO': '首席执行官', 'CTO': '首席技术官', 'CFO': '首席财务官',
    'VIP': '贵宾', 'DIY': '自己动手做', 'OK': '好的', 'LOL': '哈哈',
    'PDF': 'PDF文档', 'PPT': '幻灯片', 'ETA': '预计到达时间',
    'P.S.': '附注', 'PS': '附注', 'FAQ': '常见问题', 'FYI': '供参考',
    'ASAP': '尽快', 'TBD': '待定', 'BFF': '最好的朋友',
    'IoT': '物联网', 'IOT': '物联网', 'AR': '增强现实', 'VR': '虚拟现实',
}
# 'HTTPS' must be tried before 'HTTP', 'Wi-Fi' before 'ID', etc.
_ABBR_RE = re.compile(r'(?<![a-zA-Z])(' +
                      '|'.join(re.escape(k) for k in
                               sorted(_ABBR_MAP, key=len, reverse=True)) +
                      r')(?![a-zA-Z])')

# Chinese digit mapping
_CN_DIGITS = '零一二三四五六七八九'
_CN_UNITS = {1: '十', 2: '百', 3: '千', 4: '万', 8: '亿'}


def _clean_text(text):
    """Normalize text: remove control chars, normalize numbers/dates, apply pronunciation dict."""
    # Remove NULL and C0 controls except \t (0x09), \n (0x0a), \r (0x0d)
    text = _CONTROL_CHARS_RE.sub('', text)
    # Replace known emojis with spoken descriptions (single pass), then drop
    # whatever pictographs/modifiers remain rather than shipping them upstream.
    text = _EMOJI_RE.sub(lambda m: _EMOJI_MAP[m.group(0)], text)
    text = _RESIDUAL_EMOJI_RE.sub('', text)
    # Fold '...'/'。。。' to '…' so the collapse below can't reduce a deliberate
    # ellipsis to a single full stop.
    text = _ELLIPSIS_RE.sub('…', text)
    # Emoji substitution inserts '，' around each description, which can abut
    # existing punctuation ('好的😊。' -> '好的，微笑，。'). Collapse those runs.
    text = _PUNCT_RUN_RE.sub(lambda m: _PUNCT_PRIORITY(m.group(0)), text)
    # Collapse multiple blank lines but keep paragraph structure
    text = _BLANK_LINES_RE.sub('\n\n', text)
    # Collapse horizontal whitespace per line
    text = _HSPACE_RE.sub(' ', text)
    text = _LEADING_SPACE_RE.sub('', text)
    text = text.strip()
    # Text normalization for better TTS (configurable)
    if TEXT_NORMALIZE:
        text = _normalize_text(text)
    # Apply custom pronunciation dictionary
    text = _apply_pronunciation_dict(text)
    return text


def _digits_to_chinese(digits):
    """Read a digit string out one digit at a time (years, phone numbers, IDs)."""
    return ''.join(_CN_DIGITS[int(d)] for d in digits if d.isdigit())


def _num_to_chinese(n):
    """Convert an integer or float to Chinese characters."""
    # Handle floating point numbers
    if isinstance(n, float):
        if math.isnan(n) or math.isinf(n):
            return ''
        negative = n < 0
        # Fixed-point formatting: str()/repr() switch to scientific notation for
        # large or tiny values ('1e+21'), which fed 'e'/'+' into _CN_DIGITS.
        s = f'{abs(n):.6f}'.rstrip('0').rstrip('.')
        if '.' in s:
            int_str, dec_str = s.split('.', 1)
            out = _num_to_chinese(int(int_str)) + '点' + _digits_to_chinese(dec_str)
        else:
            out = _num_to_chinese(int(s or '0'))
        return ('负' + out) if negative else out
    n = int(n)
    if n < 0:
        return '负' + _num_to_chinese(-n)
    # Beyond 亿亿 the unit names below stop making sense; read it out digit by
    # digit rather than emitting nonsense like '一亿亿'.
    if n >= 10 ** 16:
        return _digits_to_chinese(str(n))
    if n < 10:
        return _CN_DIGITS[n]
    if n < 100:
        t, r = divmod(n, 10)
        return ('' if t == 1 else _CN_DIGITS[t]) + '十' + (_CN_DIGITS[r] if r else '')
    if n < 1000:
        h, r = divmod(n, 100)
        return _CN_DIGITS[h] + '百' + ('零' + _num_to_chinese(r) if 0 < r < 10 else _num_to_chinese(r) if r else '')
    if n < 10000:
        t, r = divmod(n, 1000)
        return _CN_DIGITS[t] + '千' + ('零' + _num_to_chinese(r) if 0 < r < 100 else _num_to_chinese(r) if r else '')
    if n < 100000000:
        w, r = divmod(n, 10000)
        return _num_to_chinese(w) + '万' + ('零' + _num_to_chinese(r) if 0 < r < 1000 else _num_to_chinese(r) if r else '')
    y, r = divmod(n, 100000000)
    return _num_to_chinese(y) + '亿' + (_num_to_chinese(r) if r else '')


def _safe_float(s):
    """Parse a numeric string, returning None instead of raising."""
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(v) or math.isinf(v)) else v


def _num_str_to_chinese(num_str):
    """Convert a decimal string to Chinese, preserving the written precision."""
    if '.' in num_str:
        int_part, dec_part = num_str.split('.', 1)
        head = _num_to_chinese(int(int_part or '0'))
        dec_part = dec_part.rstrip('0')
        # '1.50' reads as 一点五; '1.0' reads as just 一
        return head + ('点' + _digits_to_chinese(dec_part) if dec_part else '')
    return _num_to_chinese(int(num_str))


def _date_repl(m):
    """2024-01-15 -> 二零二四年1月15日 (year spoken digit by digit)."""
    y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return m.group(0)  # not a date, leave for the number rules
    # The year is converted here rather than left as digits for the later
    # _YEAR_RE pass, which would otherwise re-process this output.
    return f'{_digits_to_chinese(y)}年{_num_to_chinese(mo)}月{_num_to_chinese(d)}日'


def _time_repl(m):
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23:
        return m.group(0)
    return _num_to_chinese(h) + '点' + (_num_to_chinese(mi) + '分' if mi else '')


def _temp_repl(m):
    val = _safe_float(m.group(1))
    if val is None:
        return m.group(0)
    unit = '华氏度' if (m.group(2) == 'F' or '℉' in m.group(0)) else '摄氏度'
    return _num_str_to_chinese(m.group(1)) + unit


def _pct_repl(m):
    if _safe_float(m.group(1)) is None:
        return m.group(0)
    return '百分之' + _num_str_to_chinese(m.group(1))


def _thousands_repl(m):
    """Resolve a comma-grouped number like '1,234' or '1,400,000,000'.

    Grouping is itself a signal: nobody writes a phone number or an ID with
    thousands separators, so these are quantities and must never fall through to
    the digit-by-digit reading in :func:`_long_number_repl`. When a later rule
    owns the digits (a currency symbol before, or a unit/percent/decimal after)
    we only drop the separators and let that rule speak; otherwise we convert
    here, which also takes the number out of _LONG_NUM_RE's reach.
    """
    raw = m.group(1)
    digits = raw.replace(',', '')
    head = m.string[:m.start()].rstrip()
    tail = m.string[m.end():m.end() + 4].lstrip()
    if (head and head[-1] in _CURRENCY_SYMBOLS) or tail.startswith(_NUM_TAIL_TOKENS):
        return digits
    try:
        return _num_to_chinese(int(digits))
    except (ValueError, OverflowError):
        return raw


def _long_number_repl(m):
    """Phone/ID/serial numbers are read digit by digit; quantities as numbers."""
    raw = m.group(1)
    num_str = raw.replace('-', '').replace(' ', '')
    if not num_str.isdigit():
        return raw
    tail = m.string[m.end():m.end() + 4]
    read_digit = False
    if len(num_str) == 11 and num_str.startswith('1'):
        read_digit = True                       # mobile number
    elif 15 <= len(num_str) <= 19:
        read_digit = True                       # ID / bank card
    elif '-' in raw or ' ' in raw:
        read_digit = True                       # grouped digits: an identifier
    elif len(num_str) == 4 and tail.startswith('年'):
        read_digit = True                       # year
    elif len(num_str) >= 5:
        # '12345号' is a serial number; '12345km' is a quantity; bare digits
        # default to being read out one by one.
        read_digit = tail.startswith('号') or not tail.startswith(_NUM_UNIT_SUFFIXES)
    if read_digit:
        return _digits_to_chinese(num_str)
    try:
        return _num_to_chinese(int(num_str))
    except (ValueError, OverflowError):
        return raw


def _year_repl(m):
    return _digits_to_chinese(m.group(1)) + '年'


def _currency_repl(m):
    symbol = m.group(1) or m.group(4)
    amount_str = m.group(2) or m.group(3)
    if _safe_float(amount_str) is None:
        return m.group(0)
    name = _CURRENCY_NAMES.get(symbol)
    if not name:
        return m.group(0)
    return _num_str_to_chinese(amount_str) + name


def _unit_repl(m):
    if _safe_float(m.group(1)) is None:
        return m.group(0)
    return _num_str_to_chinese(m.group(1)) + _UNIT_MAP[m.group(2)]


def _ordinal_repl(m):
    prefix, num, suffix = m.group(1), m.group(2), m.group(3) or ''
    return f'{prefix}{_num_str_to_chinese(num)}{suffix}'


def _normalize_text(text):
    """Normalize numbers, dates, and common patterns for better TTS.

    Rule order matters: each pass must not re-process the output of an earlier
    one. Dates convert their own year (so _YEAR_RE cannot double-convert it),
    and the digit-run rule runs before the plain year rule.
    """
    # Expand common abbreviations (single pass, longest match first)
    text = _ABBREV_RE.sub(lambda m: _ABBREV_MAP[m.group(0)], text)
    # Thousands separators first: every rule below matches `\d+(?:\.\d+)?` and
    # would otherwise stop at the comma, normalizing only the leading group.
    text = _THOUSANDS_RE.sub(_thousands_repl, text)
    # Date: 2024-01-01 or 2024/01/01
    text = _DATE_RE.sub(_date_repl, text)
    # Time: 14:30 -> 十四点三十分
    text = _TIME_RE.sub(_time_repl, text)
    # Temperature: 36.5°C -> 三十六点五摄氏度
    text = _TEMP_RE.sub(_temp_repl, text)
    # Percentage: 50% -> 百分之五十
    text = _PCT_RE.sub(_pct_repl, text)
    # Currency before the digit-run rule, so ¥12345 is money and not a serial number
    text = _CURRENCY_RE.sub(_currency_repl, text)
    # Units before the digit-run rule, for the same reason (12345km)
    text = _UNIT_RE.sub(_unit_repl, text)
    # Ordinals before the digit-run rule (第12345章)
    text = _ORDINAL_RE.sub(_ordinal_repl, text)
    # Long digit runs: phone numbers, IDs, serial numbers
    text = _LONG_NUM_RE.sub(_long_number_repl, text)
    # Remaining 4-digit years: 2024年 -> 二零二四年
    text = _YEAR_RE.sub(_year_repl, text)
    # Roman numerals
    text = _ROMAN_FULL_RE.sub(lambda m: _ROMAN_MAP.get(m.group(0), m.group(0)), text)
    text = _ROMAN_HALF_RE.sub(lambda m: _ROMAN_MAP.get(m.group(0), m.group(0)), text)
    # Internet slang (case-insensitive, single pass)
    text = _SLANG_RE.sub(lambda m: _SLANG_MAP[m.group(1).lower()], text)
    # English abbreviations (single pass, longest match first)
    text = _ABBR_RE.sub(lambda m: _ABBR_MAP[m.group(1)], text)
    return text


_pron_cache = {'src': None, 're': None, 'map': None}
_pron_cache_lock = threading.Lock()


def _pronunciation_pattern(pdict):
    """Compile (and memoize) a longest-match-first pattern for the custom dict.

    Longest-first matters: with {'AI': 'A I', 'AIGC': '...'}, plain sequential
    str.replace() would rewrite the 'AI' inside 'AIGC' first. A single regex
    pass also prevents one replacement's output from being re-substituted by a
    later entry.
    """
    entries = {k: v for k, v in pdict.items()
               if isinstance(k, str) and isinstance(v, str) and k and v}
    if not entries:
        return None, None
    key = tuple(sorted(entries.items()))
    with _pron_cache_lock:
        if _pron_cache['src'] == key:
            return _pron_cache['re'], _pron_cache['map']
    pattern = re.compile('|'.join(re.escape(k) for k in
                                  sorted(entries, key=len, reverse=True)))
    with _pron_cache_lock:
        _pron_cache['src'], _pron_cache['re'], _pron_cache['map'] = key, pattern, entries
    return pattern, entries


def _apply_pronunciation_dict(text):
    """Replace words in text according to custom pronunciation dictionary."""
    pdict = load_config().get('pronunciation_dict')
    if not isinstance(pdict, dict) or not pdict:
        return text
    pattern, entries = _pronunciation_pattern(pdict)
    if pattern is None:
        return text
    return pattern.sub(lambda m: entries[m.group(0)], text)


def dispatch(provider, text, voice, pct, style=None, volume='+0%', pitch='+0Hz', config=None):
    """Route to the correct TTS provider and return (audio_bytes, error, actual_provider, actual_voice).
    When enabled in the persisted fallback policy and a non-edge provider
    fails, synthesize with the configured Edge voice after provider retries.
    OpenAI provider-specific model requests can disable that fallback through
    the request-local ``_tts_allow_fallback`` flag."""
    text = _clean_text(text)
    if not text:
        return None, 'Text is empty after cleaning', None, None

    audio, err = _dispatch_impl(provider, text, voice, pct, style=style, volume=volume,
                               pitch=pitch, config=config)
    if audio:
        return audio, None, provider, voice

    # Send error webhook notification
    _send_webhook('error', {
        'provider': provider,
        'voice': voice,
        'error': str(err),
        'text_length': len(text),
    })

    # Fallback to Edge TTS if enabled and primary provider is not edge.
    policy = _fallback_policy(config)
    allow_fallback = True
    if has_request_context():
        allow_fallback = getattr(request, '_tts_allow_fallback', True)
    if policy['enabled'] and provider != 'edge' and allow_fallback:
        fallback_voice = policy['voice']
        log.warning(
            "Fallback to Edge TTS: provider=%s voice=%s fallback_voice=%s retries=%d error=%s",
            provider, voice, fallback_voice,
            getattr(request, '_tts_retry_count', 0) if has_request_context() else 0,
            err,
        )
        fb_audio, fb_err = _dispatch_impl('edge', text, fallback_voice, pct,
                                          style=style, volume=volume, pitch=pitch)
        _record_fallback(success=bool(fb_audio))
        if fb_audio:
            log.info("Edge fallback succeeded: provider=%s fallback_voice=%s",
                     provider, fallback_voice)
            return fb_audio, None, 'edge', fallback_voice
        log.error("Edge fallback failed: provider=%s primary_error=%s fallback_error=%s",
                  provider, err, fb_err)
        return None, f'Primary: {err}; Fallback(Edge): {fb_err}', None, None
    return None, err, None, None


def _dispatch_impl(provider, text, voice, pct, style=None, volume='+0%', pitch='+0Hz', config=None):
    """Internal dispatch without fallback. Chunks long text and joins the segments."""
    if provider == 'doubao' and config is None:
        config = load_config()
    # Whole-text cache hit short-circuits chunking entirely
    whole_key = _cache_key(provider, text, voice, pct, style, volume, pitch, config=config)
    cached = _cache_get(whole_key)
    with _metrics_lock:
        _metrics['cache_lookups_total'] += 1
        if cached is not None:
            _metrics['cache_hits_total'] += 1
    if cached is not None:
        log.info("Cache hit: provider=%s voice=%s chars=%d", provider, voice, len(text))
        return cached, None

    # 3.0 conditions each part on preceding ones. The client splits the text
    # within one session; don't reuse (or populate) independent chunk caches.
    if (len(text) <= CHUNK_SIZE or
            (provider == 'doubao' and _doubao_model_for_voice(voice, config) == DOUBAO_V3_MODEL)):
        return _dispatch_single(provider, text, voice, pct, style=style,
                                volume=volume, pitch=pitch, use_cache=False, config=config)

    chunks = _split_text_chunks(text)
    log.info("Long text (%d chars) split into %d chunks", len(text), len(chunks))
    segments = []
    for i, chunk in enumerate(chunks):
        audio, err = _dispatch_single(provider, chunk, voice, pct,
                                      style=style, volume=volume, pitch=pitch, config=config)
        if not audio:
            return None, f'Chunk {i+1}/{len(chunks)} failed: {err}'
        segments.append(audio)
    merged = _concat_mp3(segments)
    if not merged:
        return None, 'Audio concatenation produced no data'
    _cache_put(whole_key, merged)
    return merged, None


def _dispatch_single(provider, text, voice, pct, style=None, volume='+0%',
                     pitch='+0Hz', use_cache=True, config=None):
    """Dispatch a single chunk to the correct TTS provider."""
    cache_key = _cache_key(provider, text, voice, pct, style, volume, pitch, config=config)
    if use_cache:
        cached = _cache_get(cache_key)
        with _metrics_lock:
            _metrics['cache_lookups_total'] += 1
            if cached is not None:
                _metrics['cache_hits_total'] += 1
        if cached is not None:
            log.info("Cache hit: provider=%s voice=%s chars=%d", provider, voice, len(text))
            return cached, None
    if provider == 'edge':
        audio, err = synthesize_edge(text, voice, _pct_to_rate(pct), style=style, volume=volume, pitch=pitch)
    elif provider == 'tencent':
        audio, err = synthesize_tencent(text, voice, max(-2, min(6, pct / 50)))
    elif provider == 'doubao':
        audio, err = synthesize_doubao(text, voice, max(-50, min(100, pct)),
                                      style=style, volume=volume, config=config)
    elif provider == 'xiaomi':
        audio, err = synthesize_xiaomi(text, voice, max(0.2, min(3.0, 1.0 + pct / 100)))
    elif provider == 'fishaudio':
        audio, err = synthesize_fishaudio(text, voice)
    else:
        return None, f'Unknown provider: {provider}'
    if audio:
        _cache_put(cache_key, audio)
    return audio, err


def _use_streaming_mp3(provider, text):
    # Even a buffered provider can deliver a long request segment by segment.
    return provider in ('edge', 'doubao', 'fishaudio') or len(text) > CHUNK_SIZE


def _iter_provider_stream(provider, text, voice, pct, style, volume, pitch, config):
    """Yield MP3 in text order. Only the legacy JSON providers need a whole segment."""
    if provider == 'edge':
        # edge-tts already splits at its upstream message limit. Don't introduce
        # a new WebSocket handshake every CHUNK_SIZE characters.
        yield from _edge_stream_iter(
            text, voice, rate=_pct_to_rate(pct), style=style, volume=volume, pitch=pitch)
        return

    if provider == 'doubao':
        yield from _stream_doubao_text(text, voice, max(-50, min(100, pct)),
                                       config, style, volume)
        return

    for part in _split_text_chunks(text):
        if not part.strip():
            continue
        if provider == 'fishaudio':
            yield from stream_fishaudio(part, voice, config=config)
        else:
            audio, error = _dispatch_single(provider, part, voice, pct,
                                           style=style, volume=volume, pitch=pitch)
            if not audio:
                raise ProviderStreamError(error or f'{provider} returned empty audio')
            yield audio


def _open_audio_stream(provider, text, voice, pct, style, volume, pitch, config):
    """Get just the first playable bytes before committing HTTP status and voice."""
    key = _cache_key(provider, text, voice, pct, style, volume, pitch, config=config)
    cached = _cache_get(key)
    with _metrics_lock:
        _metrics['cache_lookups_total'] += 1
        if cached is not None:
            _metrics['cache_hits_total'] += 1
    if cached is not None:
        # Bound individual writes (and base64 delta events) even on a whole-book cache hit.
        blocks = (cached[i:i + 16384] for i in range(0, len(cached), 16384))
        return next(blocks), blocks, None

    def start():
        source = _iter_provider_stream(provider, text, voice, pct, style, volume, pitch, config)
        try:
            first = next(source, None)
            if not first:
                raise ProviderStreamError(f'{provider} returned empty audio')
            return first, source, key
        except BaseException:
            source.close()
            raise

    # Crucially this does not wrap iteration of the returned body. A retry
    # after a successful start could replay audio the client has already heard.
    return _provider_attempts(provider, config, start)


def _mp3_stream_response(provider, text, voice, pct, style=None, volume='+0%',
                         pitch='+0Hz', openai_format=None, config=None):
    chars = len(text)
    clean = _clean_text(text)
    if not clean:
        return _error_response('Text is empty after cleaning', 400)
    config = load_config() if config is None else config
    actual_provider, actual_voice = provider, voice
    try:
        first, source, key = _open_audio_stream(
            provider, clean, voice, pct, style, volume, pitch, config)
    except Exception as primary:
        log.warning("TTS failed before first audio: provider=%s voice=%s error=%s",
                    provider, voice, primary)
        _send_webhook('error', {'provider': provider, 'voice': voice,
                                'error': str(primary), 'text_length': chars})
        policy = _fallback_policy(config)
        allow_fallback = getattr(request, '_tts_allow_fallback', True)
        if provider == 'edge' or not (policy['enabled'] and allow_fallback):
            return _error_response(f'TTS failed: {primary}', 500, 'synthesis_error',
                                   headers=_tts_retry_headers())
        actual_provider, actual_voice = 'edge', policy['voice']
        log.warning("Fallback to Edge before first audio: provider=%s voice=%s error=%s",
                    provider, voice, primary)
        try:
            first, source, key = _open_audio_stream(
                actual_provider, clean, actual_voice, pct, style, volume, pitch, config)
        except Exception as fallback:
            _record_fallback(success=False)
            return _error_response(f'TTS failed: Primary: {primary}; Fallback(Edge): {fallback}',
                                   500, 'synthesis_error', headers=_tts_retry_headers())
        _record_fallback(success=True)

    stream_state = getattr(request, '_tts_stream_state', None)
    sse = openai_format == 'sse'

    def generate():
        # Tee to the cache without delaying delivery or retaining an oversized
        # response. Never publish a partial clip, including on client disconnect.
        budget = AUDIO_CACHE_MAX_MB * 1024 * 1024
        buf = bytearray() if key is not None and AUDIO_CACHE_SIZE > 0 and budget > 0 else None
        sent = 0
        try:
            for chunk in chain((first,), source):
                yield _openai_sse_delta(chunk) if sse else chunk
                sent += len(chunk)
                if buf is not None:
                    if len(buf) + len(chunk) <= budget:
                        buf.extend(chunk)
                    else:
                        buf = None
            if buf:
                _cache_put(key, bytes(buf))
            update_stats(chars, actual_provider, voice=actual_voice)
            log.info("TTS stream OK: provider=%s voice=%s chars=%d size=%d",
                     actual_provider, actual_voice, chars, sent)
            if sse:
                yield _openai_sse_done()
        except Exception as e:
            log.error("TTS stream interrupted: provider=%s voice=%s error=%s",
                      actual_provider, actual_voice, e)
            _mark_stream_failure(stream_state, e)
            _send_webhook('error', {'provider': actual_provider, 'voice': actual_voice,
                                    'error': str(e), 'text_length': chars})
            raise
        finally:
            source.close()

    headers = {
        **_tts_metadata_headers(provider, voice, actual_provider, actual_voice),
        'X-TTS-Chars': str(chars), 'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no',
    }
    if openai_format:
        headers['X-TTS-Format'] = 'mp3'
    response = Response(generate(), mimetype='text/event-stream' if sse else 'audio/mpeg',
                        headers=headers)
    # Closing an unstarted generator doesn't run its finally block.
    response.call_on_close(source.close)
    return response


# ──────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────

@app.route('/health')
@gzipped
def health():
    config = load_config()
    fallback = _fallback_policy(config)
    uptime_sec = time.time() - _metrics.get('_start_time', time.time())
    return jsonify({
        'status': 'ok', 'version': __version__,
        'timestamp': datetime.now().isoformat(),
        'uptime_seconds': int(uptime_sec),
        'python_version': platform.python_version(),
        'providers': ALL_PROVIDERS,
        'active_provider': config.get('provider', 'edge'),
        'cache': _cache_info(),
        'admin_protected': bool(ADMIN_TOKEN),
        'ffmpeg_available': _FFMPEG_AVAILABLE,
        'ssml_enabled': ALLOW_SSML,
        'fallback_enabled': fallback['enabled'],
        'fallback_voice': fallback['voice'],
        'fallback_retry_count': fallback['retry_count'],
        'fallback_retry_delay_ms': fallback['retry_delay_ms'],
        'rate_limit_rpm': RATE_LIMIT_RPM,
        'request_timeout': REQUEST_TIMEOUT,
        'pronunciation_dict_size': len(config.get('pronunciation_dict', {})),
    })


@app.route('/livez')
def livez():
    """Kubernetes liveness probe - lightweight, always returns OK if process is alive."""
    return Response('ok', status=200, mimetype='text/plain')


@app.route('/readyz')
def readyz():
    """Kubernetes readiness probe - checks if the service can handle requests."""
    issues = []
    config = load_config()
    provider = config.get('provider', 'edge')
    # Check basic config sanity
    if provider not in ALL_PROVIDERS:
        issues.append(f'unknown provider: {provider}')
    # Check API keys for non-edge providers
    if provider == 'doubao' and not config.get('doubao_api_key'):
        issues.append('doubao: missing api_key')
    if provider == 'tencent' and not config.get('tencent_secret_id'):
        issues.append('tencent: missing secret_id')
    if provider == 'fishaudio' and not config.get('fishaudio_api_key'):
        issues.append('fishaudio: missing api_key')
    # Check cache directory writable
    try:
        parent = os.path.dirname(CONFIG_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
    except OSError as e:
        issues.append(f'config dir not writable: {e}')
    if issues:
        return Response(
            json.dumps({'ready': False, 'issues': issues}, ensure_ascii=False),
            status=503, mimetype='application/json'
        )
    return Response(
        json.dumps({'ready': True, 'provider': provider}),
        status=200, mimetype='application/json'
    )


@app.route('/metrics')
@gzipped
def metrics():
    """Prometheus-compatible metrics endpoint."""
    with _metrics_lock:
        total = _metrics['requests_total']
        success = _metrics['requests_success']
        failed = _metrics['requests_failed']
        chars = _metrics['chars_total']
        cache_hits = _metrics['cache_hits_total']
        cache_lookups = _metrics['cache_lookups_total']
        provider_retries = _metrics['provider_retries_total']
        fallback_attempts = _metrics['fallback_attempts_total']
        fallback_success = _metrics['fallback_success_total']
        rts = list(_metrics['response_time_ms'])
    # Hits and lookups are both counted per cache probe, so the ratio stays in [0,1].
    # (Dividing per-chunk hits by per-request counts could exceed 1.0.)
    cache_hit_rate = cache_hits / cache_lookups if cache_lookups > 0 else 0.0
    avg_rt = sum(rts) / len(rts) if rts else 0.0
    p50_rt = p95_rt = p99_rt = 0.0
    if rts:
        sorted_rts = sorted(rts)
        n = len(sorted_rts)

        def _pct(q):
            # Nearest-rank percentile; index is clamped so q=1.0 and n=1 are safe
            return sorted_rts[min(n - 1, max(0, int(math.ceil(q * n)) - 1))]

        p50_rt, p95_rt, p99_rt = _pct(0.50), _pct(0.95), _pct(0.99)
    out = [
        '# HELP tts_requests_total Total number of TTS requests',
        '# TYPE tts_requests_total counter',
        f'tts_requests_total {total}',
        '# HELP tts_requests_success Number of successful TTS requests',
        '# TYPE tts_requests_success counter',
        f'tts_requests_success {success}',
        '# HELP tts_requests_failed Number of failed TTS requests',
        '# TYPE tts_requests_failed counter',
        f'tts_requests_failed {failed}',
        '# HELP tts_chars_total Total number of characters synthesized',
        '# TYPE tts_chars_total counter',
        f'tts_chars_total {chars}',
        '# HELP tts_cache_hits_total Total number of cache hits',
        '# TYPE tts_cache_hits_total counter',
        f'tts_cache_hits_total {cache_hits}',
        '# HELP tts_cache_hit_ratio Cache hit ratio (0.0-1.0)',
        '# TYPE tts_cache_hit_ratio gauge',
        f'tts_cache_hit_ratio {cache_hit_rate:.4f}',
        '# HELP tts_provider_retries_total Total upstream provider retries',
        '# TYPE tts_provider_retries_total counter',
        f'tts_provider_retries_total {provider_retries}',
        '# HELP tts_fallback_attempts_total Total Edge fallback attempts',
        '# TYPE tts_fallback_attempts_total counter',
        f'tts_fallback_attempts_total {fallback_attempts}',
        '# HELP tts_fallback_success_total Successful Edge fallbacks',
        '# TYPE tts_fallback_success_total counter',
        f'tts_fallback_success_total {fallback_success}',
        '# HELP tts_response_time_ms_avg Average response time in milliseconds',
        '# TYPE tts_response_time_ms_avg gauge',
        f'tts_response_time_ms_avg {avg_rt:.2f}',
        '# HELP tts_response_time_ms_p50 50th percentile response time in milliseconds',
        '# TYPE tts_response_time_ms_p50 gauge',
        f'tts_response_time_ms_p50 {p50_rt:.2f}',
        '# HELP tts_response_time_ms_p95 95th percentile response time in milliseconds',
        '# TYPE tts_response_time_ms_p95 gauge',
        f'tts_response_time_ms_p95 {p95_rt:.2f}',
        '# HELP tts_response_time_ms_p99 99th percentile response time in milliseconds',
        '# TYPE tts_response_time_ms_p99 gauge',
        f'tts_response_time_ms_p99 {p99_rt:.2f}',
    ]
    return Response('\n'.join(out) + '\n', mimetype='text/plain')


@app.route('/speech/stream/chunked', methods=['POST'])
@app.route('/speech/stream', methods=['POST'])
def speech_stream():
    try:
        # Rate limiting
        client_ip = request.remote_addr or 'unknown'
        if _check_rate_limit(client_ip):
            return Response('Rate limit exceeded', status=429,
                            headers={'Retry-After': '60'})
        # API key check
        key_err = _check_api_key()
        if key_err:
            return key_err

        data = request.get_json(silent=True) or {}
        text = str(data.get('text', '')).strip()
        style = str(data.get('style', '')).strip() or None
        volume = str(data.get('volume', '+0%')).strip()
        pitch = str(data.get('pitch', '+0Hz')).strip()
        if not text:
            return _error_response('Missing text', 400)
        if len(text) > MAX_TEXT_LENGTH:
            return _error_response(f'Text too long (max {MAX_TEXT_LENGTH})', 400)

        voice, provider, target_error = _request_target(data)
        if target_error:
            return _error_response(target_error, 400)

        request._tts_provider = provider
        request._tts_voice = voice
        request._tts_chars = len(text)

        quota_err = _check_daily_quota(client_ip, len(text))
        if quota_err:
            return quota_err

        pct = parse_rate(data.get('rate', '0%'))
        if _use_streaming_mp3(provider, text):
            return _mp3_stream_response(provider, text, voice, pct, style=style,
                                        volume=volume, pitch=pitch)

        audio, error, actual_provider, actual_voice = dispatch(provider, text, voice, pct, style=style, volume=volume, pitch=pitch)

        if audio:
            # Headers report the provider/voice that actually produced the audio,
            # with X-TTS-Requested-Provider preserving what the client asked for.
            final_provider = actual_provider or provider
            final_voice = actual_voice or voice
            update_stats(len(text), final_provider, voice=final_voice)
            log.info("TTS OK: provider=%s voice=%s style=%s chars=%d size=%d",
                     final_provider, final_voice, style, len(text), len(audio))
            return Response(audio, mimetype='audio/mpeg',
                            headers=_tts_headers(audio, provider, voice,
                                                 final_provider, final_voice, len(text)))
        log.warning("TTS failed: provider=%s voice=%s error=%s", provider, voice, error)
        return _error_response(
            f'TTS failed: {error}', 502 if request.path.endswith('/chunked') else 500, 'synthesis_error',
            headers=_tts_retry_headers())
    except Exception as e:
        log.error("speech_stream error: %s", e, exc_info=True)
        return _error_response(
            f'Error: {e}', 500, 'server_error',
            headers=_tts_retry_headers())


_CONFIG_TEXT_FIELDS = (
    'provider', 'default_voice', 'doubao_model', 'tencent_voice', 'edge_voice',
    'xiaomi_voice', 'fishaudio_voice', 'fishaudio_reference_id',
    'fallback_voice',
)
_CONFIG_BOOL_FIELDS = ('fallback_enabled',)
_CONFIG_INT_FIELDS = ('fallback_retry_count', 'fallback_retry_delay_ms')
_CONFIG_CREDENTIAL_FIELDS = (
    'doubao_api_key', 'tencent_secret_id', 'tencent_secret_key',
    'xiaomi_api_key', 'fishaudio_api_key',
)
_VOICE_FIELD_PROVIDERS = {
    'tencent_voice': 'tencent',
    'edge_voice': 'edge',
    'xiaomi_voice': 'xiaomi',
    'fishaudio_voice': 'fishaudio',
    'fallback_voice': 'edge',
}
_ACTIVE_VOICE_FIELDS = {
    'doubao': 'default_voice',
    'tencent': 'tencent_voice',
    'edge': 'edge_voice',
    'xiaomi': 'xiaomi_voice',
    'fishaudio': 'fishaudio_voice',
}
_PROVIDER_VOICE_IDS = {
    'doubao': {voice['id'] for voice in DOUBAO_VOICES},
    'tencent': {voice['id'] for voice in TENCENT_VOICES},
    'edge': {voice['id'] for voice in EDGE_VOICES},
    'xiaomi': {voice['id'] for voice in XIAOMI_VOICES},
    'fishaudio': {voice['id'] for voice in FISH_AUDIO_VOICES},
}


def _is_valid_provider_voice(provider, voice, config=None):
    """Validate configured voices while preserving documented dynamic IDs."""
    if not isinstance(voice, str) or not voice or not _CUSTOM_VOICE_ID_RE.fullmatch(voice):
        return False
    if provider == 'doubao':
        inferred = resolve_provider(voice)
        return inferred in (None, 'doubao')
    if provider == 'fishaudio':
        if voice in _PROVIDER_VOICE_IDS['fishaudio']:
            return True
        if _FISH_AUDIO_REFERENCE_ID_RE.fullmatch(voice):
            return True
        library = _custom_voice_library(config)
        return any(item['id'] == voice for item in library['fishaudio'])
    return resolve_provider(voice) == provider


def _doubao_voice_model(voice):
    """Identify versioned public voices; opaque clone IDs need configuration."""
    if '_v3_' in voice:
        return DOUBAO_V3_MODEL
    # Other published Mars/Moon/Uranus, ICL and Saturn voice IDs use these
    # suffixes. A language prefix alone isn't a version (e.g. zh_my_clone).
    if voice.startswith(_DOUBAO_VOICE_PREFIXES) and voice.endswith(('_bigtts', '_tob')):
        return DOUBAO_RESOURCE_ID
    return None


def _doubao_model_for_voice(voice, config=None):
    """Select the API generation without migrating a user's saved voice."""
    version = _doubao_voice_model(voice)
    if version:
        return version
    # The saved setting only selects the protocol for unversioned custom IDs.
    config = load_config() if config is None else config
    return (DOUBAO_V3_MODEL
            if config.get('doubao_model') == DOUBAO_V3_MODEL
            else DOUBAO_RESOURCE_ID)


def _fallback_policy(config=None):
    """Return a bounded fallback policy from persisted config.

    The legacy module globals remain a deliberate compatibility override for
    embedding callers that patch them at runtime (and for old tests). In a
    normal process they equal their environment defaults, so values saved by
    the WebUI take precedence.
    """
    config = load_config() if config is None else config
    enabled = config.get('fallback_enabled', _FALLBACK_ENV_ENABLED)
    if FALLBACK_TO_EDGE != _FALLBACK_ENV_ENABLED:
        enabled = FALLBACK_TO_EDGE
    if type(enabled) is not bool:
        enabled = _FALLBACK_ENV_ENABLED

    voice = config.get('fallback_voice', _FALLBACK_ENV_VOICE)
    if FALLBACK_VOICE != _FALLBACK_ENV_VOICE:
        voice = FALLBACK_VOICE
    voice = LEGACY_EDGE_VOICE_MAP.get(voice, voice)
    if not _is_valid_provider_voice('edge', voice):
        voice = 'zh-CN-XiaoxiaoNeural'

    retry_count = config.get('fallback_retry_count', FALLBACK_RETRY_COUNT)
    if type(retry_count) is not int:
        retry_count = FALLBACK_RETRY_COUNT
    retry_count = max(0, min(3, retry_count))

    delay_ms = config.get('fallback_retry_delay_ms', FALLBACK_RETRY_DELAY_MS)
    if type(delay_ms) is not int:
        delay_ms = FALLBACK_RETRY_DELAY_MS
    delay_ms = max(0, min(5000, delay_ms))
    return {
        'enabled': enabled,
        'voice': voice,
        'retry_count': retry_count,
        'retry_delay_ms': delay_ms,
    }


def _resolve_request_provider(voice, requested_provider=None):
    """Resolve a request provider, including configured custom voice IDs."""
    explicit = _sanitize_voice(requested_provider).lower()
    if explicit:
        if explicit not in ALL_PROVIDERS:
            return None, f'Unknown provider: {explicit}'
        if not _is_valid_provider_voice(explicit, voice):
            return None, f'Voice {voice} does not belong to provider {explicit}'
        return explicit, None

    inferred = resolve_provider(voice)
    if inferred:
        if not _is_valid_provider_voice(inferred, voice):
            return None, f'Invalid voice ID for provider {inferred}'
        return inferred, None

    # Older copied Legado configurations do not include a provider field. Keep
    # a saved custom voice working when it matches the active server setting.
    config = load_config()
    configured_provider = config.get('provider')
    voice_field = _ACTIVE_VOICE_FIELDS.get(configured_provider)
    if (voice_field and config.get(voice_field) == voice
            and _is_valid_provider_voice(configured_provider, voice, config)):
        return configured_provider, None
    return None, None


def _normalize_request_voice(voice, requested_provider=None):
    """Resolve aliases without rewriting an explicitly selected custom voice.

    Short OpenAI-style aliases such as ``nova`` are still supported for Edge,
    but the same text may also be a valid custom Volcengine voice ID.  An
    explicit provider, or a matching active saved custom voice from an older
    provider-less Legado configuration, takes precedence over alias expansion.
    """
    voice = _sanitize_voice(voice)
    explicit = _sanitize_voice(requested_provider).lower()
    if voice == 'custom' and explicit in ('', 'fishaudio'):
        config = load_config()
        selected = config.get('fishaudio_voice')
        if ((explicit == 'fishaudio' or config.get('provider') == 'fishaudio')
                and selected not in (FISH_AUDIO_DEFAULT_VOICE, 'custom')
                and _is_valid_provider_voice('fishaudio', selected, config)):
            voice = selected
    alias = _resolve_voice_alias(voice)
    if explicit in ALL_PROVIDERS:
        # Prefer aliases that stay within the selected provider (including the
        # retired Mars/Moon IDs), but keep cross-provider aliases such as
        # ``nova`` untouched when Doubao was selected explicitly.
        if alias != voice and _is_valid_provider_voice(explicit, alias):
            return alias
        if _is_valid_provider_voice(explicit, voice):
            return voice
        return alias

    if not explicit:
        config = load_config()
        configured_provider = config.get('provider')
        voice_field = _ACTIVE_VOICE_FIELDS.get(configured_provider)
        if (voice_field and config.get(voice_field) == voice
                and _is_valid_provider_voice(configured_provider, voice)):
            return voice

    return alias


def _configured_request_target(config=None, requested_provider=None):
    """Resolve the saved provider/voice pair used by default requests.

    ``provider`` remains the single persisted default-provider field.  Each
    provider keeps its existing voice field for backwards compatibility (in
    particular, ``default_voice`` continues to mean the Doubao voice).
    """
    config = load_config() if config is None else config
    provider = _sanitize_voice(requested_provider).lower()
    if not provider:
        provider = _sanitize_voice(config.get('provider')).lower()
    if provider not in ALL_PROVIDERS:
        return '', None, f'Unknown provider: {provider or "(empty)"}'

    voice_field = _ACTIVE_VOICE_FIELDS[provider]
    raw_voice = config.get(voice_field)
    if not isinstance(raw_voice, str) or not raw_voice.strip():
        return '', None, f'No configured voice for provider {provider}'

    voice = _normalize_request_voice(raw_voice, provider)
    if not _is_valid_provider_voice(provider, voice, config):
        return '', None, f'Configured voice {voice} does not belong to provider {provider}'
    return voice, provider, None


def _request_target(data, requested_model=None):
    """Resolve a synthesis request, falling back to saved defaults.

    Explicit voices keep the historical alias/provider-inference behaviour.
    When ``voice`` is omitted, an explicit provider uses that provider's saved
    voice; when both are omitted, the saved active provider and voice are used.
    An explicitly supplied empty voice is still rejected as invalid input.

    A recognizable provider voice may also be supplied as ``requested_model``
    for clients whose model field is their only TTS setting.

    ``requested_model`` is used by the OpenAI-compatible endpoint to select a
    provider without requiring the non-standard ``provider`` JSON field.
    """
    requested_provider = data.get('provider')
    explicit_provider = _sanitize_voice(requested_provider).lower()
    model_provider = _openai_provider_for_model(requested_model)
    model_voice, model_voice_provider = _openai_voice_from_model(requested_model)
    model_voice_active = bool(model_voice) and (
        'voice' not in data or not _sanitize_voice(data.get('voice'))
    )
    if model_voice_active:
        # Work on a copy because callers may reuse the parsed request payload.
        data = dict(data)
        data['voice'] = model_voice
        model_provider = model_provider or model_voice_provider

    if explicit_provider and model_provider and explicit_provider != model_provider:
        return '', None, (
            f'Model {requested_model} selects provider {model_provider}, '
            f'but provider={explicit_provider} was requested'
        )

    if 'voice' in data:
        raw_voice_value = data.get('voice')
        if isinstance(raw_voice_value, dict):
            # The current OpenAI schema also permits a custom voice object
            # such as {"id": "voice_123"}.  Treat its ID like the string form
            # so provider-specific model routing works with both forms.
            raw_voice_value = raw_voice_value.get('id')
            if not isinstance(raw_voice_value, str):
                return '', None, 'voice object must contain a string id'
        raw_voice = _sanitize_voice(raw_voice_value)
        namespaced_voice, voice_provider = _split_openai_voice_namespace(raw_voice)
        if (explicit_provider and voice_provider
                and explicit_provider != voice_provider):
            return '', None, (
                f'Voice namespace selects provider {voice_provider}, '
                f'but provider={explicit_provider} was requested'
            )
        if (model_provider and voice_provider
                and model_provider != voice_provider):
            return '', None, (
                f'Model {requested_model} selects provider {model_provider}, '
                f'but voice namespace selects {voice_provider}'
            )
        if isinstance(data.get('voice'), dict) or namespaced_voice != raw_voice:
            data = dict(data)
            data['voice'] = namespaced_voice
        requested_provider = requested_provider or model_provider or voice_provider
    elif model_provider and not explicit_provider:
        requested_provider = model_provider

    if 'voice' not in data:
        return _configured_request_target(
            requested_provider=requested_provider)

    voice = _sanitize_voice(data.get('voice'))
    if not voice:
        return '', None, 'Missing voice'
    voice = _normalize_request_voice(voice, requested_provider)
    provider, provider_error = _resolve_request_provider(
        voice, requested_provider)
    if provider_error:
        return voice, None, provider_error
    if not provider:
        return voice, None, f'Unknown voice: {voice}'
    return voice, provider, None


def _configured_fields(config):
    """Expose credential presence without ever returning credential values."""
    return {key: bool(config.get(key)) for key in _CONFIG_CREDENTIAL_FIELDS}


def _provider_status(config):
    configured = _configured_fields(config)
    fish_voice = config.get('fishaudio_voice')
    fish_voice_valid = _is_valid_provider_voice('fishaudio', fish_voice, config)
    fish_reference = config.get('fishaudio_reference_id', '')
    fish_custom_ready = (
        fish_voice != 'custom'
        or (isinstance(fish_reference, str) and bool(fish_reference.strip()))
    )
    fish_ready = configured['fishaudio_api_key'] and fish_voice_valid and fish_custom_ready
    return {
        'edge': {'ready': True, 'note': '免费使用，无需凭证'},
        'doubao': {
            'ready': configured['doubao_api_key'],
            'note': '已配置' if configured['doubao_api_key'] else '需要 API Key',
        },
        'tencent': {
            'ready': configured['tencent_secret_id'] and configured['tencent_secret_key'],
            'note': ('已配置' if configured['tencent_secret_id'] and configured['tencent_secret_key']
                     else '需要 SecretId 与 SecretKey'),
        },
        'xiaomi': {
            'ready': configured['xiaomi_api_key'],
            'note': '已配置' if configured['xiaomi_api_key'] else '需要 API Key',
        },
        'fishaudio': {
            'ready': fish_ready,
            'note': ('已配置' if fish_ready else
                     '音色无效' if configured['fishaudio_api_key'] and not fish_voice_valid else
                     '需要 Reference ID' if configured['fishaudio_api_key'] and not fish_custom_ready
                     else '需要 API Key'),
        },
    }


def _voice_catalog(provider, config=None, *, include_custom=False):
    """Return a detached provider catalog, optionally including saved voices."""
    voices = [
        dict(item)
        for item in _PROVIDER_VOICE_CATALOGS.get(provider, ())
        if not (provider == 'fishaudio' and item['id'] == 'custom')
    ]
    if not include_custom or provider not in CUSTOM_VOICE_PROVIDERS:
        return voices
    library = _custom_voice_library(config)
    known_ids = {item['id'] for item in voices}
    voices.extend({**item, 'custom': True}
                  for item in library[provider]
                  if item['id'] not in known_ids)
    return voices


def _safe_config(config):
    """Return the public/admin-UI view of config with every credential masked."""
    safe = _copy_config(config)
    for key in _CONFIG_CREDENTIAL_FIELDS:
        if safe.get(key):
            safe[key] = '***'
    safe['configured_fields'] = _configured_fields(config)
    safe['provider_status'] = _provider_status(config)
    fallback = _fallback_policy(config)
    safe.update({
        'fallback_enabled': fallback['enabled'],
        'fallback_voice': fallback['voice'],
        'fallback_retry_count': fallback['retry_count'],
        'fallback_retry_delay_ms': fallback['retry_delay_ms'],
    })
    active_voice, active_provider, _ = _configured_request_target(config)
    safe['active_provider'] = active_provider
    safe['active_voice'] = active_voice
    return safe


def _validate_config_payload(data, config=None):
    if not isinstance(data, dict):
        return '请求体必须是 JSON 对象'
    provider = data.get('provider')
    if provider is not None and provider not in ALL_PROVIDERS:
        return f'不支持的服务商: {provider}'
    for key in (*_CONFIG_TEXT_FIELDS, *_CONFIG_CREDENTIAL_FIELDS):
        if key in data and not isinstance(data[key], str):
            return f'{key} 必须是字符串'
    if 'doubao_model' in data and data['doubao_model'].strip() not in DOUBAO_MODELS:
        return 'doubao_model 必须为 auto、seed-tts-2.0 或 doubao-seed-tts-3.0'
    for key in _CONFIG_BOOL_FIELDS:
        if key in data and type(data[key]) is not bool:
            return f'{key} 必须是布尔值'
    for key in _CONFIG_INT_FIELDS:
        if key in data and type(data[key]) is not int:
            return f'{key} 必须是整数'
    retry_count = data.get('fallback_retry_count')
    if retry_count is not None and not 0 <= retry_count <= 3:
        return 'fallback_retry_count 必须在 0 到 3 之间'
    retry_delay_ms = data.get('fallback_retry_delay_ms')
    if retry_delay_ms is not None and not 0 <= retry_delay_ms <= 5000:
        return 'fallback_retry_delay_ms 必须在 0 到 5000 之间'
    for voice_key, expected_provider in _VOICE_FIELD_PROVIDERS.items():
        if voice_key not in data:
            continue
        voice = data[voice_key].strip()
        if not voice:
            return f'{voice_key} 不能为空'
        if not _is_valid_provider_voice(expected_provider, voice, config):
            return f'音色 {voice} 不属于服务商 {expected_provider}'
    if 'default_voice' in data:
        voice = data['default_voice'].strip()
        if not voice:
            return 'default_voice 不能为空'
        resolved = resolve_provider(voice)
        valid_doubao = _is_valid_provider_voice('doubao', voice)
        if ((resolved is None and not valid_doubao)
                or (resolved == 'fishaudio' and voice not in _PROVIDER_VOICE_IDS['fishaudio'])):
            return f'无法识别音色: {voice}'
    return None


def _normalize_legacy_config_payload(data):
    """Return a copy with retired voice IDs replaced before validation."""
    if not isinstance(data, dict):
        return data
    normalized = data.copy()
    fish_voice = normalized.get('fishaudio_voice')
    if isinstance(fish_voice, str):
        stripped_voice = fish_voice.strip()
        normalized['fishaudio_voice'] = LEGACY_FISH_AUDIO_VOICE_MAP.get(
            stripped_voice, fish_voice)
    for edge_field in ('edge_voice', 'fallback_voice'):
        edge_voice = normalized.get(edge_field)
        if isinstance(edge_voice, str):
            stripped_edge = edge_voice.strip()
            normalized[edge_field] = LEGACY_EDGE_VOICE_MAP.get(
                stripped_edge, edge_voice)
    return normalized


def _apply_config_payload(config, data):
    """Merge an API/UI patch and return non-fatal compatibility warnings."""
    warnings = []
    for key in _CONFIG_TEXT_FIELDS:
        if key in data:
            config[key] = data[key].strip()
    for key in _CONFIG_CREDENTIAL_FIELDS:
        value = data.get(key)
        # Masked values are display placeholders, never real credentials.
        if value is not None and value != '***':
            config[key] = value.strip()
    for key in (*_CONFIG_BOOL_FIELDS, *_CONFIG_INT_FIELDS):
        if key in data:
            config[key] = data[key]
    for voice_key, expected_provider in _VOICE_FIELD_PROVIDERS.items():
        voice = data.get(voice_key)
        if not voice:
            continue
        if not _is_valid_provider_voice(expected_provider, voice, config):
            message = f'{voice_key}={voice} 无法识别为 {expected_provider} 音色'
            warnings.append(message)
            log.warning(message)
    _migrate_custom_voice_config(config)
    return warnings


def _validate_config_state(config):
    """Validate the active provider after a partial patch has been merged."""
    provider = config.get('provider')
    if provider not in ALL_PROVIDERS:
        return f'不支持的服务商: {provider}'
    voice_key = _ACTIVE_VOICE_FIELDS[provider]
    voice = config.get(voice_key)
    if not isinstance(voice, str) or not _is_valid_provider_voice(provider, voice, config):
        return f'音色 {voice or "(空)"} 不属于服务商 {provider}'
    if provider == 'fishaudio' and voice == 'custom':
        reference_id = config.get('fishaudio_reference_id', '')
        if not isinstance(reference_id, str) or not reference_id.strip():
            return '自定义 Fish Audio 音色需要 Reference ID'
    fallback_error = _validate_config_payload({
        key: config.get(key)
        for key in (
            'fallback_enabled', 'fallback_voice',
            'fallback_retry_count', 'fallback_retry_delay_ms',
        )
    })
    if fallback_error:
        return fallback_error
    return None


@app.route('/api/config', methods=['GET', 'POST'])
def api_config():
    err = _check_admin()
    if err:
        return err
    if request.method == 'POST':
        data = _normalize_legacy_config_payload(request.get_json(silent=True))
        validation_error = _validate_config_payload(data)
        if validation_error:
            return _error_response(validation_error, 400, 'invalid_request_error')
        with _config_transaction():
            config = load_config()
            warnings = _apply_config_payload(config, data)
            state_error = _validate_config_state(config)
            if state_error:
                return _error_response(state_error, 400, 'invalid_request_error')
            save_config(config)
        # Credential/reference changes must not keep serving audio synthesized
        # under the previous configuration (Fish reference IDs are not part of
        # the public voice ID, so the normal cache key cannot distinguish them).
        _cache_clear()
        log.info("Config updated")
        fallback = _fallback_policy(config)
        active_voice, active_provider, _ = _configured_request_target(config)
        return jsonify({
            'status': 'ok',
            'message': '设置已保存',
            'provider': config.get('provider', 'edge'),
            'active_provider': active_provider,
            'active_voice': active_voice,
            'provider_status': _provider_status(config),
            'configured_fields': _configured_fields(config),
            'fallback_enabled': fallback['enabled'],
            'fallback_voice': fallback['voice'],
            'fallback_retry_count': fallback['retry_count'],
            'fallback_retry_delay_ms': fallback['retry_delay_ms'],
            'warnings': warnings,
        })

    config = load_config()
    response = jsonify(_safe_config(config))
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/config/test', methods=['POST'])
def api_config_test():
    """Test saved config or an unsaved UI draft without writing it to disk."""
    err = _check_admin()
    if err:
        return err
    config = load_config()
    data = request.get_json(silent=True)
    if data is not None:
        data = _normalize_legacy_config_payload(data)
        validation_error = _validate_config_payload(data)
        if validation_error:
            return _error_response(validation_error, 400, 'invalid_request_error')
        _apply_config_payload(config, data)
    elif request.data:
        return _error_response('请求体必须是 JSON 对象', 400, 'invalid_request_error')
    state_error = _validate_config_state(config)
    if state_error:
        return _error_response(state_error, 400, 'invalid_request_error')
    provider = config.get('provider', 'edge')
    result = {'provider': provider, 'ok': True, 'error': None}
    voice_key = _ACTIVE_VOICE_FIELDS.get(provider)
    voice = config.get(voice_key) if voice_key else None
    if not voice:
        voice_map = {'edge': EDGE_VOICES[0]['id'], 'doubao': DOUBAO_VOICES[0]['id'],
                     'tencent': TENCENT_VOICES[0]['id'], 'xiaomi': XIAOMI_VOICES[0]['id'],
                     'fishaudio': FISH_AUDIO_VOICES[0]['id']}
        voice = voice_map.get(provider, EDGE_VOICES[0]['id'])
    if not _is_valid_provider_voice(provider, voice, config):
        return _error_response(
            f'音色 {voice} 不属于服务商 {provider}', 400, 'invalid_request_error')
    # Test the provider directly, bypassing fallback and the audio cache. This
    # prevents an old successful cache entry from hiding a newly-invalid key.
    sample = _clean_text('你好，配置测试。')
    if provider == 'edge':
        audio, error = synthesize_edge(sample, voice, '+0%', config=config)
    elif provider == 'doubao':
        audio, error = synthesize_doubao(sample, voice, 0, config=config)
    elif provider == 'tencent':
        audio, error = synthesize_tencent(sample, voice, 0, config=config)
    elif provider == 'xiaomi':
        audio, error = synthesize_xiaomi(sample, voice, 1.0, config=config)
    elif provider == 'fishaudio':
        audio, error = synthesize_fishaudio(sample, voice, config=config)
    else:  # Defensive: validation above should make this unreachable.
        return _error_response(
            f'不支持的服务商: {provider}', 400, 'invalid_request_error')
    if audio:
        result['audio_size'] = len(audio)
        result['voice'] = voice
        result['actual_provider'] = provider
    else:
        result['ok'] = False
        result['error'] = error
    result['retry_count'] = getattr(request, '_tts_retry_count', 0)
    return jsonify(result)


@app.route('/api/config/export', methods=['GET'])
def api_config_export():
    """Export full configuration as JSON download."""
    err = _check_admin()
    if err:
        return err
    config = load_config()
    config['_version'] = __version__
    config['_exported_at'] = datetime.now().isoformat()
    return Response(
        json.dumps(config, ensure_ascii=False, indent=2),
        mimetype='application/json',
        headers={
            'Content-Disposition': 'attachment; filename="tts-config.json"',
            'Cache-Control': 'no-store',
            'Pragma': 'no-cache',
        }
    )


@app.route('/api/config/import', methods=['POST'])
def api_config_import():
    """Import configuration from JSON."""
    err = _check_admin()
    if err:
        return err
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return _error_response('No JSON data', 400, 'invalid_request_error')
    data = _normalize_legacy_config_payload(data)
    data.pop('_version', None)
    data.pop('_exported_at', None)
    masked_credentials = sorted(
        key for key in _CONFIG_CREDENTIAL_FIELDS
        if isinstance(data.get(key), str) and data[key].strip() == '***'
    )
    if masked_credentials:
        return _error_response(
            '导入文件包含掩码凭证，请使用“导出配置”生成的完整备份文件',
            400, 'invalid_request_error')
    config = copy.deepcopy(DEFAULT_CONFIG)
    unknown = []
    for k, v in data.items():
        if k in config:
            default = DEFAULT_CONFIG[k]
            expected_type = type(default)
            if expected_type is bool and type(v) is not bool:
                return _error_response(
                    f'{k} 类型无效', 400, 'invalid_request_error')
            if expected_type is int and type(v) is not int:
                return _error_response(
                    f'{k} 类型无效', 400, 'invalid_request_error')
            if expected_type in (str, dict, list) and not isinstance(v, expected_type):
                return _error_response(
                    f'{k} 类型无效', 400, 'invalid_request_error')
            config[k] = copy.deepcopy(v)
        else:
            unknown.append(k)
    custom_voices, custom_voice_error = _normalize_custom_voice_library(
        config.get('custom_voices'), strict=True)
    if custom_voice_error:
        return _error_response(
            custom_voice_error, 400, 'invalid_request_error')
    config['custom_voices'] = custom_voices
    _migrate_custom_voice_config(config)
    editable = {
        key: config[key]
        for key in (
            *_CONFIG_TEXT_FIELDS, *_CONFIG_CREDENTIAL_FIELDS,
            *_CONFIG_BOOL_FIELDS, *_CONFIG_INT_FIELDS,
        )
        if key in data
    }
    validation_error = _validate_config_payload(editable, config=config)
    if validation_error:
        return _error_response(validation_error, 400, 'invalid_request_error')
    state_error = _validate_config_state(config)
    if state_error:
        return _error_response(state_error, 400, 'invalid_request_error')
    if unknown:
        log.warning('Ignoring unknown config keys on import: %s', ', '.join(sorted(unknown)))
    with _config_transaction():
        save_config(config)
    _cache_clear()
    log.info('Configuration imported')
    return jsonify({'status': 'ok', 'message': 'Configuration imported successfully',
                    'ignored_keys': sorted(unknown)})


@app.route('/api/audit', methods=['GET'])
def api_audit():
    """Return recent TTS request audit log.
    Optional: ?limit=50 (default 50, max AUDIT_LOG_SIZE)"""
    err = _check_admin()
    if err:
        return err
    limit = _int_arg('limit', 50, minimum=1, maximum=AUDIT_LOG_SIZE)
    with _audit_lock:
        # A deque is not sliceable; snapshot then slice. `total` is read here too
        # so it can't disagree with `records` from a concurrent append.
        snapshot = list(_audit_log)
    records = snapshot[-limit:]
    return jsonify({'records': records, 'count': len(records), 'total': len(snapshot)})


@app.route('/api/info', methods=['GET'])
def api_info():
    """Complete system info dashboard - combines health, config, stats, and cache."""
    config = load_config()
    fallback = _fallback_policy(config)
    stats = _read_json(STATS_FILE, {})
    uptime_sec = time.time() - _metrics.get('_start_time', time.time())
    with _metrics_lock:
        total_req = _metrics['requests_total']
        success_req = _metrics['requests_success']
        failed_req = _metrics['requests_failed']
        total_chars = _metrics['chars_total']
        cache_hits = _metrics['cache_hits_total']
        provider_retries = _metrics['provider_retries_total']
        fallback_attempts = _metrics['fallback_attempts_total']
        fallback_success = _metrics['fallback_success_total']
    return jsonify({
        'version': __version__,
        'uptime_seconds': int(uptime_sec),
        'python_version': platform.python_version(),
        'config': {
            'provider': config.get('provider', 'edge'),
            'ssml_enabled': ALLOW_SSML,
            'fallback_enabled': fallback['enabled'],
            'fallback_voice': fallback['voice'],
            'fallback_retry_count': fallback['retry_count'],
            'fallback_retry_delay_ms': fallback['retry_delay_ms'],
            'rate_limit_rpm': RATE_LIMIT_RPM,
            'request_timeout': REQUEST_TIMEOUT,
            'max_text_length': MAX_TEXT_LENGTH,
            'chunk_size': CHUNK_SIZE,
            'pronunciation_dict_size': len(config.get('pronunciation_dict', {})),
        },
        'metrics': {
            'requests_total': total_req,
            'requests_success': success_req,
            'requests_failed': failed_req,
            'success_rate': round(success_req / total_req * 100, 1) if total_req > 0 else 0,
            'chars_total': total_chars,
            'cache_hits_total': cache_hits,
            'provider_retries_total': provider_retries,
            'fallback_attempts_total': fallback_attempts,
            'fallback_success_total': fallback_success,
        },
        'cache': _cache_info(),
        'providers': ALL_PROVIDERS,
        'provider_status': {
            'edge': {'configured': True, 'note': '免费，无需配置'},
            'doubao': {'configured': bool(config.get('doubao_api_key')), 'note': '需要单 API Key'},
            'tencent': {'configured': bool(config.get('tencent_secret_id')), 'note': '需要secret_id+key'},
            'xiaomi': {'configured': bool(config.get('xiaomi_api_key')), 'note': '需要api_key'},
            'fishaudio': {'configured': bool(config.get('fishaudio_api_key')), 'note': '需要api_key'},
        },
        'admin_protected': bool(ADMIN_TOKEN),
        'ffmpeg_available': _FFMPEG_AVAILABLE,
    })


@app.route('/api/openapi.json', methods=['GET'])
def api_openapi():
    """Minimal OpenAPI 3.0 spec for the TTS API."""
    spec = {
        'openapi': '3.0.0',
        'info': {'title': 'Legado TTS Server', 'version': __version__,
                 'description': '开源阅读 TTS 聚合服务 API'},
        'paths': {
            '/speech/stream': {
                'post': {'summary': 'Legado TTS 合成', 'tags': ['TTS'],
                         'requestBody': {'content': {'application/json': {'schema': {
                             'type': 'object',
                             'properties': {
                                 'text': {'type': 'string', 'description': '合成文本'},
                                 'voice': {
                                     'type': 'string',
                                     'description': '音色 ID 或别名；省略时使用已保存的默认音色',
                                 },
                                 'provider': {
                                     'type': 'string',
                                     'enum': ALL_PROVIDERS,
                                     'description': '省略时使用已保存的默认服务商；自定义音色 ID 需显式指定',
                                 },
                                 'rate': {'type': 'string', 'description': '语速百分比', 'default': '0%'},
                                 'style': {'type': 'string', 'description': 'Seed TTS 3.0 的表达指令，例如温柔自然'},
                                 'volume': {'type': 'string', 'description': '音量百分比；Seed TTS 3.0 限制为 -50% 到 +100%', 'default': '+0%'},
                             },
                             'required': ['text']
                         }}}},
                         'responses': {'200': {'description': '音频流', 'content': {'audio/mpeg': {}}}}}
            },
            '/v1/audio/speech': {
                'post': {'summary': 'OpenAI 兼容 TTS', 'tags': ['TTS'],
                         'requestBody': {'content': {'application/json': {'schema': {
                             'type': 'object',
                             'properties': {
                                 'model': {
                                     'type': 'string',
                                     'enum': list(OPENAI_TTS_MODELS),
                                     'default': 'tts-1',
                                     'description': (
                                         '使用 legado-* 模型 ID 可固定路由到对应服务商；'
                                         'doubao-seed-tts-3.0 固定使用火山 3.0 模型及音色；'
                                         'gpt/tts 模型按 voice 或服务器默认目标路由；'
                                         '客户端没有 voice 时，也可将可识别的服务商音色 ID 填在 model'
                                     ),
                                 },
                                 'input': {'type': 'string'},
                                 'voice': {
                                     'oneOf': [
                                         {'type': 'string'},
                                         {
                                             'type': 'object',
                                             'properties': {'id': {'type': 'string'}},
                                             'required': ['id'],
                                             'additionalProperties': False,
                                         },
                                     ],
                                     'description': (
                                         '省略时使用所选服务商的已保存音色；'
                                         '也支持 provider:voice 命名空间'
                                     ),
                                 },
                                 'provider': {
                                     'type': 'string',
                                     'enum': ALL_PROVIDERS,
                                     'description': '省略时使用已保存的默认服务商；自定义音色 ID 需显式指定',
                                 },
                                 'speed': {'type': 'number', 'default': 1.0},
                                 'response_format': {'type': 'string', 'enum': ['mp3', 'wav', 'ogg', 'aac', 'flac', 'pcm', 'opus']},
                                 'format': {
                                     'type': 'string',
                                     'enum': ['mp3', 'wav', 'ogg', 'aac', 'flac', 'pcm', 'opus'],
                                     'description': 'response_format 的兼容别名',
                                 },
                                 'stream_format': {
                                     'type': 'string',
                                     'enum': ['audio', 'sse'],
                                     'description': (
                                         '官方 tts-1/tts-1-hd 不支持 sse；'
                                         '聚合服务商的 sse 可能是缓冲后包装'
                                     ),
                                 },
                                 'instructions': {
                                     'type': 'string',
                                     'description': 'Seed TTS 3.0 的表达指令；其余服务商接受此字段以兼容客户端',
                                 },
                             },
                             'required': ['input']
                         }}}},
                         'responses': {'200': {'description': '音频数据'}}}
            },
            '/v1/voices': {
                'get': {
                    'summary': 'Provider 音色目录（扩展）',
                    'tags': ['TTS'],
                    'parameters': [{
                        'name': 'provider',
                        'in': 'query',
                        'required': False,
                        'schema': {'type': 'string', 'enum': ALL_PROVIDERS},
                    }],
                    'responses': {'200': {'description': '音色列表'}},
                }
            },
            '/v1/models/{model_id}': {
                'get': {
                    'summary': '查询单个 OpenAI 兼容模型',
                    'tags': ['TTS'],
                    'parameters': [{
                        'name': 'model_id',
                        'in': 'path',
                        'required': True,
                        'schema': {'type': 'string'},
                    }],
                    'responses': {'200': {'description': '模型资源'}},
                }
            },
            '/health': {'get': {'summary': '健康检查', 'tags': ['系统'],
                                'responses': {'200': {'description': '服务状态'}}}},
            '/metrics': {'get': {'summary': 'Prometheus 指标', 'tags': ['系统'],
                                 'responses': {'200': {'description': 'Prometheus text format'}}}},
            '/api/info': {'get': {'summary': '系统信息总览', 'tags': ['系统'],
                                  'responses': {'200': {'description': '完整系统状态'}}}},
        }
    }
    return jsonify(spec)


# SSE event subscribers
_sse_subscribers = []  # includes closing streams until their response closes
_sse_lock = threading.Lock()
# Each subscriber pins a worker thread for the life of the connection, so the
# count has to be bounded or a handful of open connections starves the pool.
SSE_MAX_SUBSCRIBERS = int(os.environ.get('SSE_MAX_SUBSCRIBERS', '20'))


class _SSESubscriber:
    def __init__(self):
        self.queue = queue.Queue(maxsize=100)
        self.closed = threading.Event()

    def close(self):
        """Wake a consumer without blocking, even when its queue is full."""
        self.closed.set()
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            # A full queue already wakes the consumer; it checks closed before
            # emitting its next event. Keep counting it until it really exits.
            pass


def _configure_sse_capacity(worker_threads):
    """Reserve request capacity using the WSGI server's actual thread count."""
    global SSE_MAX_SUBSCRIBERS
    threads = max(1, int(worker_threads))
    reserve = max(1, min(4, threads // 2))
    SSE_MAX_SUBSCRIBERS = max(0, min(SSE_MAX_SUBSCRIBERS, threads - reserve))


def _sse_publish(event_type, data):
    """Publish an event to all SSE subscribers."""
    with _sse_lock:
        if not _sse_subscribers:
            return
        msg = json.dumps({'type': event_type, **data}, ensure_ascii=False)
        for subscriber in _sse_subscribers:
            if subscriber.closed.is_set():
                continue
            try:
                subscriber.queue.put_nowait(msg)
            except queue.Full:
                subscriber.close()


@app.route('/api/events')
def api_events():
    """SSE stream of real-time TTS events.

    Admin-only: each event carries the client IP, voice, character count and
    request id — the same records /api/audit serves, and that route is already
    admin-gated. A live push feed of it shouldn't be anonymously readable.
    """
    err = _check_admin()
    if err:
        return err
    subscriber = _SSESubscriber()
    with _sse_lock:
        if len(_sse_subscribers) >= SSE_MAX_SUBSCRIBERS:
            return _error_response(
                f'Too many event subscribers (max {SSE_MAX_SUBSCRIBERS})',
                503, 'server_error', headers={'Retry-After': '30'})
        _sse_subscribers.append(subscriber)

    def release():
        subscriber.close()
        with _sse_lock:
            if subscriber in _sse_subscribers:
                _sse_subscribers.remove(subscriber)

    def stream():
        try:
            yield 'data: {"type":"connected"}\n\n'
            while not subscriber.closed.is_set():
                try:
                    msg = subscriber.queue.get(timeout=30)
                    if msg is None or subscriber.closed.is_set():
                        break
                    yield f'data: {msg}\n\n'
                except queue.Empty:
                    yield ': keepalive\n\n'  # SSE comment as heartbeat
        except GeneratorExit:
            pass
        finally:
            release()

    response = Response(stream(), mimetype='text/event-stream',
                        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
    # A WSGI response may be closed before its generator is first advanced.
    response.call_on_close(release)
    return response


@app.route('/api/pronunciation', methods=['GET', 'POST', 'DELETE'])
def api_pronunciation():
    """Manage custom pronunciation dictionary.

    GET  - List all entries
    POST - Add/update entries: {"entries": {"word": "replacement", ...}}
    DELETE - Delete entries: {"words": ["word1", "word2"]}
    """
    err = _check_admin()
    if err:
        return err
    if request.method == 'GET':
        pdict = load_config().get('pronunciation_dict', {})
        if not isinstance(pdict, dict):
            pdict = {}
        return jsonify({'entries': pdict, 'count': len(pdict)})

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        entries = data.get('entries', {})
        if not isinstance(entries, dict):
            return _error_response('entries must be a dict', 400)
        with _config_transaction():
            config = load_config()
            pdict = config.get('pronunciation_dict', {})
            if not isinstance(pdict, dict):
                pdict = {}
            for word, replacement in entries.items():
                if isinstance(word, str) and isinstance(replacement, str) and word:
                    pdict[word] = replacement
            config['pronunciation_dict'] = pdict
            save_config(config)
        return jsonify({'status': 'ok', 'count': len(pdict)})

    if request.method == 'DELETE':
        data = request.get_json(silent=True) or {}
        words = data.get('words', [])
        if not isinstance(words, list):
            return _error_response('words must be a list', 400)
        with _config_transaction():
            config = load_config()
            pdict = config.get('pronunciation_dict', {})
            if not isinstance(pdict, dict):
                pdict = {}
            for w in words:
                pdict.pop(w, None)
            config['pronunciation_dict'] = pdict
            save_config(config)
        return jsonify({'status': 'ok', 'count': len(pdict)})

    return _error_response('Method not allowed', 405, 'method_not_allowed')


@app.route('/api/favorites', methods=['GET', 'POST', 'DELETE'])
def api_favorites():
    """Manage voice favorites. GET=list, POST=add, DELETE=remove."""
    err = _check_admin()
    if err:
        return err
    if request.method == 'GET':
        favs = load_config().get('voice_favorites', [])
        if not isinstance(favs, list):
            favs = []
        return jsonify({'favorites': favs, 'count': len(favs)})
    data = request.get_json(silent=True) or {}
    voice_id = str(data.get('voice', '')).strip()
    if not voice_id:
        return _error_response('Missing voice parameter', 400)
    with _config_transaction():
        config = load_config()
        favs = config.get('voice_favorites', [])
        if not isinstance(favs, list):
            favs = []
        if request.method == 'POST':
            if voice_id not in favs:
                favs.append(voice_id)
                if len(favs) > 50:
                    favs = favs[-50:]
        elif voice_id in favs:
            favs.remove(voice_id)
        config['voice_favorites'] = favs
        save_config(config)
    return jsonify({'status': 'ok', 'favorites': favs, 'count': len(favs)})


@app.route('/api/custom-voices', methods=['GET', 'POST', 'DELETE'])
def api_custom_voices():
    """Manage persistent custom voice IDs and their display names."""
    err = _check_admin()
    if err:
        return err
    if request.method == 'GET':
        return jsonify(_custom_voice_library())

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _error_response(
            '请求体必须是 JSON 对象', 400, 'invalid_request_error')
    raw_provider = data.get('provider')
    if not isinstance(raw_provider, str):
        return _error_response(
            'provider 必须是字符串', 400, 'invalid_request_error')
    provider = raw_provider.strip().lower()
    if provider not in CUSTOM_VOICE_PROVIDERS:
        return _error_response(
            f'服务商 {provider or "(空)"} 不支持自定义音色',
            400, 'invalid_request_error')

    if request.method == 'POST':
        unknown_fields = set(data) - {'provider', 'id', 'name'}
        if unknown_fields:
            return _error_response(
                f'请求包含未知字段: {sorted(unknown_fields)[0]}',
                400, 'invalid_request_error')
        entry, validation_error = _normalize_custom_voice_entry(provider, {
            'id': data.get('id'),
            'name': data.get('name'),
        })
        if validation_error:
            return _error_response(
                validation_error, 400, 'invalid_request_error')
        with _config_transaction():
            config = load_config()
            library = _custom_voice_library(config)
            entries = library[provider]
            existing = next(
                (index for index, item in enumerate(entries)
                 if item['id'] == entry['id']), None)
            if existing is None:
                if len(entries) >= MAX_CUSTOM_VOICES_PER_PROVIDER:
                    return _error_response(
                        f'{provider} 自定义音色最多 '
                        f'{MAX_CUSTOM_VOICES_PER_PROVIDER} 条',
                        400, 'invalid_request_error')
                entries.append(entry)
            else:
                entries[existing] = entry
            config['custom_voices'] = library
            save_config(config)
        return jsonify({
            'status': 'ok',
            'voice': {**entry, 'provider': provider, 'custom': True},
            'custom_voices': library,
            'voices': _voice_catalog(
                provider, config, include_custom=True),
        })

    unknown_fields = set(data) - {'provider', 'id'}
    if unknown_fields:
        return _error_response(
            f'请求包含未知字段: {sorted(unknown_fields)[0]}',
            400, 'invalid_request_error')
    raw_voice_id = data.get('id')
    if not isinstance(raw_voice_id, str):
        return _error_response(
            '音色 ID 必须是字符串', 400, 'invalid_request_error')
    voice_id = raw_voice_id.strip()
    if not voice_id or not _CUSTOM_VOICE_ID_RE.fullmatch(voice_id):
        return _error_response(
            '音色 ID 格式无效', 400, 'invalid_request_error')
    with _config_transaction():
        config = load_config()
        voice_field = _ACTIVE_VOICE_FIELDS[provider]
        if config.get(voice_field) == voice_id:
            return _error_response(
                '不能删除当前已保存并正在使用的音色',
                409, 'conflict_error')
        library = _custom_voice_library(config)
        entries = library[provider]
        updated = [item for item in entries if item['id'] != voice_id]
        if len(updated) == len(entries):
            return _error_response(
                '未找到自定义音色', 404, 'not_found')
        library[provider] = updated
        if (provider == 'fishaudio'
                and config.get('fishaudio_reference_id') == voice_id):
            # Prevent the legacy migration shim from resurrecting this entry
            # the next time the config is loaded or saved.
            config['fishaudio_reference_id'] = ''
        config['custom_voices'] = library
        save_config(config)
    return jsonify({
        'status': 'ok',
        'custom_voices': library,
        'voices': _voice_catalog(provider, config, include_custom=True),
    })


@app.route('/api/stats', methods=['GET', 'DELETE'])
def api_stats():
    if request.method == 'DELETE':
        err = _check_admin()
        if err:
            return err
        with _stats_transaction():
            _write_json(STATS_FILE, {p: _new_provider_stats() for p in ALL_PROVIDERS})
        log.info("Stats reset")
        return jsonify({'status': 'ok', 'message': '统计已重置'})
    return jsonify(_stats_for_request(load_stats()))


def _stats_for_request(stats):
    """Hide private custom voice IDs while preserving public aggregate usage."""
    if _can_view_custom_voices():
        return stats
    safe = copy.deepcopy(stats)
    library = _custom_voice_library()
    for provider in CUSTOM_VOICE_PROVIDERS:
        provider_stats = safe.get(provider)
        if not isinstance(provider_stats, dict):
            continue
        voice_stats = provider_stats.get('voice_stats')
        if not isinstance(voice_stats, dict):
            continue
        for voice in library[provider]:
            voice_stats.pop(voice['id'], None)
    return safe


@app.route('/api/stats/summary', methods=['GET'])
def api_stats_summary():
    """High-level stats summary with top voices per provider."""
    stats = _stats_for_request(load_stats())
    summary = []
    for prov in ALL_PROVIDERS:
        ps = stats.get(prov, {})
        top_voices = []
        voice_stats = ps.get('voice_stats', {})
        if voice_stats:
            sorted_v = sorted(voice_stats.items(), key=lambda x: x[1].get('requests', 0), reverse=True)
            top_voices = [{'voice': v, 'requests': s.get('requests', 0), 'chars': s.get('chars', 0)} for v, s in sorted_v[:5]]
        summary.append({
            'provider': prov,
            'total_requests': ps.get('total_requests', 0),
            'total_chars': ps.get('total_chars', 0),
            'top_voices': top_voices,
        })
    return jsonify({'providers': summary})


@app.route('/api/voices', methods=['GET'])
def api_voices():
    p = request.args.get('provider', 'edge')
    if p not in _PROVIDER_VOICE_CATALOGS:
        p = 'edge'
    return jsonify(_voice_catalog(p, include_custom=_can_view_custom_voices()))


@app.route('/api/voices/all', methods=['GET'])
def api_voices_all():
    """Return all voices grouped by provider."""
    include_custom = _can_view_custom_voices()
    return jsonify({
        provider: _voice_catalog(provider, include_custom=include_custom)
        for provider in ('edge', 'doubao', 'tencent', 'xiaomi', 'fishaudio')
    })


@app.route('/api/voices/edge/live', methods=['GET'])
def api_voices_edge_live():
    """Fetch live Edge TTS voice list from Microsoft.
    Optional query: ?locale=zh-CN to filter by language."""
    try:
        locale_filter = request.args.get('locale', '').strip()
        voices = _edge_live_voices()
        if locale_filter:
            voices = [v for v in voices if v.get('Locale', '').startswith(locale_filter)]
        result = [{
            'id': v.get('ShortName', ''),
            'name': v.get('FriendlyName', v.get('ShortName', '')),
            'locale': v.get('Locale', ''),
            'gender': v.get('Gender', ''),
        } for v in voices]
        return jsonify(result)
    except Exception as e:
        log.error("Failed to list Edge voices: %s", e)
        return jsonify({'error': str(e)}), 500


@app.route('/api/voices/search', methods=['GET'])
def api_voices_search():
    """Search voices by keyword across all providers.
    ?q=keyword  - search in voice name or ID
    ?provider=edge  - optional filter by provider"""
    q = request.args.get('q', '').strip().lower()
    provider = request.args.get('provider', '').strip().lower()
    if not q:
        return _error_response('Missing search query (q parameter)', 400)
    all_voices = []
    include_custom = _can_view_custom_voices()
    for prov in ('edge', 'doubao', 'tencent', 'xiaomi', 'fishaudio'):
        if provider and prov != provider:
            continue
        for v in _voice_catalog(prov, include_custom=include_custom):
            if q in v['id'].lower() or q in v['name'].lower():
                all_voices.append({**v, 'provider': prov})
    return jsonify({'results': all_voices, 'count': len(all_voices)})


@app.route('/api/tts/preview', methods=['POST'])
def api_tts_preview():
    """Preview a voice with a fixed short text. For quick voice comparison.
    POST {"voice": "zh-CN-XiaoxiaoNeural", "provider": "edge"}
    Both fields are optional; saved request defaults are used when omitted.
    Returns: {"audio": "base64", "size": 1234, "duration_estimate_ms": 2000}"""
    # This route performs real synthesis, so it is rate limited like the other
    # TTS endpoints rather than being a free, unmetered path.
    client_ip = request.remote_addr or 'unknown'
    if _check_rate_limit(client_ip):
        return _error_response('Rate limit exceeded', 429, 'rate_limit_error')
    key_err = _check_api_key()
    if key_err:
        return key_err
    data = request.get_json(silent=True) or {}
    voice, provider, target_error = _request_target(data)
    if target_error:
        return _error_response(target_error, 400)
    preview_text = '你好，我是您的语音助手，很高兴认识您。'
    request._tts_provider = provider
    request._tts_voice = voice
    request._tts_chars = len(preview_text)
    quota_err = _check_daily_quota(client_ip, len(preview_text))
    if quota_err:
        return quota_err
    audio, error, actual_provider, actual_voice = dispatch(provider, preview_text, voice, 0)
    if audio:
        final_provider = actual_provider or provider
        final_voice = actual_voice or voice
        fallback = final_provider != provider or final_voice != voice
        update_stats(len(preview_text), final_provider, voice=final_voice)
        # Rough duration estimate: MP3 at ~48kbps
        duration_ms = int(len(audio) / 48 * 1000 / 8) if len(audio) > 0 else 0
        response = jsonify({
            'audio': base64.b64encode(audio).decode(),
            'size': len(audio),
            'voice': final_voice,
            'provider': final_provider,
            'requested_voice': voice,
            'requested_provider': provider,
            'retry_count': getattr(request, '_tts_retry_count', 0),
            'fallback': fallback,
            'duration_estimate_ms': duration_ms,
        })
        response.headers.update(_tts_metadata_headers(
            provider, voice, final_provider, final_voice))
        return response
    return _error_response(
        f'Preview failed: {error}', 500, headers=_tts_retry_headers())


@app.route('/api/cache/stats', methods=['GET'])
def api_cache_stats():
    return jsonify(_cache_info())


@app.route('/api/cache/clear', methods=['DELETE'])
def api_cache_clear():
    err = _check_admin()
    if err:
        return err
    _cache_clear()
    log.info('Audio cache cleared')
    return jsonify({'status': 'ok'})


# ──────────────────────────────────────────────
# OpenAI-compatible TTS API
# ──────────────────────────────────────────────

def _openai_sse_message(payload):
    """Serialize one OpenAI speech event as an SSE data message."""
    return f'data: {json.dumps(payload, separators=(",", ":"))}\n\n'


def _openai_sse_delta(audio):
    return _openai_sse_message({
        'type': 'speech.audio.delta',
        'audio': base64.b64encode(audio).decode(),
    })


def _openai_sse_done():
    # Aggregated providers do not expose OpenAI token accounting. Report
    # explicit zeroes instead of inventing token counts from character length.
    return _openai_sse_message({
        'type': 'speech.audio.done',
        'usage': {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0},
    })


@app.route('/v1/audio/speech', methods=['POST'])
def openai_speech():
    """OpenAI-compatible TTS endpoint.

    POST /v1/audio/speech
    {
        "model": "tts-1",               // or legado-<provider>-tts / a provider voice ID
        "input": "Hello world.",
        "voice": "zh-CN-XiaoxiaoNeural", // optional; saved default when omitted
        "response_format": "mp3",        // mp3|wav|ogg|aac|flac|pcm|opus (non-mp3 requires ffmpeg)
        "speed": 1.0,                    // 0.25-4.0
        "stream_format": "audio",        // audio (default) | sse (Server-Sent Events streaming)
        "instructions": "speak slowly"   // expression instructions for Seed TTS 3.0
    }
    """
    try:
        client_ip = request.remote_addr or 'unknown'
        if _check_rate_limit(client_ip):
            return _error_response('Rate limit exceeded', 429, 'rate_limit_error',
                                   headers={'Retry-After': '60'})
        key_err = _check_api_key()
        if key_err:
            return key_err

        data = request.get_json(silent=True) or {}
        model = str(data.get('model', 'tts-1')).strip() or 'tts-1'
        text = str(data.get('input', '')).strip()
        # ``response_format`` is used by the OpenAI SDK; the current reference
        # examples also show ``format`` for custom-voice requests, so accept
        # both spellings.
        resp_format = str(
            data.get('response_format', data.get('format', 'mp3'))
        ).strip().lower()
        if resp_format not in _FORMAT_MIME:
            resp_format = 'mp3'
        stream_format = str(data.get('stream_format', 'audio')).strip().lower()
        try:
            speed = float(data.get('speed', 1.0))
        except (ValueError, TypeError):
            speed = 1.0
        speed = max(0.25, min(4.0, speed))

        if not text:
            return _error_response('Missing input', 400, 'invalid_request_error')
        if len(text) > MAX_TEXT_LENGTH:
            return _error_response(f'Input too long (max {MAX_TEXT_LENGTH})',
                                   400, 'invalid_request_error')
        if stream_format not in ('audio', 'sse'):
            return _error_response(
                f'Unsupported stream_format: {stream_format}',
                400, 'invalid_request_error')
        if stream_format == 'sse' and model in ('tts-1', 'tts-1-hd'):
            return _error_response(
                f'stream_format=sse is not supported for model {model}',
                400, 'invalid_request_error')

        model_provider = _openai_provider_for_model(model)
        model_voice, model_voice_provider = _openai_voice_from_model(model)
        model_voice_active = bool(model_voice) and (
            'voice' not in data or not _sanitize_voice(data.get('voice'))
        )
        # Provider-specific model IDs are strict: a failed upstream request
        # must be reported to the OpenAI client instead of silently returning
        # audio from the configured Edge fallback provider.
        request._tts_allow_fallback = not bool(
            model_provider or (model_voice_active and model_voice_provider)
        )
        voice, provider, target_error = _request_target(
            data, requested_model=model)
        if target_error:
            return _error_response(
                target_error, 400, 'invalid_request_error')

        config = None
        style = None
        if provider == 'doubao':
            # Snapshot once: do not mutate saved settings or switch models
            # when a config edit occurs halfway through a streamed request.
            config = load_config()
            generation = _DOUBAO_MODEL_ALIASES.get(model.lower())
            if generation:
                if 'voice' not in data:
                    if _doubao_model_for_voice(voice, config) != generation:
                        voice = (DOUBAO_V3_DEFAULT_VOICE if generation == DOUBAO_V3_MODEL
                                 else DOUBAO_DEFAULT_VOICE)
                elif _doubao_voice_model(voice) not in (None, generation):
                    return _error_response(f'Model {model} is incompatible with voice {voice}', 400)
                config['doubao_model'] = generation
            if _doubao_model_for_voice(voice, config) == DOUBAO_V3_MODEL:
                instructions = data.get('instructions', '')
                if not isinstance(instructions, str):
                    return _error_response('instructions must be a string', 400)
                style = instructions.strip() or None

        request._tts_provider = provider
        request._tts_voice = voice
        request._tts_chars = len(text)

        # Check daily quota
        quota_err = _check_daily_quota(client_ip, len(text))
        if quota_err:
            return quota_err

        # Convert speed (0.25-4.0) to percentage (-75% to +300%)
        pct = (speed - 1.0) * 100

        if resp_format == 'mp3' and _use_streaming_mp3(provider, text):
            return _mp3_stream_response(provider, text, voice, pct, style=style,
                                        openai_format=stream_format, config=config)

        audio, error, actual_provider, actual_voice = dispatch(
            provider, text, voice, pct, style=style, config=config)

        if audio:
            final_provider = actual_provider or provider
            final_voice = actual_voice or voice
            update_stats(len(text), final_provider, voice=final_voice)
            # actual_format may differ from resp_format if ffmpeg is unavailable
            # or the conversion failed; report what we really produced.
            audio, actual_format = _convert_audio(audio, resp_format)
            mime = _FORMAT_MIME.get(actual_format, 'audio/mpeg')
            log.info("OpenAI TTS OK: provider=%s voice=%s chars=%d size=%d fmt=%s",
                     final_provider, final_voice, len(text), len(audio), actual_format)
            headers = _tts_headers(
                audio, provider, voice, final_provider, final_voice, len(text))
            headers['Content-Type'] = mime
            headers['X-TTS-Format'] = actual_format
            if stream_format == 'sse':
                sse_headers = {
                    'Cache-Control': 'no-cache',
                    'X-Accel-Buffering': 'no',
                    'X-TTS-Chars': str(len(text)),
                    'X-TTS-Format': actual_format,
                    **_tts_metadata_headers(
                        provider, voice, final_provider, final_voice),
                }

                def _buffered_sse_generate():
                    yield _openai_sse_delta(audio)
                    yield _openai_sse_done()

                return Response(
                    _buffered_sse_generate(),
                    mimetype='text/event-stream',
                    headers=sse_headers,
                )
            return Response(audio, mimetype=mime, headers=headers)
        return _error_response(
            f'TTS failed: {error}', 500, 'server_error',
            headers=_tts_retry_headers())
    except Exception as e:
        log.error("openai_speech error: %s", e, exc_info=True)
        return _error_response(
            str(e), 500, 'server_error', headers=_tts_retry_headers())


@app.route('/v1/models', methods=['GET'])
def openai_models():
    """OpenAI-compatible models list."""
    created = int(_metrics.get('_start_time', time.time()))
    models = []
    for model in OPENAI_TTS_MODELS:
        models.append(_openai_model_record(model, created=created))
    return jsonify({
        'object': 'list',
        'data': models,
    })


def _openai_model_record(model, *, created=None):
    """Build one OpenAI model resource, including optional Provider metadata."""
    item = {
        'id': model,
        'object': 'model',
        'created': int(_metrics.get('_start_time', time.time()))
        if created is None else created,
        'owned_by': 'legado-tts-server',
    }
    provider = _openai_provider_for_model(model)
    if provider:
        item['provider'] = provider
    return item


@app.route('/v1/models/<path:model_id>', methods=['GET'])
def openai_model_retrieve(model_id):
    """Return one model resource for clients that validate model IDs."""
    model = _sanitize_voice(model_id)
    if model not in OPENAI_TTS_MODELS and not _openai_provider_for_model(model):
        return _error_response(
            f'Model {model} not found', 404, 'not_found_error')
    return jsonify(_openai_model_record(model))


@app.route('/v1/voices', methods=['GET'])
@app.route('/v1/audio/voices', methods=['GET'])
def openai_voices():
    """List provider voices in a client-friendly OpenAI-compatible shape.

    OpenAI's public API does not expose a voice catalog endpoint.  The
    provider-prefixed ``id`` values returned here can be copied directly into
    the standard ``voice`` request field (for example
    ``fishaudio:my-reference-id``).
    """
    requested = request.args.get('provider', '').strip().lower()
    if requested:
        provider = _OPENAI_VOICE_PROVIDER_ALIASES.get(requested, requested)
        if provider not in ALL_PROVIDERS:
            return _error_response(
                f'Unknown provider: {requested}', 400, 'invalid_request_error')
        providers = (provider,)
    else:
        providers = tuple(ALL_PROVIDERS)

    include_custom = _can_view_custom_voices()
    config = load_config()
    data = []
    for provider in providers:
        model = next(
            (model_id for model_id, model_provider in OPENAI_PROVIDER_MODELS.items()
             if model_provider == provider),
            'gpt-4o-mini-tts',
        )
        for voice in _voice_catalog(
                provider, config=config, include_custom=include_custom):
            raw_id = voice['id']
            voice_model = model
            if (provider == 'doubao'
                    and _doubao_model_for_voice(raw_id, config) == DOUBAO_V3_MODEL):
                voice_model = DOUBAO_V3_MODEL
            data.append({
                'id': f'{provider}:{raw_id}',
                'object': 'voice',
                'name': voice['name'],
                'provider': provider,
                'voice_id': raw_id,
                'model': voice_model,
                **({'custom': True} if voice.get('custom') else {}),
            })
    return jsonify({'object': 'list', 'data': data})


def _legado_engine_name(provider, voice):
    """Return a readable, stable provider/voice label for exported engines."""
    provider_name = _PROVIDER_DISPLAY_NAMES.get(provider, 'TTS')
    voice_name = next(
        (item['name'] for item in _voice_catalog(provider, include_custom=True)
         if item['id'] == voice),
        voice,
    )
    return f'{provider_name} - {voice_name}'


def _serialize_legado_config(config):
    """Serialize exports as strict, human-readable UTF-8 JSON."""
    return json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False)


def _build_legado_config(server, voice, rate, provider=None):
    """Build a Legado engine config without interpolating values into JSON."""
    body = {
        'text': '{{speakText}}',
        'voice': voice,
        'rate': '{{String(speakSpeed)}}' + rate,
    }
    if provider:
        body['provider'] = provider
    request_options = {
        'method': 'POST',
        'body': body,
        'headers': {'Content-Type': 'application/json'},
    }
    encoded_options = json.dumps(
        request_options, ensure_ascii=False, separators=(',', ':'))
    return {
        'concurrentRate': '0',
        'contentType': 'audio/mpeg',
        'name': _legado_engine_name(provider, voice),
        'url': f'{server}/speech/stream,{encoded_options}',
    }


def _legado_voice_and_provider(config):
    """Select the requested provider's configured voice for Legado exports."""
    requested_provider = _sanitize_voice(request.args.get('provider')).lower()
    if requested_provider and requested_provider not in ALL_PROVIDERS:
        return '', None, f'Unknown provider: {requested_provider}'

    raw_voice = request.args.get('voice')
    if raw_voice is None:
        voice, provider, provider_error = _configured_request_target(
            config, requested_provider)
        if provider_error:
            return voice, provider, provider_error
        private_voice = (
            provider in CUSTOM_VOICE_PROVIDERS
            and voice not in _PROVIDER_VOICE_IDS[provider]
            and not _can_view_custom_voices()
        )
        if private_voice:
            defaults = {
                'edge': EDGE_VOICES[0]['id'],
                'doubao': DOUBAO_VOICES[0]['id'],
                'tencent': TENCENT_VOICES[0]['id'],
                'xiaomi': XIAOMI_VOICES[0]['id'],
                'fishaudio': FISH_AUDIO_VOICES[0]['id'],
            }
            voice = defaults[provider]
        return voice, provider, None

    voice = _normalize_request_voice(raw_voice, requested_provider)
    provider, provider_error = _resolve_request_provider(
        voice, requested_provider)
    return voice, provider, provider_error


def _legado_server_url():
    """Resolve the public server origin for Legado exports."""
    explicit = request.args.get('server', '').strip().rstrip('/')
    if explicit:
        parsed = urlsplit(explicit)
        if (parsed.scheme in ('http', 'https')
                and parsed.netloc
                and not parsed.query
                and not parsed.fragment
                and not parsed.username
                and not parsed.password):
            return explicit
    detected = request.host_url.rstrip('/')
    proxy_trusted = getattr(request, '_proxy_trusted', False)
    peer_local = getattr(request, '_peer_is_local', False)
    if proxy_trusted or peer_local:
        proto = request.headers.get('X-Forwarded-Proto', '').split(',')[0].strip().lower()
        host = request.headers.get('X-Forwarded-Host', '').split(',')[0].strip() if proxy_trusted else ''
        if proto in ('http', 'https') or host:
            parsed = urlsplit(detected)
            scheme = proto if proto in ('http', 'https') else parsed.scheme
            netloc = host or parsed.netloc
            if (netloc and '/' not in netloc and '@' not in netloc
                    and not any(c.isspace() for c in netloc)):
                return f'{scheme}://{netloc}'
    return detected


@app.route('/api/legado/config', methods=['GET'])
def api_legado_config():
    """Generate Legado-compatible TTS engine configuration JSON.

    Query params:
        voice  - voice ID (default: current config)
        server - server URL (default: auto-detect from request)
    """
    config = load_config()
    voice, provider, provider_error = _legado_voice_and_provider(config)
    if provider_error:
        return _error_response(provider_error, 400, 'invalid_request_error')
    server = _legado_server_url()
    rate = request.args.get('rate', '+0%').strip()
    legado_cfg = _build_legado_config(server, voice, rate, provider)
    return Response(
        _serialize_legado_config(legado_cfg),
        content_type='application/json; charset=utf-8',
    )


@app.route('/api/legado/subscribe', methods=['GET'])
def api_legado_subscribe():
    """Generate a Legado network-importable subscription URL and payload.

    Usage: Paste the ?auto=true URL directly into Legado -> 朗读引擎 -> 网络导入.
    """
    if API_KEYS_REQUIRED:
        return _error_response(
            'API key authentication is enabled; use the Web UI to create a '
            'Legado JSON configuration with your client API key. '
            'Subscription URLs do not carry credentials.', 400)
    config = load_config()
    voice, provider, provider_error = _legado_voice_and_provider(config)
    if provider_error:
        return _error_response(provider_error, 400, 'invalid_request_error')
    server = _legado_server_url()
    rate = request.args.get('rate', '+0%').strip()
    legado_cfg = _build_legado_config(server, voice, rate, provider)
    encoded = base64.b64encode(
        _serialize_legado_config(legado_cfg).encode('utf-8')
    ).decode('ascii')
    subscribe_query = {'voice': voice, 'auto': 'true'}
    if provider:
        subscribe_query['provider'] = provider
    if request.args.get('rate', '').strip():
        subscribe_query['rate'] = rate
    if request.args.get('server', '').strip() and server != request.host_url.rstrip('/'):
        subscribe_query['server'] = server
    subscribe_url = f"{server}/api/legado/subscribe?{urlencode(subscribe_query)}"
    if request.args.get('auto') == 'true':
        if request.args.get('format') == 'base64':
            return Response(encoded, mimetype='text/plain')
        # Legado network import parses a JSON array (or object) directly;
        # returning raw base64 causes "格式不对" import failures.
        return Response(
            _serialize_legado_config([legado_cfg]),
            content_type='application/json; charset=utf-8',
            headers={'Cache-Control': 'no-store'},
        )
    return jsonify({'url': subscribe_url, 'config': legado_cfg, 'encoded': encoded})


@app.route('/')
@gzipped
def index():
    config = load_config()
    fallback = _fallback_policy(config)
    def _text_value(key, default=''):
        value = config.get(key, default)
        return value if isinstance(value, str) else default

    doubao_voice = _text_value('default_voice', DEFAULT_CONFIG['default_voice'])
    fishaudio_voice = _text_value(
        'fishaudio_voice', DEFAULT_CONFIG['fishaudio_voice'])
    doubao_voice_is_custom = (
        _is_valid_provider_voice('doubao', doubao_voice)
        and doubao_voice not in _PROVIDER_VOICE_IDS['doubao']
    )
    fishaudio_voice_is_custom = (
        _is_valid_provider_voice('fishaudio', fishaudio_voice, config)
        and fishaudio_voice not in _PROVIDER_VOICE_IDS['fishaudio']
    )
    initial_doubao_voice = (
        DOUBAO_VOICES[0]['id']
        if ADMIN_TOKEN and doubao_voice_is_custom else doubao_voice
    )
    initial_fishaudio_voice = (
        FISH_AUDIO_DEFAULT_VOICE
        if ADMIN_TOKEN and fishaudio_voice_is_custom else fishaudio_voice
    )
    initial_state = {
        'version': __version__,
        'provider': _text_value('provider', 'edge'),
        'voices': {
            'doubao': initial_doubao_voice,
            'tencent': _text_value('tencent_voice', DEFAULT_CONFIG['tencent_voice']),
            'edge': _text_value('edge_voice', DEFAULT_CONFIG['edge_voice']),
            'xiaomi': _text_value('xiaomi_voice', DEFAULT_CONFIG['xiaomi_voice']),
            'fishaudio': initial_fishaudio_voice,
        },
        'doubaoVoiceIsCustom': doubao_voice_is_custom and not ADMIN_TOKEN,
        'doubaoModel': 'auto' if ADMIN_TOKEN else _text_value('doubao_model', 'auto'),
        # Credential/reference details are hydrated through the authenticated
        # config endpoint when protection is enabled, never embedded anonymously.
        'fishaudioReferenceId': '' if ADMIN_TOKEN else _text_value('fishaudio_reference_id'),
        'customVoices': (
            {provider: [] for provider in CUSTOM_VOICE_PROVIDERS}
            if ADMIN_TOKEN else _custom_voice_library(config)
        ),
        'providerStatus': {} if ADMIN_TOKEN else _provider_status(config),
        'configuredFields': {} if ADMIN_TOKEN else _configured_fields(config),
        'fallbackEnabled': fallback['enabled'],
        'fallbackVoice': fallback['voice'],
        'fallbackRetryCount': fallback['retry_count'],
        'fallbackRetryDelayMs': fallback['retry_delay_ms'],
        'adminProtected': bool(ADMIN_TOKEN),
        'apiKeysRequired': bool(API_KEYS_REQUIRED),
    }
    return render_template(
        'index.html',
        version=__version__,
        admin_protected=bool(ADMIN_TOKEN),
        initial_state=initial_state,
    )


@app.route('/favicon.ico')
def favicon():
    """Avoid a noisy browser 404; the actual icon is embedded in the page."""
    return Response(status=204, headers={'Cache-Control': 'public, max-age=604800'})

@app.route('/api/speech/batch', methods=['POST'])
@gzipped
def batch_speech():
    """Batch TTS endpoint. Synthesize multiple texts in one request.

    POST /api/speech/batch
    {
        "voice": "zh-CN-XiaoxiaoNeural",  // optional; saved default when omitted
        "rate": "0%",                     // optional: +/- percentage
        "texts": ["text1", "text2", ...],   // required: array of texts
        "response_format": "mp3"           // optional: mp3/wav/ogg
    }

    Returns:
    {
        "results": [
            {"text": "text1", "audio": "base64_audio_data", "error": null},
            {"text": "text2", "audio": null, "error": "error message"}
        ]
    }
    """
    try:
        client_ip = request.remote_addr or 'unknown'
        if _check_rate_limit(client_ip):
            return _error_response('Rate limit exceeded', 429, 'rate_limit_error',
                                   headers={'Retry-After': '60'})
        key_err = _check_api_key()
        if key_err:
            return key_err

        data = request.get_json(silent=True) or {}
        texts = data.get('texts', [])
        if not isinstance(texts, list) or len(texts) == 0:
            return _error_response('Missing or invalid texts array', 400, 'invalid_request_error')
        if len(texts) > BATCH_MAX_TEXTS:
            return _error_response(f'Maximum {BATCH_MAX_TEXTS} texts per batch request',
                                   400, 'invalid_request_error')
        for t in texts:
            if isinstance(t, str) and len(t) > MAX_TEXT_LENGTH:
                return _error_response(f'Text too long: "{str(t)[:50]}..."',
                                       400, 'invalid_request_error')

        rate = str(data.get('rate', '0%')).strip()
        resp_format = str(data.get('response_format', 'mp3')).strip().lower()
        if resp_format not in _FORMAT_MIME:
            resp_format = 'mp3'

        voice, provider, target_error = _request_target(data)
        if target_error:
            return _error_response(
                target_error, 400, 'invalid_request_error')

        # Check daily quota (estimate total chars)
        total_input_chars = sum(len(str(t or '')) for t in texts)
        request._tts_provider = provider
        request._tts_voice = voice
        request._tts_chars = total_input_chars
        quota_err = _check_daily_quota(client_ip, total_input_chars)
        if quota_err:
            return quota_err

        pct = parse_rate(rate)
        results = []
        # Chars synthesized, keyed by the (provider, voice) that actually did the
        # work — a mid-batch fallback must not be attributed to the requested
        # provider, and earlier successes must not be attributed to the fallback.
        chars_by_target = {}

        for text in texts:
            retry_before = getattr(request, '_tts_retry_count', 0)
            if not isinstance(text, str):
                results.append({'text': text, 'audio': None,
                                'error': 'Text is None' if text is None else 'Text must be a string',
                                'retry_count': 0, 'fallback': False})
                continue
            text = text.strip()
            if not text:
                results.append({'text': text, 'audio': None, 'error': 'Empty text',
                                'retry_count': 0, 'fallback': False})
                continue
            try:
                audio, error, actual_provider, actual_voice = dispatch(provider, text, voice, pct)
                item_retries = getattr(request, '_tts_retry_count', 0) - retry_before
                if audio:
                    target = (actual_provider or provider, actual_voice or voice)
                    item_fallback = target != (provider, voice)
                    chars_by_target[target] = chars_by_target.get(target, 0) + len(text)
                    audio, actual_format = _convert_audio(audio, resp_format)
                    results.append({'text': text, 'audio': base64.b64encode(audio).decode('utf-8'),
                                    'error': None, 'provider': actual_provider or provider,
                                    'voice': actual_voice or voice, 'format': actual_format,
                                    'requested_provider': provider, 'requested_voice': voice,
                                    'retry_count': item_retries, 'fallback': item_fallback})
                else:
                    results.append({'text': text, 'audio': None, 'error': error,
                                    'retry_count': item_retries, 'fallback': False})
            except Exception as e:
                log.error("batch item failed: %s", e, exc_info=True)
                results.append({
                    'text': text, 'audio': None, 'error': str(e),
                    'retry_count': getattr(request, '_tts_retry_count', 0) - retry_before,
                    'fallback': False,
                })

        for (stats_provider, stats_voice), nchars in chars_by_target.items():
            update_stats(nchars, stats_provider, voice=stats_voice)

        response = jsonify({
            'results': results,
            'retry_count': getattr(request, '_tts_retry_count', 0),
            'fallback_count': sum(bool(item.get('fallback')) for item in results),
        })
        response.headers.update(_tts_retry_headers())
        if any(item.get('fallback') for item in results):
            response.headers['X-TTS-Fallback'] = 'true'
        return response
    except Exception as e:
        log.error("batch_speech error: %s", e, exc_info=True)
        return _error_response(
            str(e), 500, 'server_error', headers=_tts_retry_headers())


_shutdown_done = False


def _graceful_shutdown():
    """Flush pending state and clean up on shutdown. Idempotent."""
    global _shutdown_done
    if _shutdown_done:
        return
    _shutdown_done = True
    log.info("Shutting down gracefully...")
    # Note: stats are written synchronously by update_stats() on every request,
    # so there is nothing to flush here. Previously this stamped a
    # '_last_shutdown' key into STATS_FILE, which polluted the provider-keyed
    # structure that /api/stats and load_stats() iterate over.
    # Close SSE subscribers
    with _sse_lock:
        for subscriber in _sse_subscribers:
            subscriber.close()
    # Flush edge executor
    _shutdown_edge_executor()
    log.info("Shutdown complete.")

atexit.register(_graceful_shutdown)


def _signal_handler(sig, frame):
    log.info("Received signal %s, shutting down...", sig)
    _graceful_shutdown()
    raise SystemExit(0)


# Install handlers unconditionally so SSE subscribers are released under
# gunicorn too, but never clobber a handler the WSGI server already set.
for _sig in (signal.SIGTERM, signal.SIGINT):
    try:
        if signal.getsignal(_sig) in (signal.SIG_DFL, signal.default_int_handler):
            signal.signal(_sig, _signal_handler)
    except (ValueError, OSError, AttributeError):
        pass  # not the main thread, or platform lacks the signal


if __name__ == '__main__':
    os.makedirs(os.path.dirname(CONFIG_FILE) or '.', exist_ok=True)
    port = int(os.environ.get('PORT', '80'))
    log.info("Legado TTS Server v%s starting on port %d", __version__, port)
    log.info("Config: %s | Stats: %s", CONFIG_FILE, STATS_FILE)
    log.info("FFmpeg: %s | Admin: %s", _FFMPEG_AVAILABLE, bool(ADMIN_TOKEN))
    if not ADMIN_TOKEN:
        log.warning(
            "ADMIN_TOKEN is not set; direct clients without an Origin header can access "
            "admin APIs. Set a strong token before exposing this service to a network.")
    log.info("Rate limit: %d RPM | Cache: %d entries", RATE_LIMIT_RPM, AUDIO_CACHE_SIZE)
    app.run(host='0.0.0.0', port=port, threaded=True)
