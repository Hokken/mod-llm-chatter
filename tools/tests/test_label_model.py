"""Calls can be routed to a second model by their label."""

import unittest
from types import SimpleNamespace
from unittest import mock

import test_persona_coherence  # dependency stubs and tools path
import chatter_healthcheck
import chatter_llm
from chatter_llm import label_model

ROUTED = {
    'LLMChatter.Provider': 'anthropic',
    'LLMChatter.Model': 'small-model',
    'LLMChatter.LabelModel': 'large-model',
    'LLMChatter.LabelModel.Labels': ' group_*, reaction_bg_?ode ,'
                                    'general_player_msg',
}


class _Block:
    text = 'ok'


class _Messages:
    def __init__(self):
        self.models = []

    def create(self, **kwargs):
        self.models.append(kwargs['model'])
        response = type('Response', (), {})()
        response.content = [_Block()]
        return response


class _Client:
    def __init__(self):
        self.messages = _Messages()


class LabelModelTests(unittest.TestCase):
    def test_patterns_match_labels(self):
        self.assertEqual(label_model('group_idle', ROUTED), 'large-model')
        self.assertEqual(
            label_model('reaction_bg_node', ROUTED), 'large-model'
        )
        self.assertEqual(
            label_model('general_player_msg', ROUTED), 'large-model'
        )
        self.assertIsNone(label_model('ambient_statement', ROUTED))
        self.assertIsNone(label_model('general_player_msg_x', ROUTED))
        self.assertIsNone(label_model('', ROUTED))

    def test_unconfigured_routes_nothing(self):
        self.assertIsNone(label_model('group_idle', {}))
        self.assertIsNone(label_model(
            'group_idle', {'LLMChatter.LabelModel.Labels': 'group_*'}
        ))
        self.assertIsNone(label_model(
            'group_idle', {'LLMChatter.LabelModel': 'large-model'}
        ))

    def test_call_llm_uses_the_routed_model(self):
        client = _Client()
        chatter_llm.call_llm(client, 'prompt', ROUTED, label='group_idle')
        chatter_llm.call_llm(
            client, 'prompt', ROUTED, label='ambient_statement'
        )
        self.assertEqual(
            client.messages.models, ['large-model', 'small-model']
        )


class _Completions:
    def __init__(self):
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        message = SimpleNamespace(content='ok')
        choice = SimpleNamespace(message=message, finish_reason='stop')
        return SimpleNamespace(choices=[choice])


def _sent(config, label):
    """The request call_llm() sends for this label."""
    completions = _Completions()
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    chatter_llm.call_llm(client, 'prompt', config, label=label)
    return completions.requests[0]


EFFORT = 'LLMChatter.LabelModel.ReasoningEffort'

# provider -> (main settings, how the effort shows up in a request)
EFFORT_PROVIDERS = {
    'openai': (
        {'LLMChatter.Model': 'gpt-5.2',
         'LLMChatter.LabelModel': 'gpt-5.2-pro',
         'LLMChatter.OpenAI.ReasoningEffort': 'low'},
        lambda request: request.get('reasoning_effort'),
    ),
    'google': (
        {'LLMChatter.Google.ReasoningEffort': 'low'},
        lambda request: request.get('reasoning_effort'),
    ),
    'openrouter': (
        {'LLMChatter.OpenRouter.ReasoningEffort': 'low'},
        lambda request: request['extra_body']['reasoning']['effort'],
    ),
    'openai_compatible': (
        {'LLMChatter.OpenAICompatible.BaseUrl': 'http://local/v1',
         'LLMChatter.OpenAICompatible.ReasoningEffort': 'low'},
        lambda request: request.get('reasoning_effort'),
    ),
}


def _effort_config(provider, **extra):
    settings, _ = EFFORT_PROVIDERS[provider]
    config = dict(ROUTED, **{'LLMChatter.Provider': provider})
    config.update(settings)
    config.update(extra)
    return config


class LabelModelEffortTests(unittest.TestCase):
    def test_routed_call_gets_its_own_effort(self):
        for provider, (_, effort_of) in EFFORT_PROVIDERS.items():
            with self.subTest(provider):
                plain = _effort_config(provider)
                config = dict(plain, **{EFFORT: ' high '})
                self.assertEqual(
                    effort_of(_sent(config, 'group_idle')), 'high'
                )
                self.assertEqual(
                    _sent(config, 'ambient_statement'),
                    _sent(plain, 'ambient_statement'),
                )

    def test_empty_effort_changes_no_request(self):
        for provider in EFFORT_PROVIDERS:
            with self.subTest(provider):
                plain = _effort_config(provider)
                config = dict(plain, **{EFFORT: ' '})
                for label in ('group_idle', 'ambient_statement'):
                    self.assertEqual(
                        _sent(config, label), _sent(plain, label)
                    )

    def test_google_effort_beats_the_thinking_budget(self):
        config = _effort_config('google', **{
            'LLMChatter.Google.ThinkingBudget': '0', EFFORT: 'high',
        })
        routed = _sent(config, 'group_idle')
        self.assertEqual(routed['reasoning_effort'], 'high')
        self.assertNotIn('extra_body', routed)
        main = _sent(config, 'ambient_statement')
        self.assertNotIn('reasoning_effort', main)
        self.assertIn('extra_body', main)

    def test_google_no_thinking_effort_zeroes_a_set_budget(self):
        for effort in ('0', 'none', 'Off', 'disabled'):
            with self.subTest(effort):
                config = _effort_config('google', **{
                    'LLMChatter.Google.ThinkingBudget': '512',
                    EFFORT: effort,
                })
                routed = _sent(config, 'group_idle')
                google = routed['extra_body']['extra_body']['google']
                self.assertEqual(
                    google['thinking_config'], {'thinking_budget': 0}
                )
                self.assertNotIn('reasoning_effort', routed)

    def test_google_no_thinking_effort_without_budget_sends_nothing(self):
        config = _effort_config('google', **{
            'LLMChatter.Google.ThinkingBudget': ' ', EFFORT: 'none',
        })
        routed = _sent(config, 'group_idle')
        self.assertNotIn('extra_body', routed)
        self.assertNotIn('reasoning_effort', routed)

    def test_providers_without_effort_keep_their_config(self):
        for provider in ('anthropic', 'ollama'):
            config = dict(
                ROUTED,
                **{'LLMChatter.Provider': provider, EFFORT: 'high'},
            )
            self.assertEqual(
                chatter_llm.label_model_config(config), config
            )


class _NotFound(Exception):
    status_code = 404


class LabelModelEffortHealthCheckTests(unittest.TestCase):
    def _run(self, config, do_llm_probe=False):
        probed = []

        def probe(_client, model, _provider, probe_config):
            probed.append((model, probe_config))
            return 'OK'

        passed = {'status': 'pass'}
        with mock.patch.multiple(
            chatter_healthcheck,
            _check_config_file=lambda *_: passed,
            _check_module_enabled=lambda *_: passed,
            _check_provider_config=lambda *_: passed,
            _check_database=lambda *_: passed,
            _check_tables=lambda *_: passed,
            _build_openai_compatible_client=lambda *_: None,
            _probe_openai_compatible=probe,
        ):
            results = chatter_healthcheck.run_all_checks(
                config, do_llm_probe=do_llm_probe
            )
        return {r.get('id'): r for r in results}, probed

    def test_probe_of_the_routed_model_uses_its_effort(self):
        config = _effort_config('openai', **{EFFORT: 'high'})
        results, probed = self._run(config, do_llm_probe=True)
        efforts = [
            (model, seen['LLMChatter.OpenAI.ReasoningEffort'])
            for model, seen in probed
        ]
        self.assertEqual(
            efforts, [('gpt-5.2', 'low'), ('gpt-5.2-pro', 'high')]
        )
        self.assertNotIn('label_model_effort', results)

    def _assert_warns(self, config, text):
        results, _ = self._run(config)
        result = results['label_model_effort']
        self.assertEqual(result['status'], 'warn')
        self.assertIn(text, result['message'])
        self.assertIn(EFFORT, result['hint'])

    def test_warns_when_routing_is_off(self):
        for key in ('LLMChatter.LabelModel',
                    'LLMChatter.LabelModel.Labels'):
            with self.subTest(key):
                self._assert_warns(
                    _effort_config('openai', **{key: '', EFFORT: 'high'}),
                    'routing is off',
                )

    def test_warns_for_a_provider_without_effort(self):
        for provider in ('anthropic', 'ollama'):
            with self.subTest(provider):
                self._assert_warns(
                    dict(ROUTED, **{
                        'LLMChatter.Provider': provider, EFFORT: 'high',
                    }),
                    provider,
                )

    def test_warns_when_the_reasoning_format_cannot_send_it(self):
        for wire_format in ('thinking', 'bogus'):
            with self.subTest(wire_format):
                self._assert_warns(
                    _effort_config('openai_compatible', **{
                        'LLMChatter.OpenAICompatible.ReasoningFormat':
                            wire_format,
                        EFFORT: 'high',
                    }),
                    wire_format,
                )

    def test_says_when_routed_calls_lose_the_main_effort(self):
        def message(main_effort):
            results, _ = self._run(_effort_config('openai_compatible', **{
                'LLMChatter.OpenAICompatible.ReasoningFormat': 'thinking',
                'LLMChatter.OpenAICompatible.ReasoningEffort': main_effort,
                EFFORT: 'high',
            }))
            return results['label_model_effort']['message']

        for main_effort in ('none', 'None'):
            with self.subTest(main_effort):
                self.assertIn("server's default", message(main_effort))
                self.assertNotIn('no effect', message(main_effort))
        for main_effort in ('', 'low'):
            with self.subTest(main_effort):
                self.assertIn('no effect', message(main_effort))

    def test_sendable_or_unset_effort_does_not_warn(self):
        thinking = {
            'LLMChatter.OpenAICompatible.ReasoningFormat': 'thinking',
        }
        for config in (
            _effort_config('openai_compatible', **thinking,
                           **{EFFORT: 'none'}),
            _effort_config('openrouter', **{EFFORT: 'high'}),
            _effort_config('openai', **{EFFORT: ''}),
        ):
            results, _ = self._run(config)
            self.assertNotIn('label_model_effort', results)


class LabelModelHealthCheckTests(unittest.TestCase):
    def _run(self, config, do_llm_probe=True, fail_model=None):
        probed = []

        def probe(_config, model, client=None):
            probed.append(model)
            if model == fail_model:
                raise _NotFound(f"model '{model}' not found")
            return 'OK'

        passed = {'status': 'pass'}
        with mock.patch.multiple(
            chatter_healthcheck,
            _check_config_file=lambda *_: passed,
            _check_module_enabled=lambda *_: passed,
            _check_provider_config=lambda *_: passed,
            _check_database=lambda *_: passed,
            _check_tables=lambda *_: passed,
            _probe_anthropic=probe,
        ):
            results = chatter_healthcheck.run_all_checks(
                config, do_llm_probe=do_llm_probe
            )
        return {r.get('id'): r for r in results}, probed

    def test_routed_model_gets_its_own_probe(self):
        results, probed = self._run(ROUTED)
        self.assertEqual(probed, ['small-model', 'large-model'])
        self.assertEqual(results['llm_probe']['status'], 'pass')
        label = results['label_model_probe']
        self.assertEqual(label['status'], 'pass')
        self.assertEqual(
            label['title'], 'LabelModel connectivity (live test)'
        )
        self.assertIn('large-model', label['message'])

    def test_bad_routed_model_fails_on_its_own_line(self):
        results, _ = self._run(ROUTED, fail_model='large-model')
        self.assertEqual(results['llm_probe']['status'], 'pass')
        label = results['label_model_probe']
        self.assertEqual(label['status'], 'fail')
        self.assertIn("'large-model'", label['message'])
        self.assertIn('LLMChatter.LabelModel', label['hint'])
        self.assertTrue(chatter_healthcheck.has_critical_failure(
            list(results.values())
        ))

    def test_unconfigured_routing_is_not_probed(self):
        for key in ('LLMChatter.LabelModel',
                    'LLMChatter.LabelModel.Labels'):
            config = dict(ROUTED, **{key: ' '})
            results, probed = self._run(config)
            self.assertEqual(probed, ['small-model'])
            self.assertNotIn('label_model_probe', results)

    def test_label_list_without_patterns_is_not_probed(self):
        # Nothing is routed, so LabelModel must not fail startup.
        config = dict(ROUTED, **{'LLMChatter.LabelModel.Labels': ' , ,'})
        self.assertIsNone(chatter_llm.label_model('group_idle', config))
        results, probed = self._run(config)
        self.assertEqual(probed, ['small-model'])
        self.assertNotIn('label_model_probe', results)

    def test_disabled_live_probe_skips_both(self):
        results, probed = self._run(ROUTED, do_llm_probe=False)
        self.assertEqual(probed, [])
        self.assertEqual(results['llm_probe']['status'], 'skip')
        self.assertNotIn('label_model_probe', results)


if __name__ == '__main__':
    unittest.main()
