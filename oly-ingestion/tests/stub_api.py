# tests/stub_api.py
"""
A local HTTP server that speaks the two paid APIs, for the DB suites in CI
(TEST-1): `/v1/embeddings` (OpenAI shape) and `/v1/messages` (Anthropic shape).

The production clients are pointed at it through settings they already have
(EMBEDDING_PROVIDER=openai_compat, EMBEDDING_BASE_URL, LLM_BASE_URL), so nothing
in the pipeline is patched and the real request / parse code runs.

  * An embedding is a bag of hashed words plus a constant direction: texts that
    share words are closer, and any two are above VECTOR_SEARCH_MIN_SIMILARITY.
  * A message is the smallest instance of the request's JSON schema (empty
    lists, first enum value), or "ok" without one: enough to exercise the SQL,
    useless for judging extraction quality.
"""

import hashlib
import json
import math
import re
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WORD_DIMS = 255
MODEL = "stub-bag-of-words"        # recorded in knowledge_chunks.embedding_model


def embed(text: str) -> list[float]:
    words = [0.0] * WORD_DIMS
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        words[int(hashlib.md5(w.encode()).hexdigest(), 16) % WORD_DIMS] += 1.0
    norm = math.sqrt(sum(x * x for x in words)) or 1.0
    # cos = (2 + word overlap) / 3: at least 0.67 for any pair
    return [math.sqrt(2.0), *(x / norm for x in words)]


def minimal(schema: dict, root: dict | None = None):
    """The smallest value `schema` accepts."""
    root = root or schema
    if "$ref" in schema:
        node = root
        for part in schema["$ref"].lstrip("#/").split("/"):
            node = node[part]
        return minimal(node, root)
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    for key in ("anyOf", "oneOf"):
        if schema.get(key):
            return minimal(schema[key][0], root)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = kind[0]
    if kind == "object" or "properties" in schema:
        props = schema.get("properties", {})
        return {k: minimal(props[k], root) for k in schema.get("required", []) if k in props}
    if kind == "array":
        return [minimal(schema["items"], root)] * int(schema.get("minItems", 0)) if "items" in schema else []
    return {"string": "", "integer": 0, "number": 0, "boolean": False}.get(str(kind))


def _embeddings(body: dict) -> dict:
    texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
    return {"object": "list", "model": body["model"], "usage": {"prompt_tokens": 1, "total_tokens": 1},
            "data": [{"object": "embedding", "index": i, "embedding": embed(t)} for i, t in enumerate(texts)]}


def _message(body: dict) -> dict:
    schema = ((body.get("output_config") or {}).get("format") or {}).get("schema")
    text = json.dumps(minimal(schema)) if schema else "ok"
    return {"id": "msg_stub", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        path = self.path.split("?")[0].rstrip("/")
        answer = {"/v1/embeddings": _embeddings, "/v1/messages": _message}.get(path)
        payload = json.dumps(answer(body) if answer else {"error": {"message": f"no stub for {path}"}}).encode()
        self.send_response(200 if answer else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


@contextmanager
def stub_api():
    """The environment that sends both clients to a running stub, on a free local port."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield {
            "EMBEDDING_PROVIDER": "openai_compat", "EMBEDDING_BASE_URL": f"{url}/v1", "EMBEDDING_MODEL": MODEL,
            "EMBEDDING_API_KEY": "", "LLM_PROVIDER": "openrouter", "LLM_BASE_URL": url, "OPENROUTER_API_KEY": "stub",
            # no real key may be in reach: blank reads as unset
            "OPENAI_API_KEY": "", "ANTHROPIC_API_KEY": "", "TYPESAFE_API_KEY": "", "FLEX_FALLBACK": "fail",
        }
    finally:
        server.shutdown()
        server.server_close()
