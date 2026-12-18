"""Offline test of backend/llm.py: configuration, OpenAI-compatible request, Anthropic SDK call (both mocked).
Run from repo root: python tests/test_llm.py"""
import io, json, sys, tempfile, types, urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from linkreview import llm

with tempfile.TemporaryDirectory() as d:
    f = Path(d) / 'llm.toml'
    f.write_text('[llm]\nprovider = "huggingface"\nmodel = "m1"\ntemperature = 0.2\n')
    cfg = llm.load_config(f, env={})
    assert (cfg['base_url'], cfg['api_key_env'], cfg['temperature'], cfg['max_tokens']) == \
        ('https://router.huggingface.co/v1', 'HF_TOKEN', 0.2, 4096)
    cfg2 = llm.load_config(f, env={'LLM_MODEL': 'm2', 'LLM_PROVIDER': 'ollama'})    # environment wins over the file
    assert (cfg2['model'], cfg2['base_url']) == ('m2', 'http://localhost:11434/v1')
    for env in [{}, {'LLM_PROVIDER': 'nope', 'LLM_MODEL': 'x'}, {'LLM_PROVIDER': 'custom', 'LLM_MODEL': 'x'}]:
        try:
            llm.load_config(Path(d) / 'missing.toml', env=env); raise AssertionError(env)
        except llm.LLMError:
            pass

# OpenAI-compatible: URL, auth header, body, reply; the key never appears in status()
sent = {}
def fake_urlopen(req, timeout):
    sent.update(url=req.full_url, auth=req.get_header('Authorization'), body=json.loads(req.data))
    return io.BytesIO(json.dumps({'choices': [{'message': {'content': 'OK'}}]}).encode())
with mock.patch.dict('os.environ', {'HF_TOKEN': 'secret-token'}), mock.patch('urllib.request.urlopen', fake_urlopen):
    assert llm.complete('hi', system='be brief', cfg=cfg) == 'OK'
    assert 'secret-token' not in json.dumps(llm.status(cfg)) and llm.status(cfg)['api_key_set'] is True
assert sent == {'url': 'https://router.huggingface.co/v1/chat/completions', 'auth': 'Bearer secret-token',
                'body': {'model': 'm1', 'max_tokens': 4096, 'temperature': 0.2,
                         'messages': [{'role': 'system', 'content': 'be brief'}, {'role': 'user', 'content': 'hi'}]}}
# schema: sent as response_format; a server answering 400 is asked again without; info has model, tokens, time
calls = []
def schema_urlopen(req, timeout):
    body = json.loads(req.data); calls.append('response_format' in body)
    if 'response_format' in body and len(calls) > 1:
        raise urllib.error.HTTPError(req.full_url, 400, 'bad', {}, io.BytesIO(b'response_format not supported'))
    return io.BytesIO(json.dumps({'model': 'served-m', 'usage': {'prompt_tokens': 10, 'completion_tokens': 3},
                                  'choices': [{'message': {'content': '{"qid": "NONE"}'}}]}).encode())
sch = {'type': 'object', 'properties': {'qid': {'enum': ['Q1', 'NONE']}}}
with mock.patch.dict('os.environ', {'HF_TOKEN': 't'}), mock.patch('urllib.request.urlopen', fake_urlopen):
    llm.complete('hi', cfg={**cfg, 'extra': {'chat_template_kwargs': {'enable_thinking': False}}})
    assert sent['body']['chat_template_kwargs'] == {'enable_thinking': False}
with mock.patch.dict('os.environ', {'HF_TOKEN': 't'}), mock.patch('urllib.request.urlopen', schema_urlopen):
    info = {}
    llm.complete('hi', cfg=cfg, schema=sch, info=info)
    assert calls == [True] and info['schema'] == 'sent' and info['model'] == 'served-m' and info['prompt_tokens'] == 10 and 'seconds' in info
    info = {}
    llm.complete('hi', cfg=cfg, schema=sch, info=info)
    assert calls == [True, True, False] and info['schema'] == 'rejected by the server', (calls, info)
with mock.patch.dict('os.environ', {}, clear=True):
    try:
        llm.complete('hi', cfg=cfg); raise AssertionError('missing key accepted')
    except llm.LLMError as e:
        assert 'HF_TOKEN' in str(e)

# Anthropic through the SDK (fake module): fallbacks for models that support them, text blocks joined
calls = []
class Msgs:
    def create(self, **kw):
        calls.append(kw)
        return types.SimpleNamespace(stop_reason='end_turn', content=[types.SimpleNamespace(type='thinking'),
                                                                      types.SimpleNamespace(type='text', text='OK')])
client = types.SimpleNamespace(messages=Msgs(), beta=types.SimpleNamespace(messages=Msgs()))
fake = types.SimpleNamespace(Anthropic=lambda **kw: client, APIConnectionError=type('E1', (Exception,), {}),
                             APIStatusError=type('E2', (Exception,), {}))
with mock.patch.dict('sys.modules', {'anthropic': fake}):
    a = llm.load_config(Path('/nonexistent'), env={'LLM_PROVIDER': 'anthropic', 'LLM_MODEL': 'claude-opus-5-5'})
    assert llm.complete('hi', system='s', cfg=a) == 'OK'
    assert calls[-1]['fallbacks'] == 'default' and calls[-1]['system'] == 's' and 'temperature' not in calls[-1]
    a['model'] = 'claude-haiku-5-5'
    llm.complete('hi', cfg=a)
    assert 'fallbacks' not in calls[-1] and 'system' not in calls[-1]
print('ok')
