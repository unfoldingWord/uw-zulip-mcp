# Commands API

Command-chain tools are extended mode only.

## Tools

- `execute_chain(commands, initial_context=None)`
- `list_command_types()`

## Supported command types

- `send_message`
- `wait_for_response`
- `search_messages`
- `conditional_action`

## Example

```python
await execute_chain(
    commands=[
        {"type": "search_messages", "params": {"query_key": "query"}},
        {
            "type": "conditional_action",
            "params": {
                "condition": {"key": "search_results", "op": "len_gt", "value": 0},
                "true_action": {
                    "type": "send_message",
                    "params": {
                        "message_type_key": "message_type",
                        "to_key": "to",
                        "content_key": "content",
                        "topic_key": "topic",
                    },
                },
            },
        },
    ],
    initial_context={
        "query": "deploy",
        "message_type": "stream",
        "to": "engineering",
        "topic": "deploy",
        "content": "Found matching messages",
    },
)
```

## Behavior notes

- Command chains run with shared context.
- `conditional_action` checks a structured condition against context:
  `{"key": <context key>, "op": <op>, "value": <optional>}`.
  - `exists` / `not_exists`: the key is set (not `None`) / not set.
  - `equals` / `not_equals`: the value equals / does not equal `value`.
  - `contains`: `value` is in the string, list or dict at `key`.
  - `len_gt` / `len_eq`: the length at `key` is greater than / equal to `value`
    (a non-negative integer).

  A condition reads only one top-level context key. Free-text Python
  expressions are rejected with a `ValueError`; they were removed because they
  allowed code execution.
- `search_messages` in chains adapts to current search tool behavior.
