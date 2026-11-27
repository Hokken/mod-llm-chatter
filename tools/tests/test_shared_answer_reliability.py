"""Shared answer-reliability features of llm_compat / llm_providers.

Identical in mod-llm-chatter and mod-llm-guide (see test_shared_mirror):
the incomplete-answer retry, reasoning-wrapper stripping, and the
reasoning switch of generic openai_compatible servers with its rejection
recovery.
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import llm_compat  # noqa: E402
import llm_providers  # noqa: E402
from llm_compat import (  # noqa: E402
    create_chat_completion, strip_reasoning_wrappers,
)


class ProviderError(ValueError):
    def __init__(self, message, status_code=400, body=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}


def reply(content='ok', finish='stop', tool_calls=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason=finish,
            message=SimpleNamespace(content=content, tool_calls=tool_calls),
        )],
        usage=SimpleNamespace(total_tokens=2),
    )


class Server:
    """Operation stand-in: answers in order and records each request."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, **kwargs):
        self.requests.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def budgets(server):
    return [request.get('max_completion_tokens', request.get('max_tokens'))
            for request in server.requests]


class StripReasoningWrappersTests(unittest.TestCase):
    def test_cases(self):
        cases = {
            'Answer.': 'Answer.',
            '  Answer. ': 'Answer.',
            '<think>private</think> Answer.': 'Answer.',
            '<THINK>a</THINK>\n<think>b</think>Answer.': 'Answer.',
            '</think>Answer.': 'Answer.',
            '</think> <think>b</think> Answer.': 'Answer.',
            'Answer <think>kept</think>': 'Answer <think>kept</think>',
            '<think>never closed': None,
            '<think>a</think><think>never closed': None,
            '<think>only</think>': None,
            '': None,
            '   ': None,
            None: None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(strip_reasoning_wrappers(text), expected)
        self.assertIs(llm_providers.strip_reasoning_wrappers,
                      strip_reasoning_wrappers)


class IncompleteAnswerRetryTests(unittest.TestCase):
    def setUp(self):
        llm_compat.reset_compatibility_cache()

    def tearDown(self):
        llm_compat.reset_compatibility_cache()

    def test_length_retry_starts_from_the_corrected_budget(self):
        server = Server(
            ProviderError('Unsupported value: reasoning_effort none'),
            reply('cut', 'length'),
            reply('Complete.'),
        )
        discarded = []
        response = create_chat_completion(
            server,
            {'max_completion_tokens': 300, 'temperature': 0.7,
             'reasoning_effort': 'none'},
            'openai', 'gpt-5-mini', reasoning_token_multiplier=4,
            length_retry_max_tokens=1600, on_discarded=discarded.append,
        )
        self.assertEqual(response.choices[0].message.content, 'Complete.')
        # 300 rejected, 1200 after the correction, then min(2400, 1600).
        self.assertEqual(budgets(server), [300, 1200, 1600])
        self.assertEqual(len(discarded), 1)
        self.assertEqual(discarded[0].choices[0].finish_reason, 'length')

    def test_no_length_retry_at_or_above_the_cap_or_when_off(self):
        for cap in (300, 200, 0, None):
            with self.subTest(cap=cap):
                server = Server(reply('cut', 'length'))
                response = create_chat_completion(
                    server, {'max_tokens': 300}, 'ollama', 'qwen3:8b',
                    length_retry_max_tokens=cap, retry_empty=True,
                )
                self.assertEqual(response.choices[0].finish_reason, 'length')
                self.assertEqual(len(server.requests), 1)

    def test_empty_answers_retry_once(self):
        for content in (None, '', '  ', '<think>x</think>', '<think>open'):
            with self.subTest(content=content):
                server = Server(reply(content), reply('Answer.'))
                response = create_chat_completion(
                    server, {'max_tokens': 300}, 'openai_compatible', 'm',
                    retry_empty=True,
                )
                self.assertEqual(
                    response.choices[0].message.content, 'Answer.')
                self.assertEqual(server.requests[0], server.requests[1])

    def test_empty_retry_is_opt_in_and_spares_tool_calls(self):
        server = Server(reply(''))
        create_chat_completion(server, {'max_tokens': 300}, 'openai', 'm')
        self.assertEqual(len(server.requests), 1)
        server = Server(reply(None, 'tool_calls', tool_calls=[object()]))
        create_chat_completion(server, {'max_tokens': 300}, 'openai', 'm',
                               retry_empty=True)
        self.assertEqual(len(server.requests), 1)
        server = Server(reply(None, 'stop', tool_calls=[object()]))
        create_chat_completion(server, {'max_tokens': 300}, 'openai', 'm',
                               retry_empty=True)
        self.assertEqual(len(server.requests), 1)

    def test_at_most_one_retry_whichever_trigger_fires(self):
        for answers in ((reply('cut', 'length'), reply('')),
                        (reply(''), reply('cut', 'length')),
                        (reply(''), reply(''))):
            with self.subTest(first=answers[0].choices[0].finish_reason):
                server = Server(*answers)
                response = create_chat_completion(
                    server, {'max_tokens': 300}, 'google', 'g',
                    length_retry_max_tokens=1600, retry_empty=True,
                )
                self.assertIs(response, answers[1])
                self.assertEqual(len(server.requests), 2)


def compatible_request(**settings):
    config = {f'LLMGuide.OpenAICompatible.{key}': value
              for key, value in settings.items()}
    return llm_providers.build_compatible_chat_request(
        'openai_compatible', 'local-model', [], config, 300,
        temperature=0.7, prefix='LLMGuide',
    )


class CompatibleReasoningFormatTests(unittest.TestCase):
    def setUp(self):
        llm_providers.reset_setting_warnings()

    def tearDown(self):
        llm_providers.reset_setting_warnings()

    def test_wire_shapes(self):
        self.assertNotIn('reasoning_effort', compatible_request())
        self.assertNotIn('extra_body', compatible_request(
            ReasoningFormat='reasoning'))
        self.assertEqual(compatible_request(
            ReasoningEffort='None')['reasoning_effort'], 'none')
        self.assertEqual(compatible_request(
            ReasoningEffort='high',
            ReasoningFormat='reasoning_effort')['reasoning_effort'], 'high')
        self.assertEqual(compatible_request(
            ReasoningEffort='none', ReasoningFormat='reasoning',
        )['extra_body'], {'reasoning': {'effort': 'none'}})
        self.assertEqual(compatible_request(
            ReasoningEffort='none', ReasoningFormat='Thinking',
        )['extra_body'], {'thinking': {'type': 'disabled'}})

    def test_unsendable_settings_warn_once_and_send_nothing(self):
        for settings in ({'ReasoningEffort': 'high',
                          'ReasoningFormat': 'thinking'},
                         {'ReasoningEffort': 'none',
                          'ReasoningFormat': 'bogus'}):
            with self.subTest(settings=settings):
                with self.assertLogs('llm_providers', 'WARNING') as logs:
                    request = compatible_request(**settings)
                    compatible_request(**settings)
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn('extra_body', request)
                self.assertNotIn('reasoning_effort', request)

    def test_startup_check_and_requests_share_one_warning(self):
        config = {'LLMGuide.OpenAICompatible.ReasoningEffort': 'high',
                  'LLMGuide.OpenAICompatible.ReasoningFormat': 'thinking'}
        with self.assertLogs('llm_providers', 'WARNING') as logs:
            self.assertTrue(llm_providers.
                            warn_unsendable_openai_compatible_reasoning(
                                config, prefix='LLMGuide'))
            llm_providers.build_compatible_chat_request(
                'openai_compatible', 'm', [], config, 300, prefix='LLMGuide')
        self.assertEqual(len(logs.output), 1)
        self.assertFalse(llm_providers.
                         warn_unsendable_openai_compatible_reasoning(
                             {}, prefix='LLMGuide'))

    def test_describe_and_scope_helpers(self):
        describe = llm_providers.describe_openai_compatible_reasoning
        self.assertEqual(describe({}, prefix='LLMGuide'), (True, None))
        key = 'LLMGuide.OpenAICompatible.'
        self.assertEqual(describe({key + 'ReasoningEffort': 'none',
                                   key + 'ReasoningFormat': 'reasoning'},
                                  prefix='LLMGuide'),
                         (True, "reasoning effort 'none' sent as reasoning"))
        for fmt in ('thinking', 'bogus'):
            with self.subTest(fmt=fmt):
                sendable, text = describe(
                    {key + 'ReasoningEffort': 'high',
                     key + 'ReasoningFormat': fmt}, prefix='LLMGuide')
                self.assertFalse(sendable)
                self.assertIn('not sent' if fmt == 'thinking'
                              else 'nothing is sent', text)
        scope = llm_providers.openai_compatible_target_scope
        config = {key + 'BaseUrl': ' http://a/v1 '}
        self.assertEqual(scope('openai_compatible', config,
                               prefix='LLMGuide'), 'http://a/v1')
        self.assertIsNone(scope('openrouter', config, prefix='LLMGuide'))

    def test_other_providers_ignore_the_keys(self):
        config = {'LLMGuide.OpenAICompatible.ReasoningEffort': 'none'}
        request = llm_providers.build_compatible_chat_request(
            'ollama', 'qwen3:8b', [], config, 300, prefix='LLMGuide')
        self.assertNotIn('extra_body', request)


def rejection(field, nested=False):
    param = f'extra_body.{field}' if nested else field
    return ProviderError(
        f'Unsupported parameter: {param}',
        body={'error': {'param': param, 'code': 'unsupported_parameter'}},
    )


class CompatibleReasoningRecoveryTests(unittest.TestCase):
    def setUp(self):
        llm_compat.reset_compatibility_cache()

    def tearDown(self):
        llm_compat.reset_compatibility_cache()

    def send(self, server, extra_body, scope='http://a/v1'):
        return create_chat_completion(
            server, {'max_tokens': 300, 'extra_body': extra_body},
            'openai_compatible', 'local-model', target_scope=scope,
        )

    def test_rejected_off_switch_is_dropped_once_per_server(self):
        for field, value, nested in (
                ('reasoning', {'effort': 'none'}, False),
                ('thinking', {'type': 'disabled'}, False),
                ('reasoning', {'effort': 'none'}, True)):
            with self.subTest(field=field, nested=nested):
                llm_compat.reset_compatibility_cache()
                extra = {field: value, 'keep': 1}
                server = Server(rejection(field, nested), reply())
                self.send(server, dict(extra))
                self.assertEqual(server.requests[0]['extra_body'], extra)
                self.assertEqual(server.requests[1]['extra_body'],
                                 {'keep': 1})
                # Remembered for this server only.
                again = Server(reply())
                self.send(again, dict(extra))
                self.assertEqual(again.requests[0]['extra_body'],
                                 {'keep': 1})
                other = Server(reply())
                self.send(other, dict(extra), scope='http://b/v1')
                self.assertEqual(other.requests[0]['extra_body'], extra)

    def test_a_real_effort_is_never_dropped(self):
        server = Server(rejection('reasoning'))
        with self.assertLogs('llm_compat', 'WARNING') as logs, \
                self.assertRaises(ProviderError):
            self.send(server, {'reasoning': {'effort': 'high'}})
        self.assertEqual(len(server.requests), 1)
        self.assertIn('OpenAICompatible.ReasoningEffort', logs.output[0])

    def test_a_different_field_is_never_mistaken_for_this_one(self):
        extra = {'reasoning': {'effort': 'none'}}
        for error in (
                ProviderError('Unknown parameter: reasoning_effort'),
                ProviderError('Unsupported parameter: reasoning_effort',
                              body={'error': {
                                  'param': 'reasoning_effort',
                                  'code': 'unsupported_parameter'}}),
                ProviderError('Unsupported parameter: thinking_budget')):
            with self.subTest(error=str(error)):
                llm_compat.reset_compatibility_cache()
                server = Server(error)
                with self.assertRaises(ProviderError):
                    self.send(server, dict(extra))
                self.assertEqual(len(server.requests), 1)
                # Nothing was learned: the next request still sends it.
                again = Server(reply())
                self.send(again, dict(extra))
                self.assertEqual(again.requests[0]['extra_body'], extra)

    def test_validation_error_for_the_field_is_recognized(self):
        for status, detail in (
                (422, [{'loc': ['body', 'reasoning'],
                        'type': 'extra_forbidden',
                        'msg': 'Extra inputs are not permitted'}]),
                (422, [{'loc': ['body', 'reasoning'],
                        'msg': 'extra fields not permitted'}])):
            with self.subTest(detail=detail):
                llm_compat.reset_compatibility_cache()
                error = ProviderError('Unprocessable Entity',
                                      status_code=status,
                                      body={'detail': detail})
                server = Server(error, reply())
                self.send(server, {'reasoning': {'effort': 'none'}})
                self.assertNotIn('extra_body', server.requests[1])
        # Another field's validation error does not count.
        llm_compat.reset_compatibility_cache()
        error = ProviderError('Unprocessable Entity', status_code=422,
                              body={'detail': [{
                                  'loc': ['body', 'reasoning_effort'],
                                  'type': 'extra_forbidden'}]})
        server = Server(error)
        with self.assertRaises(ProviderError):
            self.send(server, {'reasoning': {'effort': 'none'}})

    def test_rejection_evidence_must_name_this_field(self):
        cases = (
            ('Unsupported parameter: reasoning', 400, {}, True),
            ("'reasoning' is not supported by this model", 400, {}, True),
            ("create() got an unexpected keyword argument 'reasoning'",
             400, {}, True),
            ('Unrecognized request argument supplied: '
             'extra_body.reasoning', 400, {}, True),
            ('Unknown parameter: response_format for this reasoning '
             'model', 400, {}, False),
            ('Unknown parameter: reasoning_effort', 400, {}, False),
            ('Unsupported parameter: reasoning', 500, {}, False),
            ('x', 400, {'error': {'param': 'reasoning',
                                  'code': 'unknown_parameter'}}, True),
            ('x', 400, {'error': {'param': 'reasoning',
                                  'code': 'rate_limited'}}, False),
            ('Invalid request', 400, {'error': {
                'param': 'reasoning', 'code': 'invalid_request_error'}},
             False),
            ('Unsupported parameter: reasoning', 400, {'error': {
                'message': 'Unsupported parameter: reasoning',
                'param': 'reasoning', 'code': 'invalid_request_error'}},
             True),
            ('x', 422, {'detail': [{'loc': ['body', 'messages', 0,
                                            'reasoning'],
                                    'type': 'extra_forbidden'}]}, False),
            ('x', 422, {'detail': [{'loc': ['body', 'reasoning'],
                                    'type': 'extra_forbidden'}]}, True),
            ('x', 422, {'detail': [{'loc': ['body', 'extra_body',
                                            'reasoning'],
                                    'msg': 'Extra inputs are not '
                                           'permitted'}]}, True),
            ('x', 422, {'detail': [{'loc': ['reasoning'],
                                    'type': 'extra_forbidden'}]}, True),
        )
        for message, status, body, expected in cases:
            with self.subTest(message=message, body=body):
                error = ProviderError(message, status_code=status,
                                      body=body)
                self.assertIs(
                    llm_compat._is_extra_body_rejection(error, 'reasoning'),
                    expected)

    def test_generic_model_ids_keep_their_case(self):
        extra = {'reasoning': {'effort': 'none'}}

        def send(server, model):
            create_chat_completion(
                server, {'max_tokens': 300, 'extra_body': dict(extra)},
                'openai_compatible', model, target_scope='http://a/v1')

        send(Server(rejection('reasoning'), reply()), 'Tenant/Model')
        other = Server(reply())
        send(other, 'tenant/model')
        self.assertEqual(other.requests[0]['extra_body'], extra)
        same = Server(reply())
        send(same, 'Tenant/Model')
        self.assertNotIn('extra_body', same.requests[0])

    def test_top_level_effort_follows_the_same_guarantee(self):
        server = Server(rejection('reasoning_effort'))
        with self.assertLogs('llm_compat', 'WARNING') as logs, \
                self.assertRaises(ProviderError):
            create_chat_completion(
                server, {'max_tokens': 300, 'reasoning_effort': 'high'},
                'openai_compatible', 'local-model', target_scope='http://a')
        self.assertEqual(len(server.requests), 1)
        self.assertIn('OpenAICompatible.ReasoningEffort', logs.output[0])
        # "none" is dropped once and remembered; a later real effort on the
        # same server is still sent.
        server = Server(rejection('reasoning_effort'), reply(), reply())
        create_chat_completion(
            server, {'max_tokens': 300, 'reasoning_effort': 'none'},
            'openai_compatible', 'local-model', target_scope='http://a')
        self.assertNotIn('reasoning_effort', server.requests[1])
        create_chat_completion(
            server, {'max_tokens': 300, 'reasoning_effort': 'high'},
            'openai_compatible', 'local-model', target_scope='http://a')
        self.assertEqual(server.requests[2]['reasoning_effort'], 'high')

    def test_direct_openai_keeps_its_drop_rule(self):
        server = Server(rejection('reasoning_effort'), reply())
        create_chat_completion(
            server, {'max_completion_tokens': 300,
                     'reasoning_effort': 'high'}, 'openai', 'gpt-5-mini')
        self.assertNotIn('reasoning_effort', server.requests[1])

    def test_scope_paths_stay_case_sensitive(self):
        server = Server(rejection('reasoning'), reply(), reply(), reply())
        extra = {'reasoning': {'effort': 'none'}}
        self.send(server, dict(extra), scope='http://Host.Test/TenantA/')
        self.send(server, dict(extra), scope='HTTP://host.test/TenantA')
        self.send(server, dict(extra), scope='http://host.test/tenanta')
        bodies = [request['extra_body'] if 'extra_body' in request
                  else None for request in server.requests]
        # Learned on /TenantA (host and trailing slash normalized) ...
        self.assertIsNone(bodies[2])
        # ... but /tenanta is another server.
        self.assertEqual(bodies[3], extra)

    def test_other_providers_keep_their_rules(self):
        server = Server(rejection('reasoning'))
        with self.assertRaises(ProviderError):
            create_chat_completion(
                server, {'max_tokens': 300,
                         'extra_body': {'reasoning': {'effort': 'none'}}},
                'openrouter', 'vendor/model',
            )
        self.assertEqual(len(server.requests), 1)


if __name__ == '__main__':
    unittest.main()
