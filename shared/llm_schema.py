# shared/llm_schema.py
"""Structured-output schemas: building them, translating them to a provider's
dialect, and putting a reply back into the shape the caller asked for
(STRUCT-1, REFAC-11). Call sites import these names from `shared.llm`.
"""

import json

from shared.llm_models import caps_for


def json_schema_kwargs(schema: dict, base: dict | None = None) -> dict:
    """`base` kwargs plus an `output_config.format` constraining the reply to
    `schema` (structured outputs, STRUCT-1).

    `output_config` also carries `effort` (from `thinking_kwargs`), so pass those
    kwargs as `base` and this merges into them — `{**thinking_kwargs(...),
    **json_schema_kwargs(schema)}` would silently drop one of the two.

    The reply is still a text block holding JSON, so `message_text` + the
    existing parsers keep working — the schema just guarantees it parses and
    conforms, which retires the fence/regex salvage paths. Schema rules the API
    enforces (400 otherwise): every object carries `additionalProperties: false`,
    no `minimum`/`maximum`/`minLength`/`pattern`, arrays only `minItems` 0|1,
    enums of scalars only; optional properties are fine (leave them out of
    `required`). Supported on every model in MODEL_PRICING_PER_MTOK. Works with
    thinking (the JSON follows the thinking block), Message Batches and prompt
    caching; changing the schema invalidates the prompt cache for that request
    shape, so keep a schema constant across a program's sessions.
    """
    out = dict(base or {})
    out["output_config"] = {
        **(out.get("output_config") or {}),
        "format": {"type": "json_schema", "schema": schema},
    }
    return out


_SCHEMA_DROP_KEYS = frozenset({"title", "default", "$defs"})
# Keywords whose value maps names to schemas — the names are data, not keywords.
_SCHEMA_MAP_KEYS = frozenset({"properties", "$defs", "definitions"})


def schema_from_model(model) -> dict:
    """A pydantic model's JSON schema in the structured-output dialect (EVAL-3).

    `model.model_json_schema()` nests models through `$defs` / `$ref` and adds
    `title` / `default`; this inlines every `$ref`, drops those keywords (a field
    that happens to be *named* title or default stays, BUG-78) and sets
    `additionalProperties: false` on every object (declare models with
    `extra="forbid"` anyway, so validation matches). Keep constraints the API
    rejects (`ge`, `max_length`, `pattern`) out of the models; use `Literal`
    for bounded scores. Takes the model class, so this module needs no pydantic
    import."""
    raw = model.model_json_schema()
    defs = raw.get("$defs", {})

    def convert(node):
        if isinstance(node, list):
            return [convert(v) for v in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return convert(defs[node["$ref"].rsplit("/", 1)[-1]])
        out = {k: {name: convert(sub) for name, sub in v.items()}
               if k in _SCHEMA_MAP_KEYS and isinstance(v, dict) else convert(v)
               for k, v in node.items() if k not in _SCHEMA_DROP_KEYS}
        if out.get("type") == "object" or "properties" in out:
            out["additionalProperties"] = False
        return out

    return convert(raw)


def all_required_schema(schema):
    """`schema` in OpenAI's strict dialect: every property listed in `required`,
    the ones that were optional made nullable (`anyOf [..., null]`)."""
    if isinstance(schema, list):
        return [all_required_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: {name: all_required_schema(sub) for name, sub in v.items()}
           if k in _SCHEMA_MAP_KEYS and isinstance(v, dict) else all_required_schema(v)
           for k, v in schema.items()}
    props = out.get("properties")
    if isinstance(props, dict):
        required = set(schema.get("required") or [])
        out["properties"] = {k: v if k in required else {"anyOf": [v, {"type": "null"}]} for k, v in props.items()}
        out["required"] = list(props)
    return out


def strip_optional_nulls(value, schema):
    """Drop the nulls `all_required_schema` forced into a reply: a key that was
    optional in `schema` and came back null is removed, so parsers see the
    shape the Anthropic dialect would have produced."""
    if not isinstance(schema, dict):
        return value
    if isinstance(value, list):
        items = schema.get("items")
        return [strip_optional_nulls(v, items) for v in value] if isinstance(items, dict) else value
    if not isinstance(value, dict):
        return value
    branches = [b for b in schema.get("anyOf") or [] if isinstance(b, dict) and "properties" in b]
    if branches and "properties" not in schema:
        return strip_optional_nulls(value, branches[0])
    props = schema.get("properties")
    if not isinstance(props, dict):
        return value
    required = set(schema.get("required") or [])
    return {k: strip_optional_nulls(v, props.get(k)) for k, v in value.items()
            if not (v is None and k in props and k not in required)}


def _schema_branches(schema: dict) -> list[dict]:
    """`schema` and every schema reachable through its `anyOf`s."""
    out = [schema]
    for branch in schema.get("anyOf") or []:
        if isinstance(branch, dict):
            out.extend(_schema_branches(branch))
    return out


def restore_enum_case(value, schema):
    """`value` with every enum string that matches `schema` only when case is
    ignored replaced by the schema's own spelling (MODEL-17). Structured outputs
    don't guarantee an enum's casing, and the parsers compare exactly."""
    if not isinstance(schema, dict):
        return value
    branches = _schema_branches(schema)
    if isinstance(value, str):
        allowed = [e for b in branches for e in [*(b.get("enum") or []), b.get("const")] if isinstance(e, str)]
        free_text = any(b.get("type") == "string" and "enum" not in b and "const" not in b for b in branches)
        if value in allowed or free_text:
            return value
        return next((e for e in allowed if e.casefold() == value.casefold()), value)
    if isinstance(value, list):
        items = next((b["items"] for b in branches if isinstance(b.get("items"), dict)), None)
        return [restore_enum_case(v, items) for v in value] if items else value
    if isinstance(value, dict):
        # the anyOf branch that declares the most of this object's keys
        props = max((b["properties"] for b in branches if isinstance(b.get("properties"), dict)),
                    key=lambda p: len(p.keys() & value.keys()), default=None)
        return {k: restore_enum_case(v, props.get(k)) for k, v in value.items()} if props else value
    return value


# ── One request / reply (used by the sync and the batch path) ─────────────

def request_schema(kwargs: dict) -> dict | None:
    """The reply schema in a request's kwargs, if any."""
    schema = ((kwargs.get("output_config") or {}).get("format") or {}).get("schema")
    return schema if isinstance(schema, dict) else None


def adapt_schema_request(kwargs: dict) -> dict | None:
    """For an all-required-dialect model, rewrite the request's schema in place
    (on a copy) and return the original schema, else None."""
    original = request_schema(kwargs)
    if original is None or not caps_for(kwargs.get("model")).strict_schema:
        return None
    config = kwargs["output_config"]
    kwargs["output_config"] = {**config, "format": {**config["format"], "schema": all_required_schema(original)}}
    return original


def normalize_schema_reply(response, schema: dict, *, strip_nulls: bool = False):
    """Rewrite a reply's JSON text to the shape and enum spelling of `schema`;
    text that already conforms is left byte for byte."""
    for block in getattr(response, "content", None) or []:
        text = getattr(block, "text", None)
        if getattr(block, "type", "text") != "text" or not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
            fixed = restore_enum_case(strip_optional_nulls(parsed, schema) if strip_nulls else parsed, schema)
            if fixed != parsed:
                block.text = json.dumps(fixed, ensure_ascii=False)
        except (ValueError, TypeError, AttributeError):
            pass      # not JSON (truncated reply) — the caller's parser reports it
    return response
