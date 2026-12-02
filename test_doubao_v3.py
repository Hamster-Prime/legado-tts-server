"""Doubao Seed TTS 3.0 HTTP/JSONL contract (no network or credentials)."""
import base64
import copy
import json
import uuid

import pytest
import requests

import app as server


VOICE = 'multi_female_tuanzi_v3_uranus_bigtts'
CONFIG = {'doubao_api_key': 'offline-test-key'}
FINAL = {'event': 'final', 'is_final': True, 'reason': 'TTS_STREAM_FINAL_REASON_CLOSED'}


def jsonl(*events):
    return b''.join((json.dumps(event, ensure_ascii=False) + '\n').encode() for event in events)


def audio(data):
    return {'event': 'audio', 'audio': base64.b64encode(data).decode('ascii')}


class ChunkTransport:
    """Drive the real requests.Response.iter_lines with arbitrary HTTP chunks."""
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.closed = False

    def stream(self, amt, decode_content=True):
        yield from self.chunks

    def close(self):
        self.closed = True

    release_conn = close


def http_response(chunks, status=200):
    response = requests.Response()
    response.status_code = status
    response.encoding = 'utf-8'
    response.headers['Content-Type'] = 'text/plain; charset=utf-8' if status == 200 else 'application/json'
    response.raw = ChunkTransport(chunks)
    return response


def install_response(monkeypatch, chunks, status=200):
    response = http_response(chunks, status)
    requests_sent = []

    def post(url, **kwargs):
        requests_sent.append((url, kwargs))
        return response

    monkeypatch.setattr(server._http_session, 'post', post)
    return requests_sent, response.raw


def test_v3_request_and_incremental_jsonl_decoding(monkeypatch):
    part1 = jsonl({'event': 'ready', 'session_id': 'session'}, audio(b'one'))
    part2 = jsonl({'event': 'alignment', 'text': '你好', 'words': []}, audio(b'two'), FINAL)
    split = part2.index('你'.encode()) + 1  # one HTTP chunk ends mid-UTF-8 character
    consumed = []

    def chunks():
        yield part1[:-5]  # partial JSON line
        yield part1[-5:] + part2[:split]  # end of audio plus part of next event
        consumed.append('tail')
        yield part2[split:]  # several events in a single read

    sent, transport = install_response(monkeypatch, chunks())
    stream = server.stream_doubao_v3('阅读测试', 'custom:旁白/one', speech_rate=20,
                                     section_id='same-context', config=CONFIG)
    assert next(stream) == b'one'
    assert not consumed  # a streaming response must not be buffered to EOF
    assert list(stream) == [b'two']
    assert transport.closed
    (url, request), = sent
    assert url == 'https://voice.cn-beijing.volces.com/api/v3/text-to-speech/custom%3A%E6%97%81%E7%99%BD%2Fone/streaming'
    assert request['stream'] is True
    headers = request['headers']
    assert headers['X-Api-Key'] == CONFIG['doubao_api_key']
    assert headers['Content-Type'] == 'application/json'
    uuid.UUID(headers['X-Request-Id'])
    assert 'X-Api-Resource-Id' not in headers and 'X-Api-Request-Id' not in headers
    body = request['json']
    assert body['text'] == '阅读测试' and body['session_id'] == 'same-context'
    assert body['model_id'] == 'doubao-seed-tts-3.0'
    assert body['output_format'] == {'format': 'mp3', 'sample_rate': 24000, 'bit_rate': 64000}
    assert body['voice_settings']['speed'] == pytest.approx(1.2)
    assert 'req_params' not in body and 'speaker' not in body


@pytest.mark.parametrize('chunk', [
    jsonl(audio(b'cut-short')),  # truncated stream, not a success
    jsonl(audio(b'partial'), {'event': 'final', 'is_final': True, 'reason': 'ABORTED'}),
    jsonl(audio(b'partial'), {**FINAL, 'is_final': False}),
    jsonl(FINAL),  # no audio
    jsonl({'event': 'audio', 'audio': '%$#'}, FINAL),
    b'broken json\n',
])
def test_v3_invalid_stream_fails_and_closes(monkeypatch, chunk):
    _, transport = install_response(monkeypatch, [chunk])
    with pytest.raises(server.ProviderStreamError):
        list(server.stream_doubao_v3('错误测试', VOICE, config=CONFIG))
    assert transport.closed


@pytest.mark.parametrize(('status', 'code', 'error_type', 'retryable'), [
    (403, 'voice_access_denied', 'authorization_error', False),
    (200, 'rate_limit_exceeded', 'rate_limit_error', True),
])
def test_v3_provider_error(monkeypatch, status, code, error_type, retryable):
    error = {'type': error_type, 'code': code, 'message': 'upstream detail',
             'param': None, 'request_id': 'upstream-test-id'}
    _, transport = install_response(monkeypatch, [jsonl({'event': 'error', 'error': error})], status)
    with pytest.raises(server.ProviderStreamError, match=code) as exc:
        list(server.stream_doubao_v3('错误测试', VOICE, config=CONFIG))
    assert exc.value.retryable is retryable
    assert transport.closed


@pytest.mark.parametrize(('rate', 'speed'), [(-75, 0.5), (0, 1.0), (50, 1.5), (300, 2.0)])
def test_v3_speed_mapping_and_expression(monkeypatch, rate, speed):
    sent, _ = install_response(monkeypatch, [jsonl(audio(b'mp3'), FINAL)])
    list(server.stream_doubao_v3('参数测试', VOICE, speech_rate=rate,
                                 style='温柔自然', volume='+25%', config=CONFIG))
    settings = sent[0][1]['json']['voice_settings']
    assert settings['speed'] == speed
    assert settings['volume'] == 1.25
    assert settings['instructions'] == ['温柔自然']
    assert 'pitch' not in settings


@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.setattr(server, 'CONFIG_FILE', str(tmp_path / 'config.json'))
    monkeypatch.setattr(server, 'STATS_FILE', str(tmp_path / 'stats.json'))
    monkeypatch.setattr(server, 'ADMIN_TOKEN', '')
    monkeypatch.setattr(server, 'API_KEYS_REQUIRED', False)
    monkeypatch.setattr(server, 'RATE_LIMIT_RPM', 0)
    monkeypatch.setattr(server, 'FALLBACK_TO_EDGE', False)
    monkeypatch.setitem(server.app.config, 'TESTING', True)
    config = copy.deepcopy(server.DEFAULT_CONFIG)
    config.update({'provider': 'doubao', 'doubao_api_key': CONFIG['doubao_api_key'],
                   'default_voice': VOICE, 'fallback_enabled': False,
                   'fallback_retry_count': 0})
    server.save_config(config)
    server._cache_clear()
    yield server.app.test_client()
    server._cache_clear()


@pytest.mark.parametrize(('endpoint', 'body'), [
    ('/speech/stream', {'text': '入口测试', 'voice': VOICE, 'rate': '+20%', 'style': '温柔自然'}),
    ('/v1/audio/speech', {'input': '入口测试', 'model': 'doubao-seed-tts-3.0',
                           'voice': VOICE, 'speed': 1.2, 'instructions': '温柔自然'}),
])
def test_v3_public_endpoints(configured, monkeypatch, endpoint, body):
    sent, transport = install_response(monkeypatch, [jsonl(audio(b'first'), audio(b'second'), FINAL)])
    result = configured.post(endpoint, json=body)
    assert result.status_code == 200
    assert result.data == b'firstsecond'
    assert result.headers['X-TTS-Provider'] == 'doubao'
    assert result.headers['X-TTS-Voice'] == VOICE
    assert result.headers['Content-Type'] == 'audio/mpeg'
    assert 'Content-Length' not in result.headers
    assert transport.closed
    body = sent[0][1]['json']
    assert body['model_id'] == 'doubao-seed-tts-3.0'
    assert body['voice_settings']['instructions'] == ['温柔自然']
    assert body['voice_settings']['speed'] == pytest.approx(1.2)


@pytest.mark.parametrize(('model', 'voice'), [
    ('doubao-seed-tts-3.0', 'zh_female_cancan_uranus_bigtts'),
    ('doubao-seed-tts-3.0', 'en_male_tim_uranus_bigtts'),
    ('seed-tts-2.0', VOICE),
])
def test_openai_rejects_voice_from_other_model_generation(configured, monkeypatch, model, voice):
    def unexpected_network(*args, **kwargs):
        pytest.fail('a model/voice mismatch must fail before contacting upstream')
    monkeypatch.setattr(server._http_session, 'post', unexpected_network)
    result = configured.post('/v1/audio/speech', json={'input': '版本测试', 'model': model, 'voice': voice})
    assert result.status_code == 400


def test_openai_v3_default_voice(configured, monkeypatch):
    config = server.load_config()
    config['default_voice'] = 'zh_female_cancan_uranus_bigtts'
    server.save_config(config)
    sent, _ = install_response(monkeypatch, [jsonl(audio(b'v3-default'), FINAL)])
    result = configured.post('/v1/audio/speech', json={'model': 'seed-tts-3.0', 'input': '默认音色'})
    assert result.status_code == 200 and result.data == b'v3-default'
    assert result.headers['X-TTS-Voice'] == VOICE
    assert VOICE in sent[0][0]


@pytest.mark.parametrize('saved_model', ['auto', 'doubao-seed-tts-3.0'])
def test_custom_voice_model_choice_isolates_cached_audio(configured, monkeypatch, saved_model):
    config = server.load_config()
    config['doubao_model'] = saved_model
    server.save_config(config)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if '/text-to-speech/' in url:
            events = [audio(b'new-model'), FINAL]
        else:
            events = [{'code': 0, 'data': base64.b64encode(b'old-model').decode()}, {'code': 20000000}]
        return http_response([jsonl(*events)])

    monkeypatch.setattr(server._http_session, 'post', post)
    for model, expected in [('seed-tts-2.0', b'old-model'), ('doubao-seed-tts-3.0', b'new-model'),
                            ('seed-tts-2.0', b'old-model'), ('seed-tts-3.0', b'new-model')]:
        result = configured.post('/v1/audio/speech', json={
            'model': model, 'voice': 'S_same_narrator', 'input': '相同的文本'})
        assert result.status_code == 200
        assert result.data == expected
    assert len(calls) == 2


def test_custom_voice_generation_setting_is_validated_and_used(configured, monkeypatch):
    invalid = configured.post('/api/config', json={'doubao_model': 'imaginary-model'})
    assert invalid.status_code == 400
    saved = configured.post('/api/config', json={'doubao_model': 'doubao-seed-tts-3.0',
                                                 'default_voice': 'S_clone_narrator'})
    assert saved.status_code == 200
    assert configured.get('/api/config').get_json()['doubao_model'] == 'doubao-seed-tts-3.0'
    sent, _ = install_response(monkeypatch, [jsonl(audio(b'clone'), FINAL)])
    result = configured.post('/speech/stream', json={'text': '复刻音色', 'provider': 'doubao'})
    assert result.status_code == 200 and result.data == b'clone'
    assert '/S_clone_narrator/streaming' in sent[0][0]


def test_v3_audio_stream_failure_does_not_publish_partial_cache(configured, monkeypatch):
    sent, transport = install_response(monkeypatch, [jsonl(audio(b'partial'))])
    result = configured.post('/speech/stream', json={'voice': VOICE, 'text': '截断测试'}, buffered=False)
    assert result.status_code == 200
    with pytest.raises(server.ProviderStreamError):
        b''.join(result.response)
    result.close()
    assert len(sent) == 1
    assert transport.closed
    assert server._cache_get(server._cache_key('doubao', '截断测试', VOICE, 0)) is None


def test_v3_long_text_keeps_context_within_upstream_limit(configured, monkeypatch):
    monkeypatch.setattr(server, 'CHUNK_SIZE', 12000)
    text = '长' * 20050
    sent = []

    def post(url, **kwargs):
        sent.append(kwargs['json'])
        return http_response([jsonl(audio(b'part'), FINAL)])

    monkeypatch.setattr(server._http_session, 'post', post)
    assert list(server._iter_provider_stream('doubao', text, VOICE, 0, None, '+0%', '+0Hz',
                                             server.load_config())) == [b'part'] * 3
    assert ''.join(body['text'] for body in sent) == text
    assert max(len(body['text']) for body in sent) <= 10000
    assert len({body['session_id'] for body in sent}) == 1
    uuid.UUID(sent[0]['session_id'])


def test_v3_missing_key_never_contacts_upstream(monkeypatch):
    def unexpected_network(*args, **kwargs):
        pytest.fail('missing credentials must fail before contacting upstream')
    monkeypatch.setattr(server._http_session, 'post', unexpected_network)
    with pytest.raises(server.ProviderStreamError, match='API Key'):
        list(server.stream_doubao_v3('鉴权测试', VOICE, config={}))


def test_explicit_v3_multichunk_stream_keeps_config_snapshot_after_context(configured, monkeypatch):
    """A response generator may run after Flask teardown; retain the 3.0 selection."""
    voice = 'S_clone_narrator'
    text = '分段' * 1200
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs['json']))
        return http_response([jsonl(audio(b'v3-part'), FINAL)])

    monkeypatch.setattr(server._http_session, 'post', post)
    monkeypatch.setattr(server, 'CHUNK_SIZE', 1000)
    response = configured.post('/v1/audio/speech', json={'model': 'doubao-seed-tts-3.0',
                                                        'input': text, 'voice': voice}, buffered=False)
    assert response.status_code == 200
    assert not server.has_request_context()
    assert len(calls) == 1  # later chunks are synthesized outside the request context
    assert b''.join(response.response) == b'v3-part' * 3
    assert len(calls) == 3
    assert all('/text-to-speech/' in url for url, _ in calls)
    assert len({body['session_id'] for _, body in calls}) == 1
    response.close()


def test_openai_v3_sse_emits_audio_delta_and_done(configured, monkeypatch):
    install_response(monkeypatch, [jsonl(audio(b'sse-audio'), FINAL)])
    result = configured.post('/v1/audio/speech', json={
        'model': 'doubao-seed-tts-3.0', 'voice': VOICE, 'input': 'SSE 测试',
        'stream_format': 'sse', 'instructions': '热情自然',
    })
    assert result.status_code == 200
    assert result.content_type.startswith('text/event-stream')
    events = [json.loads(line[6:]) for line in result.data.decode().splitlines() if line.startswith('data: ')]
    assert events[0]['type'] == 'speech.audio.delta'
    assert base64.b64decode(events[0]['audio']) == b'sse-audio'
    assert events[-1]['type'] == 'speech.audio.done'


def test_v3_preview_uses_jsonl_stream(configured, monkeypatch):
    sent, _ = install_response(monkeypatch, [jsonl({'event': 'ready'}, audio(b'preview'), FINAL)])
    result = configured.post('/api/tts/preview', json={'provider': 'doubao', 'voice': VOICE})
    assert result.status_code == 200
    body = result.get_json()
    assert base64.b64decode(body['audio']) == b'preview'
    assert body['provider'] == 'doubao' and body['voice'] == VOICE
    assert sent[0][1]['json']['model_id'] == 'doubao-seed-tts-3.0'


def test_v3_batch_returns_each_audio_as_base64(configured, monkeypatch):
    responses = iter([jsonl(audio(b'one'), FINAL), jsonl(audio(b'two'), FINAL)])
    sent = []

    def post(url, **kwargs):
        sent.append(kwargs['json'])
        return http_response([next(responses)])

    monkeypatch.setattr(server._http_session, 'post', post)
    result = configured.post('/api/speech/batch', json={
        'provider': 'doubao', 'voice': VOICE, 'texts': ['第一段', '第二段']})
    assert result.status_code == 200
    rows = result.get_json()['results']
    assert [base64.b64decode(row['audio']) for row in rows] == [b'one', b'two']
    assert all(body['model_id'] == 'doubao-seed-tts-3.0' for body in sent)


def test_v3_buffered_chunks_do_not_reuse_audio_from_another_context(configured, monkeypatch):
    monkeypatch.setattr(server, 'CHUNK_SIZE', 4)
    sent = []
    outputs = iter([b'standalone', b'first', b'in-context', b'another-first', b'another-context'])

    def post(url, **kwargs):
        sent.append(kwargs['json'])
        return http_response([jsonl(audio(next(outputs)), FINAL)])

    monkeypatch.setattr(server._http_session, 'post', post)
    assert server._dispatch_impl('doubao', '丁戊己。', VOICE, 0) == (b'standalone', None)
    assert server._dispatch_impl('doubao', '甲乙丙。丁戊己。', VOICE, 0) == (b'firstin-context', None)
    # The complete utterance is safely cached; its context-sensitive pieces are not.
    assert server._dispatch_impl('doubao', '甲乙丙。丁戊己。', VOICE, 0) == (b'firstin-context', None)
    assert server._dispatch_impl('doubao', '庚辛壬。丁戊己。', VOICE, 0) == (b'another-firstanother-context', None)
    assert len(sent) == 5
    assert sent[1]['session_id'] == sent[2]['session_id']
    assert sent[3]['session_id'] == sent[4]['session_id']
    assert len({body['session_id'] for body in sent}) == 3


def test_v3_buffered_retry_restarts_all_chunks_in_a_new_session(configured, monkeypatch):
    monkeypatch.setattr(server, 'CHUNK_SIZE', 4)
    config = server.load_config()
    config.update(fallback_retry_count=1, fallback_retry_delay_ms=0)
    server.save_config(config)
    sent = []
    responses = iter([
        jsonl(audio(b'discard-first'), FINAL),
        jsonl(audio(b'discard-partial')),  # disconnect after audio, without final
        jsonl(audio(b'retry-first'), FINAL),
        jsonl(audio(b'retry-last'), FINAL),
    ])

    def post(url, **kwargs):
        sent.append(kwargs['json'])
        return http_response([next(responses)])

    monkeypatch.setattr(server._http_session, 'post', post)
    result = configured.post('/api/speech/batch', json={'texts': ['甲乙丙。丁戊己。'], 'voice': VOICE})
    assert result.status_code == 200
    (row,) = result.get_json()['results']
    assert base64.b64decode(row['audio']) == b'retry-firstretry-last'
    assert row['retry_count'] == 1
    assert [body['text'] for body in sent] == ['甲乙丙。', '丁戊己。'] * 2
    first, second, third, fourth = [body['session_id'] for body in sent]
    assert first == second and third == fourth and first != third
