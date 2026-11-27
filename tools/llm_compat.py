"""Model-aware OpenAI-compatible request construction and recovery.

Provider APIs expose a common Chat Completions shape, but individual
models do not accept every optional parameter.  This module keeps those
differences out of the feature call sites and learns narrowly-scoped
fallbacks when a provider explicitly rejects a parameter.

Mirrored verbatim in mod-llm-chatter and mod-llm-guide (tools/). Change
both copies in the same release; tests/test_shared_mirror.py enforces it.
Keep it free of module-specific config keys and imports.
"""

import logging
from copy import deepcopy
import re
import threading
from urllib.parse import urlsplit, urlunsplit


logger = logging.getLogger(__name__)

_MODEL_OVERRIDES = {}
_MODEL_OVERRIDES_LOCK = threading.Lock()

# First match wins: verified model capabilities precede family fallbacks.
# Columns: model pattern, request profile, explicit "none" effort support.
# GPT-6 Astra and GPT-6.1 Sol deliberately use the reasoning fallback.
_OPENAI_MODEL_PROFILES = (
    (r"^gpt-6-(?:luna|sol)$", "reasoning", True),
    (r"^gpt-5\.\d", "reasoning", True),
    (r"^(?:gpt-5|gpt-6|o1|o3|o4)", "reasoning", False),
    (r"^(?:gpt-3\.5|gpt-4|chatgpt-4)", "sampling", False),
)

_REJECTION_MARKERS = (
    "unsupported",
    "not supported",
    "does not support",
    "unknown parameter",
    "unrecognized parameter",
    "unexpected keyword",
    "only the default",
    "deprecated",
)

_REJECTION_CODES = {
    "invalid_parameter",
    "unsupported_parameter",
    "unsupported_value",
}

_GENERIC_REJECTION_CODES = {
    "invalid_request_error",
}

# Optional Anthropic request fields that may be dropped after an
# explicit rejection, in the order they are checked.
_ANTHROPIC_OPTIONAL_FIELDS = ("temperature", "thinking")

# OpenRouter answers 404 with this routing step when no endpoint of the
# model accepts every requested parameter (only enforced when
# provider.require_parameters is set, as structured output does).
_OPENROUTER_PARAMETER_STEP = "filter_by_parameters"
_OPENROUTER_PARAMETER_MESSAGE = (
    "no endpoints found that can handle the requested parameters"
)
# Learned per model: drop reasoning {effort: none} from requests that
# require every parameter. Other requests keep it, because without
# require_parameters an endpoint that honours it can still be chosen.
_OMIT_REQUIRED_NONE_REASONING = "omit_none_reasoning_when_required"


def _normalized_target(provider, model, scope=None):
    """Return the override-cache key of a provider/model target.

    scope (the base URL of a generic openai_compatible server) keeps
    corrections learned on one server from applying to another server
    that happens to serve a model with the same ID.
    """
    provider = str(provider or "").strip().lower()
    model = str(model or "").strip()
    # A generic server's model IDs are opaque and sent verbatim, so
    # "Tenant/Model" and "tenant/model" may be different models there.
    if provider != "openai_compatible":
        model = model.lower()
    target = (provider, model)
    scope = _normalized_scope(scope)
    return target + (scope,) if scope else target


def _normalized_scope(scope):
    """Normalize a base URL: lowercase scheme and host, keep the path.

    Paths (and user info) can be case-sensitive, so /TenantA and
    /tenanta stay separate servers.
    """
    text = str(scope or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text.rstrip("/")
    if not parts.scheme or not parts.netloc:
        return text.rstrip("/")
    userinfo, at, hostport = parts.netloc.rpartition("@")
    return urlunsplit((
        parts.scheme.lower(),
        userinfo + at + hostport.lower(),
        parts.path.rstrip("/"),
        parts.query,
        "",
    ))


def _openai_model_name(provider, model):
    """Return an OpenAI model ID, including OpenRouter-routed IDs."""
    provider, model = _normalized_target(provider, model)
    if provider == "openrouter" and model.startswith("openai/"):
        model = model.split("/", 1)[1]
    elif provider != "openai":
        return ""
    if model.startswith("ft:"):
        model = model.split(":", 2)[1]
    return model


def _openai_model_profile(provider, model):
    """Resolve model capabilities independently of provider transport."""
    model_name = _openai_model_name(provider, model)
    for pattern, profile, supports_none in _OPENAI_MODEL_PROFILES:
        if re.match(pattern, model_name):
            return profile, supports_none
    return "safe-default", False


def needs_reasoning_token_multiplier(
    provider, model, reasoning_effort=None
):
    """Return whether hidden reasoning can consume the output budget."""
    provider, _ = _normalized_target(provider, model)
    capabilities = model_capabilities(provider, model)
    if provider != "openai" or not capabilities["reasoning_effort"]:
        return False
    effort = str(reasoning_effort or "").strip().lower()
    if effort == "none":
        return (
            not capabilities["reasoning_effort_none"]
            or _cached_overrides(provider, model).get(
                "omit_reasoning_effort", False
            )
        )
    return True


def model_capabilities(provider, model):
    """Resolve a conservative request profile for a model target."""
    provider, _ = _normalized_target(provider, model)
    profile, supports_none = _openai_model_profile(provider, model)
    reasoning = profile == "reasoning"

    if provider == "openai":
        return {
            "profile": profile,
            "token_field": "max_completion_tokens",
            "temperature": profile == "sampling",
            "reasoning_effort": reasoning,
            "reasoning_effort_none": supports_none,
        }

    return {
        "profile": "openai-compatible",
        "token_field": "max_tokens",
        "temperature": not reasoning,
        "reasoning_effort": False,
        "reasoning_effort_none": supports_none,
    }


def _cached_overrides(provider, model, scope=None):
    key = _normalized_target(provider, model, scope)
    with _MODEL_OVERRIDES_LOCK:
        return dict(_MODEL_OVERRIDES.get(key, {}))


def _remember_override(provider, model, name, value, scope=None):
    key = _normalized_target(provider, model, scope)
    with _MODEL_OVERRIDES_LOCK:
        _MODEL_OVERRIDES.setdefault(key, {})[name] = value


def _openrouter_reasoning(kwargs):
    """Return the OpenRouter reasoning object of a request, or {}."""
    extra = kwargs.get("extra_body")
    reasoning = extra.get("reasoning") if isinstance(extra, dict) else None
    return reasoning if isinstance(reasoning, dict) else {}


def _requires_all_parameters(kwargs):
    extra = kwargs.get("extra_body")
    routing = extra.get("provider") if isinstance(extra, dict) else None
    return isinstance(routing, dict) and bool(
        routing.get("require_parameters")
    )


def _omit_openrouter_reasoning(kwargs):
    """Remove the reasoning object without mutating the caller's dict."""
    extra = dict(kwargs.get("extra_body") or {})
    extra.pop("reasoning", None)
    if extra:
        kwargs["extra_body"] = extra
    else:
        kwargs.pop("extra_body", None)


# extra_body switches a generic openai_compatible server may reject.
_COMPATIBLE_REASONING_FIELDS = ("reasoning", "thinking")


def _extra_body_field(kwargs, field):
    """Return kwargs['extra_body'][field], or None."""
    extra = kwargs.get("extra_body")
    return extra.get(field) if isinstance(extra, dict) else None


def _omit_extra_body_field(kwargs, field):
    """Drop one extra_body field, keeping the others and the caller's dict."""
    extra = dict(kwargs.get("extra_body") or {})
    extra.pop(field, None)
    if extra:
        kwargs["extra_body"] = extra
    else:
        kwargs.pop("extra_body", None)


def _is_none_effort(value):
    return str(value or "").strip().lower() == "none"


def _is_non_reasoning_request(field, value):
    """Return whether an extra_body option only asks for no reasoning."""
    if not isinstance(value, dict):
        return False
    if field == "reasoning":
        return str(value.get("effort", "")).strip().lower() == "none"
    if field == "thinking":
        return str(value.get("type", "")).strip().lower() == "disabled"
    return False


# Validation errors that reject an unexpected request field (FastAPI and
# pydantic based servers answer 422 with these).
_EXTRA_FIELD_TYPES = {"extra_forbidden", "value_error.extra"}
_EXTRA_FIELD_MESSAGES = ("extra inputs are not permitted", "extra fields")
# Structured codes that reject the named param, beyond _REJECTION_CODES.
_UNKNOWN_FIELD_CODES = {"unknown_parameter", "unrecognized_parameter"}


def _extra_body_locations(field):
    """Validation locations of a top-level or extra_body-wrapped field."""
    return (
        [field], ["body", field],
        ["extra_body", field], ["body", "extra_body", field],
    )


def _names_rejected_field(message, field):
    """Return whether a normalized message rejects exactly this field.

    The field must be the object of a rejection phrase ("unsupported
    parameter: reasoning", "unexpected keyword argument 'reasoning'") or
    its subject ("'reasoning' is not supported"). Mentioning the word
    elsewhere ("... for this reasoning model") does not count, nor does a
    longer identifier such as reasoning_effort.
    """
    name = rf"(?:extra_body_)?{re.escape(field)}(?![a-z0-9_])"
    quote = "['\"`]?"
    before = (
        r"(?:unsupported|unknown|unrecognized|unexpected|invalid|"
        r"extra|disallowed)\s+(?:request\s+)?"
        r"(?:parameter|argument|field|key|input|property|"
        r"keyword(?:\s+argument)?)s?(?:\s+supplied)?\s*[:=]?\s*"
        + quote + name
    )
    after = (
        r"(?<![a-z0-9_])" + quote + name + quote
        + r"\s+(?:is\s+|are\s+)?(?:not\s+(?:supported|permitted|allowed|"
        r"recognized)|unsupported|unrecognized|unknown|forbidden)"
    )
    return bool(re.search(before, message) or re.search(after, message))


def _is_extra_body_rejection(error, field):
    """Match a client error that rejects exactly this extra_body field.

    Accepted evidence, for status 400 or 422 only:
      - a structured param naming the field (reasoning or
        extra_body.reasoning) with a rejection code, or with a generic
        or missing code plus a message that names the field as rejected;
      - a validation entry (extra_forbidden / "extra inputs are not
        permitted") located exactly at the top-level or extra_body
        field, never at a nested property such as messages[0].reasoning;
      - otherwise a message that names the field as rejected.
    Unrelated errors propagate unchanged and nothing is learned.
    """
    if _error_status(error) not in (400, 422):
        return False
    names = {field, f"extra_body_{field}"}
    body = _error_body(error)
    message = _normalize_parameter(str(body.get("message") or error))
    structured_param = _normalize_parameter(body.get("param"))
    if structured_param:
        if structured_param not in names:
            return False
        code = _normalize_parameter(body.get("code"))
        if code in _REJECTION_CODES or code in _UNKNOWN_FIELD_CODES:
            return True
        if code and code not in _GENERIC_REJECTION_CODES:
            return False
        return _names_rejected_field(message, field)
    detail = body.get("detail")
    if isinstance(detail, list):
        locations = _extra_body_locations(field)
        for entry in detail:
            if not isinstance(entry, dict):
                continue
            location = [
                _normalize_parameter(part)
                for part in entry.get("loc") or []
            ]
            if location not in locations:
                continue
            kind = str(entry.get("type", "")).strip().lower()
            text = str(entry.get("msg", "")).strip().lower()
            if kind in _EXTRA_FIELD_TYPES or any(
                marker in text for marker in _EXTRA_FIELD_MESSAGES
            ):
                return True
        return False
    return _names_rejected_field(message, field)


def _apply_cached_overrides(kwargs, provider, model, scope=None):
    overrides = _cached_overrides(provider, model, scope)
    for field in _COMPATIBLE_REASONING_FIELDS:
        value = _extra_body_field(kwargs, field)
        if (
            overrides.get(f"omit_extra_body_{field}")
            and value is not None
            and _is_non_reasoning_request(field, value)
        ):
            _omit_extra_body_field(kwargs, field)
    if (
        overrides.get(_OMIT_REQUIRED_NONE_REASONING)
        and _requires_all_parameters(kwargs)
        and str(_openrouter_reasoning(kwargs).get("effort", ""))
        .strip().lower() == "none"
    ):
        _omit_openrouter_reasoning(kwargs)
    if overrides.get("omit_temperature"):
        kwargs.pop("temperature", None)
    if overrides.get("omit_reasoning_effort") and (
        provider != "openai_compatible"
        or _is_none_effort(kwargs.get("reasoning_effort"))
    ):
        kwargs.pop("reasoning_effort", None)

    token_field = overrides.get("token_field")
    if token_field == "max_completion_tokens" and "max_tokens" in kwargs:
        kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
    elif token_field == "max_tokens" and "max_completion_tokens" in kwargs:
        kwargs["max_tokens"] = kwargs.pop("max_completion_tokens")


def build_chat_options(
    provider,
    model,
    max_tokens,
    temperature=None,
    reasoning_effort=None,
):
    """Build model-compatible optional Chat Completions parameters."""
    capabilities = model_capabilities(provider, model)
    kwargs = {
        capabilities["token_field"]: max_tokens,
    }
    effort = str(reasoning_effort or "").strip().lower()
    supports_temperature = (
        capabilities["temperature"]
        or (
            effort == "none"
            and capabilities["reasoning_effort_none"]
        )
    )
    if temperature is not None and supports_temperature:
        kwargs["temperature"] = temperature

    if (
        capabilities["reasoning_effort"]
        and effort
        and effort not in ("off", "disabled")
        and (
            effort != "none"
            or capabilities["reasoning_effort_none"]
        )
    ):
        kwargs["reasoning_effort"] = effort

    _apply_cached_overrides(kwargs, provider, model)
    return kwargs


def describe_model_compatibility(
    provider, model, reasoning_effort=None
):
    """Return a concise description suitable for startup logs."""
    capabilities = model_capabilities(provider, model)
    options = build_chat_options(
        provider,
        model,
        1,
        temperature=0.5,
        reasoning_effort=reasoning_effort,
    )
    temperature = (
        "custom" if "temperature" in options else "provider-default"
    )
    if str(provider).strip().lower() == "openai":
        effort = options.get("reasoning_effort", "omitted")
    else:
        effort = "provider-specific"
    token_field = (
        "max_completion_tokens"
        if "max_completion_tokens" in options
        else "max_tokens"
    )
    return (
        f"profile={capabilities['profile']}, "
        f"token_limit={token_field}, temperature={temperature}, "
        f"reasoning_effort={effort}"
    )


def _error_status(error):
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    try:
        return int(status)
    except (TypeError, ValueError):
        return None


def _error_body(error):
    body = getattr(error, "body", None)
    if not isinstance(body, dict):
        return {}
    nested = body.get("error")
    return nested if isinstance(nested, dict) else body


def _normalize_parameter(value):
    return str(value or "").lower().replace("-", "_").replace(".", "_")


def _is_parameter_rejection(error, parameter):
    """Match only a client error that rejects the named parameter."""
    if _error_status(error) not in (400, 422):
        return False

    body = _error_body(error)
    structured_param = _normalize_parameter(body.get("param"))
    structured_code = _normalize_parameter(body.get("code"))
    if structured_param:
        if structured_param != parameter:
            return False
        if structured_code in _REJECTION_CODES:
            return True
        if (
            structured_code
            and structured_code not in _GENERIC_REJECTION_CODES
        ):
            return False

    message = _normalize_parameter(str(error))
    markers = "|".join(re.escape(marker) for marker in _REJECTION_MARKERS)
    parameter_pattern = re.escape(parameter)
    return bool(re.search(
        rf"(?:{parameter_pattern}.{{0,100}}(?:{markers})|"
        rf"(?:{markers}).{{0,100}}{parameter_pattern})",
        message,
    ))


def _is_openrouter_parameter_routing_failure(error):
    """Match OpenRouter's "no endpoint accepts these parameters" 404."""
    if _error_status(error) != 404:
        return False
    body = _error_body(error)
    metadata = body.get("metadata")
    if isinstance(metadata, dict) and metadata.get("failed_routing_step"):
        return _normalize_parameter(
            str(metadata["failed_routing_step"]).replace(" ", "_")
        ) == _OPENROUTER_PARAMETER_STEP
    message = str(body.get("message") or error).lower()
    return _OPENROUTER_PARAMETER_MESSAGE in message


def _adjust_rejected_parameters(
    kwargs,
    provider,
    model,
    error,
    changed_fields,
    reasoning_token_multiplier,
    scope=None,
):
    """Apply one safe correction for an explicit parameter rejection."""

    def remember(name, value):
        _remember_override(provider, model, name, value, scope=scope)

    # reasoning {effort: none} only asks hybrid models not to think.
    # When no endpoint accepts it together with the other required
    # parameters (e.g. a JSON schema on a non-reasoning model), sending
    # it cannot help, so retry without it. The override is remembered
    # only after the retry succeeds (see create_chat_completion).
    if (
        provider == "openrouter"
        and "openrouter_reasoning" not in changed_fields
        and _requires_all_parameters(kwargs)
        and str(_openrouter_reasoning(kwargs).get("effort", ""))
        .strip().lower() == "none"
        and _is_openrouter_parameter_routing_failure(error)
    ):
        _omit_openrouter_reasoning(kwargs)
        changed_fields.add("openrouter_reasoning")
        return (
            "omitted reasoning effort none, which no endpoint accepts "
            "together with the other required parameters"
        )

    # Generic servers disagree on how to switch reasoning off; the
    # configured extra_body form may be unknown to this one. Dropping a
    # non-reasoning request ({effort: none} / {type: disabled}) only
    # restores the server default. A real effort is the user's explicit
    # choice and is never dropped silently.
    if provider == "openai_compatible":
        for field in _COMPATIBLE_REASONING_FIELDS:
            value = _extra_body_field(kwargs, field)
            if (
                value is None
                or f"extra_body.{field}" in changed_fields
                or not _is_extra_body_rejection(error, field)
            ):
                continue
            if not _is_non_reasoning_request(field, value):
                return None
            _omit_extra_body_field(kwargs, field)
            changed_fields.add(f"extra_body.{field}")
            remember(f"omit_extra_body_{field}", True)
            return f"omitted unsupported {field} option"

    if (
        "temperature" in kwargs
        and "temperature" not in changed_fields
        and _is_parameter_rejection(error, "temperature")
    ):
        kwargs.pop("temperature", None)
        changed_fields.add("temperature")
        remember("omit_temperature", True
        )
        return "omitted unsupported temperature"

    if (
        "reasoning_effort" in kwargs
        and "reasoning_effort" not in changed_fields
        and _is_parameter_rejection(error, "reasoning_effort")
    ):
        # On a generic server the effort was set explicitly through
        # OpenAICompatible.ReasoningEffort: only "none" may be dropped.
        if provider == "openai_compatible" and not _is_none_effort(
            kwargs.get("reasoning_effort")
        ):
            return None
        rejected_effort = str(
            kwargs.pop("reasoning_effort", "")
        ).strip().lower()
        changed_fields.add("reasoning_effort")
        remember("omit_reasoning_effort", True
        )
        if rejected_effort == "none":
            if "temperature" in kwargs:
                kwargs.pop("temperature", None)
                changed_fields.add("temperature")
            remember("omit_temperature", True
            )
            token_field = (
                "max_completion_tokens"
                if "max_completion_tokens" in kwargs
                else "max_tokens" if "max_tokens" in kwargs
                else None
            )
            if token_field:
                kwargs[token_field] = int(
                    kwargs[token_field]
                    * reasoning_token_multiplier
                )
            return (
                "omitted unsupported reasoning_effort and expanded "
                "the default-reasoning budget"
            )
        return "omitted unsupported reasoning_effort"

    if (
        "max_tokens" in kwargs
        and "token_field" not in changed_fields
        and _is_parameter_rejection(error, "max_tokens")
    ):
        kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
        changed_fields.add("token_field")
        remember("token_field",
            "max_completion_tokens",
        )
        return "changed max_tokens to max_completion_tokens"

    if (
        "max_completion_tokens" in kwargs
        and "token_field" not in changed_fields
        and _is_parameter_rejection(
            error, "max_completion_tokens"
        )
    ):
        kwargs["max_tokens"] = kwargs.pop("max_completion_tokens")
        changed_fields.add("token_field")
        remember("token_field", "max_tokens"
        )
        return "changed max_completion_tokens to max_tokens"

    return None


def create_chat_completion(
    operation,
    request_kwargs,
    provider,
    model,
    request_logger=None,
    reasoning_token_multiplier=1,
    *,
    target_scope=None,
    length_retry_max_tokens=None,
    retry_empty=False,
    on_discarded=None,
):
    """Call Chat Completions and learn explicit compatibility fixes.

    Only invalid-parameter failures are retried. Authentication,
    availability, rate-limit, timeout, and content errors propagate
    unchanged to the normal provider error handling.

    target_scope: base URL of a generic openai_compatible server, so
    learned corrections stay with that server.

    Opt-in incomplete-answer retry, at most one per call:
      length_retry_max_tokens: when the answer stops at the token limit
        and the budget actually sent is below this cap, resend once with
        min(budget * 2, cap).
      retry_empty: when the answer stops normally with no tool call and
        no text (empty, whitespace, or only reasoning wrappers), resend
        the same request once.
      on_discarded: called with the response that was retried, so the
        caller can count its usage.
    The retry starts from the corrected request, never from the caller's
    original kwargs. Callers decide what an answer that is still
    incomplete means.
    """
    active_logger = request_logger or logger
    kwargs = dict(request_kwargs)
    _apply_cached_overrides(kwargs, provider, model, target_scope)
    try:
        reasoning_token_multiplier = float(
            reasoning_token_multiplier
        )
    except (TypeError, ValueError):
        reasoning_token_multiplier = 1.0
    reasoning_token_multiplier = max(
        1.0, min(reasoning_token_multiplier, 8.0)
    )

    response = _send_with_corrections(
        operation, kwargs, provider, model, active_logger,
        reasoning_token_multiplier, target_scope,
    )
    retry_kwargs, reason = _incomplete_answer_retry(
        response, kwargs, length_retry_max_tokens, retry_empty,
    )
    if retry_kwargs is None:
        return response
    if on_discarded is not None:
        on_discarded(response)
    active_logger.warning(
        "Retrying %s/%s once after an incomplete answer: %s",
        provider,
        model,
        reason,
    )
    return _send_with_corrections(
        operation, retry_kwargs, provider, model, active_logger,
        reasoning_token_multiplier, target_scope,
    )


# One attempt per correctable field, plus the original request.
_CORRECTION_ATTEMPTS = 7


def _send_with_corrections(
    operation, kwargs, provider, model, active_logger,
    reasoning_token_multiplier, scope,
):
    """Send kwargs, correcting explicitly rejected parameters in place."""
    changed_fields = set()
    last_error = None
    for _ in range(_CORRECTION_ATTEMPTS):
        try:
            response = operation(**kwargs)
        except Exception as error:
            last_error = error
            adjustment = _adjust_rejected_parameters(
                kwargs,
                provider,
                model,
                error,
                changed_fields,
                reasoning_token_multiplier,
                scope=scope,
            )
            if not adjustment:
                _warn_openrouter_reasoning_routing(
                    kwargs, provider, model, error, active_logger,
                )
                _warn_compatible_reasoning_rejection(
                    kwargs, provider, model, error, active_logger, scope,
                )
                raise
            active_logger.warning(
                "Adjusted request parameters for %s/%s after provider "
                "rejection: %s",
                provider,
                model,
                adjustment,
            )
            continue
        if "openrouter_reasoning" in changed_fields:
            _remember_override(
                provider, model, _OMIT_REQUIRED_NONE_REASONING, True
            )
        return response
    raise last_error


def _response_text(message):
    """Return the text of a chat message: str, text parts, or None."""
    content = getattr(message, "content", None)
    if isinstance(content, list):
        parts = [
            part.get("text") if isinstance(part, dict)
            else getattr(part, "text", None)
            for part in content
        ]
        return "".join(part for part in parts if part)
    return content if isinstance(content, str) else None


def _incomplete_answer_retry(response, kwargs, length_cap, retry_empty):
    """Return (kwargs for one retry, reason), or (None, None)."""
    choices = getattr(response, "choices", None) or []
    if not choices:
        return None, None
    choice = choices[0]
    finish_reason = getattr(choice, "finish_reason", None)
    if finish_reason == "length":
        try:
            cap = int(length_cap or 0)
        except (TypeError, ValueError):
            cap = 0
        token_field = (
            "max_completion_tokens" if "max_completion_tokens" in kwargs
            else "max_tokens" if "max_tokens" in kwargs
            else None
        )
        budget = kwargs.get(token_field) if token_field else None
        if cap <= 0 or not isinstance(budget, int) or budget >= cap:
            return None, None
        retry = dict(kwargs)
        retry[token_field] = min(budget * 2, cap)
        return retry, (
            f"stopped at the {budget}-token limit; "
            f"retrying with {retry[token_field]}"
        )
    if retry_empty and finish_reason == "stop":
        message = getattr(choice, "message", None)
        if getattr(message, "tool_calls", None):
            return None, None
        if strip_reasoning_wrappers(_response_text(message)) is None:
            return dict(kwargs), "no answer text"
    return None, None


_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_THINK_OPEN = re.compile(r"<think>", re.IGNORECASE)
_THINK_CLOSE = re.compile(r"</think>", re.IGNORECASE)


def strip_reasoning_wrappers(text):
    """Remove leading provider reasoning wrappers from answer text.

    Strips every consecutive leading <think>...</think> block and a
    stray leading </think>. Returns None when no answer remains: empty
    text, only wrappers, or an unclosed leading <think> whose reasoning
    never ended. Text that does not start with a wrapper is only
    trimmed.
    """
    if text is None:
        return None
    rest = str(text)
    while True:
        rest = rest.lstrip()
        match = _THINK_BLOCK.match(rest) or _THINK_CLOSE.match(rest)
        if not match:
            break
        rest = rest[match.end():]
    if _THINK_OPEN.match(rest):
        return None
    rest = rest.strip()
    return rest or None


def _warn_openrouter_reasoning_routing(
    kwargs, provider, model, error, active_logger
):
    """Explain, once per model, a routing failure we must not hide.

    A real reasoning effort is the user's explicit request, so it is
    never dropped; the warning names the setting to change instead.
    """
    effort = str(_openrouter_reasoning(kwargs).get("effort", "")).strip()
    if (
        provider != "openrouter"
        or not effort
        or effort.lower() == "none"
        or not _is_openrouter_parameter_routing_failure(error)
        or _cached_overrides(provider, model).get("routing_warned")
    ):
        return
    _remember_override(provider, model, "routing_warned", True)
    active_logger.warning(
        "OpenRouter has no endpoint for %s that accepts reasoning effort "
        "%r together with the other required parameters (such as the "
        "structured-output JSON schema). Choose a model that supports "
        "both, or clear the module's OpenRouter.ReasoningEffort setting.",
        model,
        effort,
    )


def _warn_compatible_reasoning_rejection(
    kwargs, provider, model, error, active_logger, scope=None,
):
    """Explain, once per target, why a real effort is not dropped."""
    if provider != "openai_compatible":
        return
    rejected = [
        (field, _extra_body_field(kwargs, field))
        for field in _COMPATIBLE_REASONING_FIELDS
        if _is_extra_body_rejection(error, field)
    ]
    if _is_parameter_rejection(error, "reasoning_effort"):
        rejected.append(("reasoning_effort", kwargs.get("reasoning_effort")))
    for field, value in rejected:
        if (
            value is None
            or (field == "reasoning_effort" and _is_none_effort(value))
            or (field != "reasoning_effort"
                and _is_non_reasoning_request(field, value))
            or _cached_overrides(provider, model, scope).get(
                f"warned_reasoning_{field}"
            )
        ):
            continue
        _remember_override(
            provider, model, f"warned_reasoning_{field}", True, scope,
        )
        active_logger.warning(
            "The OpenAI-compatible server rejected the %s option %r for "
            "%s. It is kept because a real reasoning effort was "
            "requested; change OpenAICompatible.ReasoningEffort or "
            "OpenAICompatible.ReasoningFormat.",
            field,
            value,
            model,
        )


def create_anthropic_message(
    operation,
    request_kwargs,
    model,
    request_logger=None,
):
    """Call Anthropic Messages and learn rejected optional parameters.

    The Anthropic path sends temperature and thinking through
    ``extra_body``. Some models reject one of them outright, so drop
    the rejected field, remember the override for this model, and
    retry. Every other error propagates unchanged.
    """
    active_logger = request_logger or logger
    kwargs = dict(request_kwargs)
    extra = dict(kwargs.get("extra_body") or {})
    overrides = _cached_overrides("anthropic", model)
    for field in _ANTHROPIC_OPTIONAL_FIELDS:
        if overrides.get(f"omit_{field}"):
            extra.pop(field, None)
    kwargs["extra_body"] = extra

    changed_fields = set()
    while True:
        try:
            return operation(**kwargs)
        except Exception as error:
            field = next((
                name for name in _ANTHROPIC_OPTIONAL_FIELDS
                if name in extra and name not in changed_fields
                and _is_parameter_rejection(error, name)
            ), None)
            if field is None:
                raise
        extra.pop(field, None)
        changed_fields.add(field)
        _remember_override("anthropic", model, f"omit_{field}", True)
        active_logger.warning(
            "Adjusted request parameters for anthropic/%s after provider "
            "rejection: omitted unsupported %s",
            model,
            field,
        )


def reset_compatibility_cache():
    """Clear learned model overrides (used by focused tests)."""
    with _MODEL_OVERRIDES_LOCK:
        _MODEL_OVERRIDES.clear()


def with_response_schema(request_kwargs, provider, name, schema):
    """Attach native schema parameters without changing existing options."""
    kwargs = dict(request_kwargs)
    if provider == 'anthropic':
        output = deepcopy(kwargs.get('output_config', {}))
        output['format'] = {'type': 'json_schema', 'schema': deepcopy(schema)}
        kwargs['output_config'] = output
    elif provider in ('openai', 'google', 'openrouter', 'ollama',
                      'openai_compatible'):
        kwargs['response_format'] = {
            'type': 'json_schema',
            'json_schema': {'name': name, 'strict': True,
                            'schema': deepcopy(schema)},
        }
        if provider == 'openrouter':
            extra = deepcopy(kwargs.get('extra_body', {}))
            routing = extra.setdefault('provider', {})
            routing['require_parameters'] = True
            kwargs['extra_body'] = extra
    else:
        raise ValueError('Unknown structured-output provider')
    return kwargs


def structured_rejection_category(error, provider):
    """Classify diagnostics only; never learn a schema-removal retry."""
    if _error_status(error) not in (400, 422):
        return None
    body = _error_body(error)
    parameter = _normalize_parameter(body.get('param'))
    code = _normalize_parameter(body.get('code'))
    message = str(body.get('message', '')).lower()
    # An invalid nested schema is not evidence that a model lacks support.
    if ('schema' in parameter or 'schema' in code or 'schema' in message):
        if 'invalid' in code or 'invalid schema' in message:
            return 'schema_rejected'
    field = 'output_config' if provider == 'anthropic' else 'response_format'
    rejected = _is_parameter_rejection(error, field)
    if provider == 'anthropic' and field in message:
        rejected = True
    unsupported = code in ('unsupported_parameter', 'unknown_parameter') or any(
        marker in message for marker in ('not supported', 'unsupported',
                                         'not support', 'unknown parameter')
    )
    if rejected and unsupported:
        return 'format_unsupported'
    return 'request_rejected'
