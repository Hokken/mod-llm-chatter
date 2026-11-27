"""Chatter fallbacks of the shared llm_providers.py.

llm_providers.py is mirrored verbatim in mod-llm-guide. These checks pin
the LLMChatter row of its defaults table to the chatter's behaviour.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import llm_providers  # noqa: E402
from chatter_constants import (  # noqa: E402
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_OPENAI_MODEL,
)


class ChatterProviderDefaultsTests(unittest.TestCase):
    def test_default_prefix_is_the_chatter(self):
        self.assertEqual(
            llm_providers.openai_compatible_target_error({}),
            'LLMChatter.OpenAICompatible.BaseUrl is empty',
        )

    def test_aliases_follow_the_chatter_default_models(self):
        table = llm_providers.module_defaults('LLMChatter')['model_aliases']
        self.assertEqual(table['haiku'], DEFAULT_ANTHROPIC_MODEL)
        self.assertEqual(table['gpt-4o-mini'], DEFAULT_OPENAI_MODEL)
        self.assertEqual(table['gpt4o-mini'], DEFAULT_OPENAI_MODEL)

    def test_aliases_apply_to_every_provider_but_openai_compatible(self):
        resolve = llm_providers.resolve_model
        for provider in (None, 'anthropic', 'openai', 'google',
                         'openrouter', 'ollama'):
            with self.subTest(provider=provider):
                self.assertEqual(resolve(' haiku ', provider),
                                 DEFAULT_ANTHROPIC_MODEL)
        self.assertEqual(resolve(' haiku ', 'openai_compatible'), 'haiku')

    def test_google_multiplier_fallback_is_two(self):
        for config in ({}, {'LLMChatter.Google.MaxTokensMultiplier': 'x'}):
            with self.subTest(config=config):
                self.assertEqual(llm_providers.effective_max_tokens(
                    'google', 'gemini-3.1-flash-lite', config, 350,
                ), 700)

    def test_ollama_disable_thinking_needs_the_exact_string_one(self):
        key = 'LLMChatter.Ollama.DisableThinking'
        cases = {None: True, '1': True, ' 1 ': True, '0': False,
                 '01': False, 'invalid': False, '': False}
        for raw, expected in cases.items():
            config = {} if raw is None else {key: raw}
            with self.subTest(raw=raw):
                request = llm_providers.build_compatible_chat_request(
                    'ollama', 'qwen3:4b', [], config, 350)
                self.assertEqual(
                    request.get('reasoning_effort') == 'none', expected)

    def test_templates_ship_the_compatible_reasoning_keys_inert(self):
        from chatter_shared import parse_config
        conf = Path(__file__).resolve().parents[2] / 'conf'
        for path in (conf / 'mod_llm_chatter.conf.dist',
                     conf / 'presets' / 'mod_ll_chatter_quieter.conf.dist'):
            with self.subTest(template=path.name):
                template = parse_config(str(path))
                keys = {key: template[key] for key in (
                    'LLMChatter.OpenAICompatible.ReasoningEffort',
                    'LLMChatter.OpenAICompatible.ReasoningFormat')}
                self.assertEqual(keys, {
                    'LLMChatter.OpenAICompatible.ReasoningEffort': '',
                    'LLMChatter.OpenAICompatible.ReasoningFormat':
                        'reasoning_effort',
                })
                self.assertEqual(
                    llm_providers.build_compatible_chat_request(
                        'openai_compatible', 'm', [], keys, 350),
                    llm_providers.build_compatible_chat_request(
                        'openai_compatible', 'm', [], {}, 350))

    def test_unknown_prefix_is_rejected(self):
        with self.assertRaises(KeyError):
            llm_providers.effective_max_tokens(
                'google', 'gemini-3.1-flash-lite', {}, 10, prefix='LLMX',
            )


if __name__ == '__main__':
    unittest.main()
