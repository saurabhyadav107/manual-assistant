"""Thin wrapper around the Gemini API (google-genai, generateContent)."""
from functools import lru_cache

from google import genai
from google.genai import types

from .config import settings


@lru_cache
def client():
    s = settings()
    return genai.Client(api_key=s.gemini_api_key, http_options=types.HttpOptions(
        base_url=s.gemini_base_url or None, timeout=s.gemini_timeout_seconds * 1000,
        retry_options=types.HttpRetryOptions(attempts=3, initial_delay=1, max_delay=8,
                                             http_status_codes=[408, 429, 500, 502, 503, 504])))


def _config(**extra):
    # Gemini 4 ignores temperature/top_p, and a low output cap would cut into its thinking.
    return types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_level=settings().gemini_thinking),
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True), **extra)


def call_tools(system, contents, tools, only=None):
    """One agent turn. The model must call a tool; `only` narrows which."""
    return client().models.generate_content(
        model=settings().gemini_model, contents=contents,
        config=_config(system_instruction=system, tools=[types.Tool(function_declarations=tools)],
                       tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(
                           mode="ANY", allowed_function_names=only))))


def ask_json(system, parts, schema):
    """One structured answer. Returns (dict, response)."""
    import json
    r = client().models.generate_content(
        model=settings().gemini_model, contents=[types.Content(role="user", parts=parts)],
        config=_config(system_instruction=system, response_mime_type="application/json", response_json_schema=schema))
    return json.loads(r.text), r


def tokens(response):
    u = response.usage_metadata
    return ((u.prompt_token_count or 0), (u.candidates_token_count or 0) + (u.thoughts_token_count or 0)) if u else (0, 0)
