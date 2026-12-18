"""Provider-independent access to a large language model (LLM), configured outside the code.

Works with
  - any server that speaks the OpenAI-compatible chat API: local (Ollama, LM Studio, llama.cpp, vLLM), Hugging Face
    Inference Providers, and commercial services (OpenAI, Mistral, OpenRouter, Google Gemini, ...);
  - Anthropic (Claude) through the official SDK (`pip install anthropic`, loaded only for this provider).

Configuration, first match wins:
  1. environment: LLM_PROVIDER, LLM_MODEL, LLM_BASE_URL, LLM_API_KEY_ENV, LLM_MAX_TOKENS, LLM_TEMPERATURE, LLM_TIMEOUT
  2. TOML file: $LLM_CONFIG, default config/llm.toml (git-ignored; template: config/llm.example.toml)
  3. the provider preset (base URL, name of the key variable)
API keys are read only from the environment variable named by api_key_env; they are never stored in a file here.

    python -m linkbridge.llm providers      # presets
    python -m linkbridge.llm status         # active configuration (without the key)
    python -m linkbridge.llm check          # one short request to the configured model
"""
import json, os, sys, time, tomllib, urllib.error, urllib.request
from pathlib import Path

# OpenAI-compatible presets: base URL and the environment variable that holds the key ('' = no key needed)
PRESETS = {
    'ollama':      {'base_url': 'http://localhost:11434/v1', 'api_key_env': ''},
    'lmstudio':    {'base_url': 'http://localhost:1234/v1', 'api_key_env': ''},
    'llamacpp':    {'base_url': 'http://localhost:8080/v1', 'api_key_env': ''},
    'vllm':        {'base_url': 'http://localhost:8000/v1', 'api_key_env': ''},
    'huggingface': {'base_url': 'https://router.huggingface.co/v1', 'api_key_env': 'HF_TOKEN'},
    'openai':      {'base_url': 'https://api.openai.com/v1', 'api_key_env': 'OPENAI_API_KEY'},
    'mistral':     {'base_url': 'https://api.mistral.ai/v1', 'api_key_env': 'MISTRAL_API_KEY'},
    'openrouter':  {'base_url': 'https://openrouter.ai/api/v1', 'api_key_env': 'OPENROUTER_API_KEY'},
    'gemini':      {'base_url': 'https://generativelanguage.googleapis.com/v1beta/openai', 'api_key_env': 'GEMINI_API_KEY'},
    'custom':      {'base_url': '', 'api_key_env': 'LLM_API_KEY'},   # any other OpenAI-compatible server: set base_url
    'anthropic':   {'base_url': '', 'api_key_env': 'ANTHROPIC_API_KEY'},   # official SDK; base_url optional
}
DEFAULTS = {'max_tokens': 4096, 'timeout': 120}
ENV = {'provider': 'LLM_PROVIDER', 'model': 'LLM_MODEL', 'base_url': 'LLM_BASE_URL', 'api_key_env': 'LLM_API_KEY_ENV',
       'max_tokens': 'LLM_MAX_TOKENS', 'temperature': 'LLM_TEMPERATURE', 'timeout': 'LLM_TIMEOUT'}
# Claude models that accept server-side refusal fallbacks (fallbacks="default")
ANTHROPIC_FALLBACK_MODELS = {'claude-fable-5-2', 'claude-fable-5-1', 'claude-opus-5-5', 'claude-opus-5', 'claude-sonnet-5-5'}


class LLMError(Exception):
    pass


def load_config(path=None, env=None):
    """Merged configuration dict; raises LLMError when provider or model is missing or unknown."""
    env = os.environ if env is None else env
    path = Path(path or env.get('LLM_CONFIG') or 'config/llm.toml')
    cfg = dict(DEFAULTS)
    if path.exists():
        cfg.update(tomllib.loads(path.read_text(encoding='utf-8')).get('llm', {}))
    cfg.update({k: env[v] for k, v in ENV.items() if env.get(v)})
    p = cfg.get('provider', '')
    if p not in PRESETS:
        raise LLMError(f'provider {p!r} is not set or unknown; one of: {", ".join(PRESETS)}')
    for k, v in PRESETS[p].items():
        cfg.setdefault(k, v)
    if not cfg.get('model'):
        raise LLMError('model is not set (LLM_MODEL or [llm] model in the config file)')
    if p != 'anthropic' and not cfg['base_url']:
        raise LLMError(f'provider {p!r} needs base_url')
    for k in ['max_tokens', 'timeout']:
        cfg[k] = int(cfg[k])
    if 'temperature' in cfg:
        cfg['temperature'] = float(cfg['temperature'])
    return cfg


def status(cfg):
    """What is configured, safe to show: no key, only whether the key variable is set."""
    key_env = cfg.get('api_key_env', '')
    return {'provider': cfg['provider'], 'model': cfg['model'], 'base_url': cfg.get('base_url', ''),
            'api_key_env': key_env, 'api_key_set': bool(key_env and os.environ.get(key_env))}


def complete(messages, system=None, cfg=None, schema=None, info=None):
    """messages: a string or [{'role': 'user'|'assistant', 'content': str}]. Returns the reply text.
    schema: JSON schema the reply must follow (constrained decoding on llama.cpp, Ollama, vLLM, OpenAI);
    a server that rejects it is asked again without. info: dict filled with seconds, model, tokens."""
    cfg = cfg or load_config()
    info = {} if info is None else info
    if isinstance(messages, str):
        messages = [{'role': 'user', 'content': messages}]
    t = time.time()
    if cfg['provider'] == 'anthropic':
        out = _anthropic(messages, system, cfg, info)   # ponytail: schema not passed; the reply is parsed and checked anyway
    else:
        try:
            out = _openai_compatible(messages, system, cfg, schema, info)
        except LLMError as e:
            if not schema or 'HTTP 400' not in str(e):
                raise
            info['schema'] = 'rejected by the server'
            out = _openai_compatible(messages, system, cfg, None, info)
    info['seconds'] = round(time.time() - t, 2)
    return out


def _openai_compatible(messages, system, cfg, schema=None, info=None):
    info = {} if info is None else info
    body = {'model': cfg['model'], 'max_tokens': cfg['max_tokens'],
            'messages': ([{'role': 'system', 'content': system}] if system else []) + messages}
    if 'temperature' in cfg:
        body['temperature'] = cfg['temperature']
    body.update(cfg.get('extra', {}))   # server-specific request fields from the config file, e.g. thinking off
    if schema:
        body['response_format'] = {'type': 'json_schema', 'json_schema': {'name': 'answer', 'strict': True, 'schema': schema}}
        info.setdefault('schema', 'sent')
    headers = {'Content-Type': 'application/json'}
    key = os.environ.get(cfg['api_key_env'], '') if cfg.get('api_key_env') else ''
    if key:
        headers['Authorization'] = f'Bearer {key}'
    elif cfg.get('api_key_env') and cfg['provider'] not in ('custom',):
        raise LLMError(f'{cfg["provider"]}: set the environment variable {cfg["api_key_env"]}')
    req = urllib.request.Request(cfg['base_url'].rstrip('/') + '/chat/completions', json.dumps(body).encode(), headers)
    try:
        with urllib.request.urlopen(req, timeout=cfg['timeout']) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        raise LLMError(f'{cfg["provider"]}: HTTP {e.code} {e.read()[:300].decode(errors="replace")}') from None
    except urllib.error.URLError as e:
        raise LLMError(f'{cfg["provider"]}: cannot reach {cfg["base_url"]} ({e.reason})') from None
    u = data.get('usage') or {}
    info.update(model=data.get('model', cfg['model']), prompt_tokens=u.get('prompt_tokens'),
                completion_tokens=u.get('completion_tokens'), fingerprint=data.get('system_fingerprint', ''))
    try:
        return data['choices'][0]['message']['content'] or ''
    except (KeyError, IndexError, TypeError):
        raise LLMError(f'{cfg["provider"]}: unexpected response {str(data)[:300]}') from None


def _anthropic(messages, system, cfg, info=None):
    info = {} if info is None else info
    try:
        import anthropic
    except ImportError:
        raise LLMError('provider "anthropic" needs the SDK: pip install anthropic') from None
    kw = {}
    if cfg.get('api_key_env') and os.environ.get(cfg['api_key_env']):
        kw['api_key'] = os.environ[cfg['api_key_env']]   # otherwise the SDK resolves credentials itself
    if cfg.get('base_url'):
        kw['base_url'] = cfg['base_url']
    client = anthropic.Anthropic(timeout=cfg['timeout'], **kw)
    req = {'model': cfg['model'], 'max_tokens': cfg['max_tokens'], 'messages': messages, **({'system': system} if system else {})}
    if cfg.get('effort'):
        req['output_config'] = {'effort': cfg['effort']}
    try:
        if cfg['model'] in ANTHROPIC_FALLBACK_MODELS:   # on a refusal the API retries on a fallback model in the same call
            msg = client.beta.messages.create(betas=['server-side-fallback-2026-07-01'], fallbacks='default', **req)
        else:
            msg = client.messages.create(**req)
    except anthropic.APIConnectionError as e:
        raise LLMError(f'anthropic: connection error ({e})') from None
    except anthropic.APIStatusError as e:
        raise LLMError(f'anthropic: HTTP {e.status_code} {e.message}') from None
    u = getattr(msg, 'usage', None)
    info.update(model=getattr(msg, 'model', cfg['model']), prompt_tokens=getattr(u, 'input_tokens', None),
                completion_tokens=getattr(u, 'output_tokens', None))
    if msg.stop_reason == 'refusal':
        raise LLMError('anthropic: the model declined the request')
    return ''.join(b.text for b in msg.content if b.type == 'text')


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd == 'providers':
        for k, v in PRESETS.items():
            url = v['base_url'] or ('(official SDK)' if k == 'anthropic' else '(set base_url)')
            print(f'{k:12} {url:58} key: {v["api_key_env"] or "none"}')
    elif cmd in ('status', 'check'):
        try:
            cfg = load_config()
            print(json.dumps(status(cfg), indent=2))
            if cmd == 'check':
                print('reply:', complete('Reply with the single word: OK', cfg=cfg).strip()[:200])
        except LLMError as e:
            sys.exit(f'LLM: {e}')
    else:
        print(__doc__)
