"""Translate the shared reasoning control to OpenRouter's native request."""


def adapt_openrouter_reasoning(body: dict) -> dict:
    result = dict(body)
    if 'reasoning_effort' not in result:
        return result
    effort = result.pop('reasoning_effort')
    reasoning = dict(result.get('reasoning') or {})
    if effort in ('none', 'enabled'):
        reasoning.pop('effort', None)
        reasoning['enabled'] = effort == 'enabled'
    else:
        reasoning['effort'] = effort
    result['reasoning'] = reasoning
    return result
