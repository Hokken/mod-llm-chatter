"""Config-driven LLM request building shared by the LLM modules.

Turns a module's flat config dict into provider request options: the
OpenAI-compatible request shape (token field, temperature, reasoning,
Google and OpenRouter options), Anthropic thinking and budget options,
generic openai_compatible client settings, OpenRouter attribution
headers, model aliases and response text extraction (including
strip_reasoning_wrappers, defined in llm_compat and re-exported here).
Clients, call loops, prompts and logging policy stay in each module.

Every function reads keys under a module prefix (keyword-only `prefix`,
'LLMChatter' or 'LLMGuide'). Fallbacks that differ between the modules
live in _MODULE_DEFAULTS, so a missing or invalid key behaves exactly as
that module did before this file was shared.

Mirrored verbatim in mod-llm-chatter and mod-llm-guide (tools/). Change
both copies in the same release; tests/test_shared_mirror.py enforces it.
Keep it free of module-specific imports: only the standard library and
llm_compat.
"""

import logging
import threading

from llm_compat import (  # noqa: F401 - strip_reasoning_wrappers re-export
    build_chat_options,
    needs_reasoning_token_multiplier,
    strip_reasoning_wrappers,
)

logger = logging.getLogger(__name__)

# Wire shapes for OpenAICompatible.ReasoningEffort on generic servers.
COMPATIBLE_REASONING_FORMATS = ('reasoning_effort', 'reasoning', 'thinking')
_warned_settings = set()
_warned_settings_lock = threading.Lock()


def _warn_once(key, message, *args):
    """Log a configuration warning once per process."""
    with _warned_settings_lock:
        if key in _warned_settings:
            return
        _warned_settings.add(key)
    logger.warning(message, *args)

GOOGLE_OPENAI_BASE_URL = (
    'https://generativelanguage.googleapis.com/v1beta/openai/'
)
OPENROUTER_BASE_URL = 'https://openrouter.ai/api/v1'

# Friendly names accepted for Google and OpenRouter models in both modules.
_COMMON_MODEL_ALIASES = {
    'openrouter-auto': 'openrouter/auto',
    'google-2.5-flash': 'gemini-2.5-flash',
    'google2.5-flash': 'gemini-2.5-flash',
    'gemini-2.5-flash': 'gemini-2.5-flash',
    'google-3.1-flash-lite': 'gemini-3.1-flash-lite',
    'google3.1-flash-lite': 'gemini-3.1-flash-lite',
    'gemini-3.1-flash-lite': 'gemini-3.1-flash-lite',
    'google-3-flash': 'gemini-3-flash-preview',
    'google3-flash': 'gemini-3-flash-preview',
    'gemini-3-flash': 'gemini-3-flash-preview',
    'gemini-3-flash-preview': 'gemini-3-flash-preview',
}

# Per-module fallbacks and model-alias policy.
#   model_aliases:   lower-case friendly name -> provider model ID
#   alias_providers: providers whose model IDs are resolved through
#                    model_aliases; None means every provider except
#                    openai_compatible, whose IDs belong to the user's
#                    own server and are always kept verbatim
#   google_max_tokens_multiplier: Google.MaxTokensMultiplier fallback
#                    for a missing or invalid value
#   flag_style:      how on/off keys such as Ollama.DisableThinking are
#                    read: 'exact' is on only for the string '1'; 'int'
#                    parses an integer and falls back to the key's
#                    default when the value is missing or not a number
_MODULE_DEFAULTS = {
    'LLMChatter': {
        'model_aliases': dict(
            _COMMON_MODEL_ALIASES,
            **{
                'haiku': 'claude-haiku-4-5-20251001',
                'gpt4o-mini': 'gpt-4o-mini',
                'gpt-4o-mini': 'gpt-4o-mini',
            },
        ),
        'alias_providers': None,
        'google_max_tokens_multiplier': 2,
        'flag_style': 'exact',
    },
    'LLMGuide': {
        'model_aliases': dict(_COMMON_MODEL_ALIASES),
        'alias_providers': frozenset(('google', 'openrouter')),
        'google_max_tokens_multiplier': 1,
        'flag_style': 'int',
    },
}


def module_defaults(prefix):
    """Return the fallback table of a module prefix.

    An unknown prefix raises KeyError instead of guessing a module.
    """
    return _MODULE_DEFAULTS[prefix]


def config_flag(config, key, default, *, prefix='LLMChatter'):
    """Read an on/off key the way the module always has.

    default is '1' (on) or '0' (off) and applies when the key is missing,
    and for the 'int' style also when the value is not a number.
    """
    raw = config.get(key, default)
    if module_defaults(prefix)['flag_style'] == 'int':
        try:
            return int(raw) == 1
        except (TypeError, ValueError):
            return int(default) == 1
    return str(raw).strip() == '1'


def resolve_model(model_name, provider=None, *, prefix='LLMChatter'):
    """Resolve friendly model aliases to provider model IDs.

    openai_compatible IDs belong to the user's server and are kept
    verbatim, so a local model named "haiku" is not remapped. Each
    module applies its own alias table to its own set of providers.
    """
    normalized = (model_name or '').strip()
    if provider == 'openai_compatible':
        return normalized
    defaults = module_defaults(prefix)
    scope = defaults['alias_providers']
    if scope is not None and provider not in scope:
        return normalized
    return defaults['model_aliases'].get(normalized.lower(), normalized)


def anthropic_thinking(config, *, prefix='LLMChatter'):
    """Return the configured Anthropic thinking option, or None."""
    value = str(config.get(
        f'{prefix}.Anthropic.Thinking', ''
    )).strip().lower()
    if value in ('disabled', 'off', 'none', '0'):
        return {'type': 'disabled'}
    if value == 'adaptive':
        return {'type': 'adaptive'}
    return None


def anthropic_request_options(
    model, config, max_tokens, temperature=None, *, prefix='LLMChatter',
):
    """Return the Anthropic output budget and optional request fields.

    Returns {'max_tokens': ..., 'extra_body': {...}}. temperature and
    thinking travel in extra_body so that
    llm_compat.create_anthropic_message can drop either one after an
    explicit rejection.
    """
    extra_body = {}
    if temperature is not None:
        extra_body['temperature'] = temperature
    thinking = anthropic_thinking(config, prefix=prefix)
    if thinking:
        extra_body['thinking'] = thinking
    return {
        'max_tokens': effective_max_tokens(
            'anthropic', model, config, max_tokens, prefix=prefix,
        ),
        'extra_body': extra_body,
    }


def openrouter_headers(config, *, prefix='LLMChatter'):
    """Build optional OpenRouter app-attribution headers, or None."""
    headers = {}
    referer = str(config.get(
        f'{prefix}.OpenRouter.HttpReferer', ''
    )).strip()
    title = str(config.get(
        f'{prefix}.OpenRouter.Title', ''
    )).strip()
    if referer:
        headers['HTTP-Referer'] = referer
    if title:
        headers['X-OpenRouter-Title'] = title
    return headers or None


def _openrouter_reasoning_effort(config, prefix):
    """Return the configured OpenRouter reasoning effort."""
    effort = str(config.get(
        f'{prefix}.OpenRouter.ReasoningEffort', ''
    )).strip()
    return effort or None


def _openrouter_reasoning_enabled(config, prefix):
    """Return whether OpenRouter reasoning needs extra output budget."""
    effort = _openrouter_reasoning_effort(config, prefix)
    return bool(effort) and effort.lower() != 'none'


def compatible_reasoning_effort(provider, config, *, prefix='LLMChatter'):
    """Return the effort that can affect parameter compatibility."""
    if provider == 'openai':
        return config.get(
            f'{prefix}.OpenAI.ReasoningEffort', ''
        )
    if provider == 'openrouter':
        return _openrouter_reasoning_effort(config, prefix)
    return None


def compatible_reasoning_token_multiplier(
    provider, config, *, prefix='LLMChatter',
):
    """Return the retry budget multiplier for direct OpenAI."""
    if provider != 'openai':
        return 1.0
    try:
        multiplier = float(config.get(
            f'{prefix}.OpenAI.MaxTokensMultiplier', 4
        ))
    except (TypeError, ValueError):
        multiplier = 4.0
    return max(1.0, min(multiplier, 8.0))


def _apply_openrouter_options(kwargs, config, prefix):
    """Attach opt-in OpenRouter reasoning request options."""
    effort = _openrouter_reasoning_effort(config, prefix)
    if not effort:
        return

    # Unlike Google, "none" is sent explicitly so hybrid models are
    # forced into their non-reasoning mode instead of using defaults.
    # Normalize only the "none" sentinel; other values keep their
    # configured case since supported effort spellings vary by model.
    if effort.lower() == 'none':
        effort = 'none'
    reasoning = {'effort': effort}
    if str(config.get(
        f'{prefix}.OpenRouter.ReasoningExclude', '0'
    )).strip() == '1':
        reasoning['exclude'] = True
    kwargs['extra_body'] = {'reasoning': reasoning}


def reset_setting_warnings():
    """Forget which configuration warnings were logged (focused tests)."""
    with _warned_settings_lock:
        _warned_settings.clear()


def _unsendable_reasoning_warning(config, prefix):
    """Return (warn-once key, message, args) for an unsendable setting."""
    effort_key = f'{prefix}.OpenAICompatible.ReasoningEffort'
    format_key = f'{prefix}.OpenAICompatible.ReasoningFormat'
    effort = str(config.get(effort_key, '')).strip()
    if not effort:
        return None
    wire_format = str(config.get(
        format_key, 'reasoning_effort'
    )).strip().lower() or 'reasoning_effort'
    if wire_format not in COMPATIBLE_REASONING_FORMATS:
        return (
            ('unknown-format', format_key, wire_format),
            "Unknown %s %r; reasoning setting not sent. Use one of: %s.",
            (format_key, wire_format,
             ', '.join(COMPATIBLE_REASONING_FORMATS)),
        )
    if wire_format == 'thinking' and effort.lower() != 'none':
        return (
            ('thinking-effort', format_key, effort.lower()),
            "%s = thinking can only switch reasoning off; %s = %r is "
            "not sent. Use none, or another ReasoningFormat.",
            (format_key, effort_key, effort),
        )
    return None


def warn_unsendable_openai_compatible_reasoning(
    config, *, prefix='LLMChatter',
):
    """Log, once per process, why the reasoning setting is not sent.

    Startup diagnostics and request building share this warning, so a
    bad setting is reported exactly once. Returns True when unsendable.
    """
    warning = _unsendable_reasoning_warning(config, prefix)
    if warning is None:
        return False
    key, message, args = warning
    _warn_once(key, message, *args)
    return True


def _apply_openai_compatible_options(kwargs, config, prefix):
    """Attach the opt-in reasoning switch of a generic compatible server.

    OpenAICompatible.ReasoningEffort empty sends nothing. Its wire shape
    comes from OpenAICompatible.ReasoningFormat because servers disagree:
      reasoning_effort  top-level reasoning_effort (OpenAI style)
      reasoning         extra_body {"reasoning": {"effort": ...}}
      thinking          extra_body {"thinking": {"type": "disabled"}};
                        only the effort "none" can be expressed
    """
    effort_key = f'{prefix}.OpenAICompatible.ReasoningEffort'
    format_key = f'{prefix}.OpenAICompatible.ReasoningFormat'
    effort = str(config.get(effort_key, '')).strip()
    if not effort:
        return
    if effort.lower() == 'none':
        effort = 'none'
    if warn_unsendable_openai_compatible_reasoning(config, prefix=prefix):
        return
    wire_format = str(config.get(
        format_key, 'reasoning_effort'
    )).strip().lower() or 'reasoning_effort'
    if wire_format == 'reasoning_effort':
        kwargs['reasoning_effort'] = effort
        return
    extra = dict(kwargs.get('extra_body') or {})
    if wire_format == 'reasoning':
        extra['reasoning'] = {'effort': effort}
    else:
        extra['thinking'] = {'type': 'disabled'}
    kwargs['extra_body'] = extra


def describe_openai_compatible_reasoning(config, *, prefix='LLMChatter'):
    """Return (sendable, text) describing the generic reasoning switch.

    (True, None) when OpenAICompatible.ReasoningEffort is empty (nothing
    is sent). For diagnostics such as startup logs and health checks.
    """
    effort = str(config.get(
        f'{prefix}.OpenAICompatible.ReasoningEffort', ''
    )).strip()
    if not effort:
        return True, None
    wire_format = str(config.get(
        f'{prefix}.OpenAICompatible.ReasoningFormat', 'reasoning_effort'
    )).strip().lower() or 'reasoning_effort'
    if wire_format not in COMPATIBLE_REASONING_FORMATS:
        return False, (
            f"unknown ReasoningFormat {wire_format!r}; nothing is sent "
            f"(use {', '.join(COMPATIBLE_REASONING_FORMATS)})"
        )
    if wire_format == 'thinking' and effort.lower() != 'none':
        return False, (
            f"ReasoningFormat thinking can only send effort none; "
            f"{effort!r} is not sent"
        )
    return True, f"reasoning effort {effort!r} sent as {wire_format}"


def openai_compatible_target_scope(provider, config, *, prefix='LLMChatter'):
    """Return the override-cache scope of a target: its base URL or None.

    Pass it as llm_compat.create_chat_completion(target_scope=...), so
    corrections learned on one generic server never apply to another.
    """
    if provider != 'openai_compatible':
        return None
    return openai_compatible_client_kwargs(config, prefix=prefix)['base_url']


def openai_compatible_client_kwargs(config, *, prefix='LLMChatter'):
    """Build OpenAI client kwargs for a generic compatible server.

    Only the base URL and key are sent: no vendor headers or options.
    Local servers often need no key, but the SDK rejects an empty one.
    """
    base_url = str(config.get(
        f'{prefix}.OpenAICompatible.BaseUrl', ''
    )).strip()
    api_key = str(config.get(
        f'{prefix}.OpenAICompatible.ApiKey', ''
    )).strip()
    return {
        'base_url': base_url,
        'api_key': api_key or 'not-needed',
    }


def openai_compatible_target_error(
    config, model_key=None, *, prefix='LLMChatter',
):
    """Return why an openai_compatible target is unusable, or None.

    There are no defaults, so the base URL and the model under
    model_key (default: <prefix>.Model) must both be set.
    """
    if model_key is None:
        model_key = f'{prefix}.Model'
    base_url_key = f'{prefix}.OpenAICompatible.BaseUrl'
    if not str(config.get(base_url_key, '')).strip():
        return f"{base_url_key} is empty"
    if not str(config.get(model_key, '')).strip():
        return f"{model_key} is empty"
    return None


def _google_reasoning_effort(config, prefix):
    """Return Gemini OpenAI-compatible reasoning effort."""
    if _google_thinking_config(config, prefix):
        return None
    effort = str(config.get(
        f'{prefix}.Google.ReasoningEffort', 'minimal'
    )).strip().lower()
    if not effort or effort in ('0', 'none', 'off', 'disabled'):
        return None
    return effort


def _google_thinking_config(config, prefix):
    """Return Gemini thinking_config for OpenAI compatibility."""
    key = f'{prefix}.Google.ThinkingBudget'
    raw_budget = str(config.get(key, '')).strip()
    if not raw_budget:
        return None
    try:
        return {'thinking_budget': int(raw_budget)}
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r", key, raw_budget)
        return None


def _apply_google_options(kwargs, config, prefix):
    """Attach Gemini-specific OpenAI compatibility options."""
    thinking_config = _google_thinking_config(config, prefix)
    if thinking_config:
        kwargs['extra_body'] = {
            'extra_body': {
                'google': {
                    'thinking_config': thinking_config,
                },
            },
        }
        return

    effort = _google_reasoning_effort(config, prefix)
    if effort:
        kwargs['reasoning_effort'] = effort


def effective_max_tokens(
    provider, model, config, max_tokens, *, prefix='LLMChatter',
):
    """Adjust the output budget by the provider's configured multiplier."""
    if provider == 'google':
        config_key = f'{prefix}.Google.MaxTokensMultiplier'
        default_multiplier = module_defaults(prefix)[
            'google_max_tokens_multiplier'
        ]
    elif provider == 'anthropic':
        config_key = f'{prefix}.Anthropic.MaxTokensMultiplier'
        default_multiplier = 1
    elif (
        provider == 'openai'
        and needs_reasoning_token_multiplier(
            provider,
            model,
            compatible_reasoning_effort(provider, config, prefix=prefix),
        )
    ):
        return int(
            max_tokens
            * compatible_reasoning_token_multiplier(
                provider, config, prefix=prefix,
            )
        )
    elif (
        provider == 'openrouter'
        and _openrouter_reasoning_enabled(config, prefix)
    ):
        config_key = f'{prefix}.OpenRouter.MaxTokensMultiplier'
        default_multiplier = 1
    else:
        return max_tokens

    try:
        multiplier = float(config.get(
            config_key, default_multiplier
        ))
    except (TypeError, ValueError):
        multiplier = float(default_multiplier)
    multiplier = max(1.0, min(multiplier, 8.0))
    return int(max_tokens * multiplier)


def build_compatible_chat_request(
    provider,
    model,
    messages,
    config,
    max_tokens,
    temperature=None,
    *,
    prefix='LLMChatter',
):
    """Build the request shape for an OpenAI-compatible provider.

    Callers that send tools add tools and tool_choice to the result.
    """
    kwargs = {
        'model': model,
        'messages': messages,
    }
    kwargs.update(build_chat_options(
        provider,
        model,
        effective_max_tokens(
            provider, model, config, max_tokens, prefix=prefix,
        ),
        temperature=temperature,
        reasoning_effort=compatible_reasoning_effort(
            provider, config, prefix=prefix,
        ),
    ))
    if provider == 'google':
        _apply_google_options(kwargs, config, prefix)
    elif provider == 'openrouter':
        _apply_openrouter_options(kwargs, config, prefix)
    elif provider == 'ollama' and config_flag(
        config, f'{prefix}.Ollama.DisableThinking', '1', prefix=prefix,
    ):
        kwargs['reasoning_effort'] = 'none'
    elif provider == 'openai_compatible':
        _apply_openai_compatible_options(kwargs, config, prefix)
    return kwargs


def extract_anthropic_text(response):
    """Join an Anthropic response's text blocks, skipping thinking."""
    blocks = getattr(response, 'content', None) or []
    return ''.join(
        block.text for block in blocks
        if getattr(block, 'type', 'text') == 'text'
        and isinstance(getattr(block, 'text', None), str)
    ).strip()


def extract_chat_text(response, label=''):
    """Extract text from an OpenAI-compatible chat response, or None."""
    choice = response.choices[0]
    message = choice.message
    content = getattr(message, 'content', None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                text = part.get('text')
            else:
                text = getattr(part, 'text', None)
            if text:
                parts.append(text)
        if parts:
            return ''.join(parts).strip()

    finish_reason = getattr(choice, 'finish_reason', None)
    tool_calls = getattr(message, 'tool_calls', None)
    logger.warning(
        "LLM returned no text content (%s): "
        "finish_reason=%s tool_calls=%s",
        label, finish_reason, bool(tool_calls),
    )
    return None
