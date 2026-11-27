"""Chatter openai_compatible calls scope learned corrections per server.

Every chatter path that sends an openai_compatible request through
llm_compat passes OpenAICompatible.BaseUrl as target_scope: normal calls,
structured (schema) calls, an independent QuickAnalyze target and the
health probe. The health check also reports the reasoning switch.
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chatter_healthcheck as healthcheck  # noqa: E402
import chatter_llm as llm  # noqa: E402


BASE = 'http://local.test:8080/v1'


def compatible(**extra):
    config = {
        'LLMChatter.Provider': 'openai_compatible',
        'LLMChatter.Model': 'local-model',
        'LLMChatter.OpenAICompatible.BaseUrl': BASE,
    }
    config.update(extra)
    return config


def ok_response():
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='stop',
        message=SimpleNamespace(content='ok', tool_calls=None))])


class Capture:
    def __init__(self):
        self.scopes = []

    def __call__(self, operation, kwargs, provider, model, *args, **opts):
        self.scopes.append((provider, opts.get('target_scope')))
        return ok_response()


class CompatibleScopeTests(unittest.TestCase):
    def test_call_llm_passes_the_base_url(self):
        capture = Capture()
        client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=None)))
        with patch.object(llm, 'create_chat_completion', capture):
            self.assertEqual(llm.call_llm(client, 'Hi', compatible()), 'ok')
        self.assertEqual(capture.scopes, [('openai_compatible', BASE)])

    def test_other_providers_pass_no_scope(self):
        capture = Capture()
        client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=None)))
        config = {'LLMChatter.Provider': 'openrouter',
                  'LLMChatter.Model': 'openai/gpt-4o-mini'}
        with patch.object(llm, 'create_chat_completion', capture):
            llm.call_llm(client, 'Hi', config)
        self.assertEqual(capture.scopes, [('openrouter', None)])

    def test_structured_completion_forwards_the_scope(self):
        capture = Capture()
        contract = SimpleNamespace(kind='analysis')
        with patch.object(llm, 'create_chat_completion', capture), \
                patch.object(llm, 'schema_for',
                             return_value=('id', {'type': 'object'})), \
                patch.object(llm, 'read_structured_response',
                             return_value='parsed'):
            result = llm.structured_completion(
                None, {'model': 'm', 'messages': []}, 'openai_compatible',
                'm', contract, {}, target_scope=BASE)
        self.assertEqual(result, 'parsed')
        self.assertEqual(capture.scopes, [('openai_compatible', BASE)])

    def test_independent_quick_analyze_target_passes_the_base_url(self):
        capture = Capture()
        config = compatible(**{
            'LLMChatter.Provider': 'openai',
            'LLMChatter.Model': 'gpt-4o-mini',
            'LLMChatter.QuickAnalyze.Provider': 'openai_compatible',
            'LLMChatter.QuickAnalyze.Model': 'local-model',
        })
        llm._quick_analyze_client = None
        llm._quick_analyze_provider = None
        try:
            with patch.object(llm, 'create_chat_completion', capture):
                self.assertEqual(
                    llm.quick_llm_analyze(None, config, 'Classify.'), 'ok')
        finally:
            llm._quick_analyze_client = None
            llm._quick_analyze_provider = None
        self.assertEqual(capture.scopes, [('openai_compatible', BASE)])

    def test_health_probe_passes_the_base_url(self):
        seen = {}

        def probe_call(operation, kwargs, provider, model, *args, **opts):
            seen['scope'] = opts.get('target_scope')
            return ok_response()

        client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=None)))
        with patch('llm_compat.create_chat_completion', probe_call):
            text = healthcheck._probe_openai_compatible(
                client, 'local-model', 'openai_compatible', compatible())
        self.assertEqual(text, 'ok')
        self.assertEqual(seen['scope'], BASE)


class HealthcheckReasoningTests(unittest.TestCase):
    def test_reports_the_reasoning_switch(self):
        plain = healthcheck._check_provider_config(compatible())
        self.assertEqual(plain['status'], 'pass')
        self.assertNotIn('Reasoning', plain['message'])
        sent = healthcheck._check_provider_config(compatible(**{
            'LLMChatter.OpenAICompatible.ReasoningEffort': 'none',
            'LLMChatter.OpenAICompatible.ReasoningFormat': 'thinking'}))
        self.assertEqual(sent['status'], 'pass')
        self.assertIn("Reasoning effort 'none' sent as thinking.",
                      sent['message'])

    def test_warns_about_a_setting_that_cannot_be_sent(self):
        result = healthcheck._check_provider_config(compatible(**{
            'LLMChatter.OpenAICompatible.ReasoningEffort': 'high',
            'LLMChatter.OpenAICompatible.ReasoningFormat': 'thinking'}))
        self.assertEqual(result['status'], 'warn')
        self.assertIn('not sent', result['message'])
        self.assertIn('ReasoningFormat', result['hint'])


if __name__ == '__main__':
    unittest.main()
