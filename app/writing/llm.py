"""Claude plumbing shared by the writing stages (writer, audit)."""
import json

from flask import current_app


class WritingError(RuntimeError):
    """A writing stage failed in a way worth showing the editor."""


def obj_schema(properties):
    """A structured-output object schema: every field required, nothing extra."""
    return {'type': 'object', 'properties': properties,
            'required': list(properties), 'additionalProperties': False}


def make_client():
    import anthropic

    api_key = current_app.config.get('ANTHROPIC_API_KEY')
    if not api_key:
        raise WritingError('ANTHROPIC_API_KEY is not configured')
    return anthropic.Anthropic(api_key=api_key)


def call_json(client, model, system, user, schema, effort, error=WritingError):
    """One structured-output request; returns (parsed_json, model_used).

    Raises `error` on a refusal or a cut-off response.
    """
    with client.beta.messages.stream(
        model=model,
        max_tokens=32000,
        system=system,
        messages=[{'role': 'user', 'content': user}],
        output_config={'effort': effort,
                       'format': {'type': 'json_schema', 'schema': schema}},
        # On a safety decline, re-run on Anthropic's recommended fallback model
        betas=['server-side-fallback-2026-07-01'],
        extra_body={'fallbacks': 'default'},
    ) as stream:
        response = stream.get_final_message()

    if response.stop_reason == 'refusal':
        raise error('Claude declined this request')
    if response.stop_reason == 'max_tokens':
        raise error('The response was too long and got cut off')
    text = next((b.text for b in response.content if b.type == 'text'), '')
    return json.loads(text), response.model
