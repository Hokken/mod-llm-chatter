"""Wire-level request snapshots for every chatter provider path.

Each case resolves the main client exactly as the bridge does
(get_llm_client) and sends one call_llm or quick_llm_analyze request
through the real openai / anthropic SDK, with an httpx mock transport in
place of the network. The test records the request line, the provider
headers that come from configuration, and the JSON body.

Regenerate only for a deliberate request change:
    UPDATE_REQUEST_SNAPSHOTS=1 python -m unittest \
        tests.test_chatter_request_snapshots
"""

import importlib
import json
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import anthropic
    import httpx
    import openai
except ImportError:  # pragma: no cover - SDKs are bridge requirements
    anthropic = httpx = openai = None

import chatter_llm as llm  # noqa: E402
import llm_compat  # noqa: E402


SNAPSHOT_FILE = Path(__file__).with_name('chatter_request_snapshots.json')
RECORDED_HEADERS = (
    'authorization', 'x-api-key', 'http-referer', 'x-openrouter-title',
)


def case(provider, model, **settings):
    config = {
        'LLMChatter.Provider': provider,
        'LLMChatter.Model': model,
        'LLMChatter.Anthropic.ApiKey': 'test-anthropic',
        'LLMChatter.OpenAI.ApiKey': 'test-openai',
        'LLMChatter.Google.ApiKey': 'test-google',
        'LLMChatter.OpenRouter.ApiKey': 'test-openrouter',
    }
    config.update({f'LLMChatter.{key}': value
                   for key, value in settings.items()})
    return config


CASES = {
    'anthropic/default': case('anthropic', 'claude-haiku-4-5-20251001'),
    'anthropic/thinking-disabled': case(
        'anthropic', 'claude-haiku-4-5-20251001',
        **{'Anthropic.Thinking': 'disabled'}),
    'anthropic/thinking-adaptive-x2': case(
        'anthropic', 'claude-haiku-4-5-20251001',
        **{'Anthropic.Thinking': 'adaptive',
           'Anthropic.MaxTokensMultiplier': '2'}),
    'anthropic/alias-haiku': case('anthropic', 'haiku'),
    'openai/gpt-4o-mini': case('openai', 'gpt-4o-mini'),
    'openai/gpt-5.2/effort-empty': case('openai', 'gpt-5.2'),
    'openai/gpt-5.2/effort-none': case(
        'openai', 'gpt-5.2', **{'OpenAI.ReasoningEffort': 'none'}),
    'openai/gpt-6-luna/effort-none': case(
        'openai', 'gpt-6-luna', **{'OpenAI.ReasoningEffort': 'none'}),
    'openai/gpt-5-mini/effort-low-x3': case(
        'openai', 'gpt-5-mini',
        **{'OpenAI.ReasoningEffort': 'low',
           'OpenAI.MaxTokensMultiplier': '3'}),
    'google/default': case('google', 'gemini-3.1-flash-lite'),
    'google/alias': case('google', 'google-3-flash'),
    'google/thinking-budget-0': case(
        'google', 'gemini-3.1-flash-lite', **{'Google.ThinkingBudget': '0'}),
    'google/effort-none': case(
        'google', 'gemini-3.1-flash-lite',
        **{'Google.ReasoningEffort': 'none'}),
    'google/multiplier-invalid': case(
        'google', 'gemini-3.1-flash-lite',
        **{'Google.MaxTokensMultiplier': 'abc'}),
    'openrouter/attribution': case(
        'openrouter', 'openai/gpt-4o-mini',
        **{'OpenRouter.HttpReferer': 'https://example.test',
           'OpenRouter.Title': 'Snapshot'}),
    'openrouter/effort-none': case(
        'openrouter', 'deepseek/deepseek-v4-flash',
        **{'OpenRouter.ReasoningEffort': 'none'}),
    'openrouter/effort-high-exclude-x2': case(
        'openrouter', 'deepseek/deepseek-v4-flash',
        **{'OpenRouter.ReasoningEffort': 'High',
           'OpenRouter.ReasoningExclude': '1',
           'OpenRouter.MaxTokensMultiplier': '2'}),
    'ollama/thinking-off': case('ollama', 'qwen3:4b'),
    'ollama/thinking-on': case(
        'ollama', 'qwen3:4b', **{'Ollama.DisableThinking': '0'}),
    'ollama/alias-haiku': case('ollama', 'haiku'),
    'openai_compatible/no-key': case(
        'openai_compatible', 'haiku',
        **{'OpenAICompatible.BaseUrl': 'http://local.test:8080/v1'}),
    'openai_compatible/key': case(
        'openai_compatible', 'local-model',
        **{'OpenAICompatible.BaseUrl': 'http://local.test:8080/v1',
           'OpenAICompatible.ApiKey': 'local-key'}),
}
QUICK_ANALYZE_CASES = ('anthropic/default', 'openrouter/effort-none')


def chat_body(model):
    return {
        'id': 'snapshot', 'object': 'chat.completion', 'created': 0,
        'model': model,
        'choices': [{
            'index': 0, 'finish_reason': 'stop',
            'message': {'role': 'assistant', 'content': 'ok'},
        }],
        'usage': {
            'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2,
        },
    }


def anthropic_body(model):
    return {
        'id': 'snapshot', 'type': 'message', 'role': 'assistant',
        'model': model, 'content': [{'type': 'text', 'text': 'ok'}],
        'stop_reason': 'end_turn', 'stop_sequence': None,
        'usage': {'input_tokens': 1, 'output_tokens': 1},
    }


class Recorder:
    def __init__(self):
        self.requests = []

    def handler(self, http):
        """Return a mock-transport handler answering with http.Response."""
        return lambda request: self.answer(http, request)

    def answer(self, http, request):
        body = json.loads(request.content.decode('utf-8'))
        self.requests.append({
            'url': f'{request.method} {request.url}',
            'headers': {name: request.headers[name]
                        for name in RECORDED_HEADERS
                        if name in request.headers},
            'body': body,
        })
        if request.url.path.endswith('/messages'):
            return http.Response(200, json=anthropic_body(body['model']))
        return http.Response(200, json=chat_body(body['model']))


def sdk_http_library(sdk):
    """Return the HTTP package whose Client the installed SDK accepts.

    Recent anthropic SDKs require clients from the httpx2 fork while the
    openai SDK uses httpx; the SDK's own DefaultHttpxClient tells which.
    """
    client = next(cls for cls in sdk.DefaultHttpxClient.__mro__
                  if cls.__name__ == 'Client')
    return importlib.import_module(client.__module__.split('.')[0])


@contextmanager
def isolated_sdk_environment():
    """Hide OPENAI_* / ANTHROPIC_* overrides of endpoints and headers."""
    with patch.dict(os.environ):
        for name in list(os.environ):
            if name.upper().startswith(('OPENAI_', 'ANTHROPIC_')):
                del os.environ[name]
        yield


def reset_clients():
    llm._main_client = None
    llm._main_client_provider = None
    llm._quick_analyze_client = None
    llm._quick_analyze_provider = None
    llm_compat.reset_compatibility_cache()


def record(config, quick=False):
    """Send one request for config and return what went on the wire."""
    reset_clients()
    recorder = Recorder()
    real_openai, real_anthropic = openai.OpenAI, anthropic.Anthropic

    def with_transport(real, http):
        def factory(**kwargs):
            # trust_env=False: no proxy or certificate settings from the
            # environment can reach the mock transport.
            kwargs['http_client'] = http.Client(
                transport=http.MockTransport(recorder.handler(http)),
                trust_env=False,
            )
            return real(**kwargs)
        return factory

    with isolated_sdk_environment(), \
            patch.object(openai, 'OpenAI', with_transport(
                real_openai, sdk_http_library(openai))), \
            patch.object(anthropic, 'Anthropic', with_transport(
                real_anthropic, sdk_http_library(anthropic))):
        client = llm.get_llm_client(config)
        if quick:
            text = llm.quick_llm_analyze(
                client, config, 'Classify this.', label='snapshot_quick')
        else:
            text = llm.call_llm(
                client, 'Say something.', config, label='snapshot')
    reset_clients()
    return text, recorder.requests


def current_snapshots():
    snapshots = {}
    for name, config in CASES.items():
        text, requests = record(config)
        snapshots[name] = {'text': text, 'requests': requests}
    for name in QUICK_ANALYZE_CASES:
        text, requests = record(CASES[name], quick=True)
        snapshots['quick/' + name] = {'text': text, 'requests': requests}
    return snapshots


@unittest.skipIf(None in (anthropic, httpx, openai),
                 'anthropic/openai/httpx not installed')
class ChatterRequestSnapshotTests(unittest.TestCase):
    maxDiff = None

    def test_requests_match_snapshots(self):
        snapshots = current_snapshots()
        if os.environ.get('UPDATE_REQUEST_SNAPSHOTS') == '1':
            SNAPSHOT_FILE.write_text(
                json.dumps(snapshots, indent=2, sort_keys=True) + '\n',
                encoding='utf-8',
                newline='\n',
            )
        expected = json.loads(SNAPSHOT_FILE.read_text(encoding='utf-8'))
        self.assertEqual(sorted(snapshots), sorted(expected))
        for name, snapshot in snapshots.items():
            with self.subTest(case=name):
                self.assertEqual(snapshot['text'], 'ok')
                self.assertEqual(len(snapshot['requests']), 1)
                self.assertEqual(snapshot, expected[name])


if __name__ == '__main__':
    unittest.main()
