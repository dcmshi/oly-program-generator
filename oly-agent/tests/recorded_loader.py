# tests/recorded_loader.py
"""A stand-in for VectorLoader that answers golden queries from a recorded ranking
(TEST-27; tests/fixtures/recorded_rankings.json, built by tools/record_eval_fixture.py)."""


class RecordedLoader:
    def __init__(self, data: dict, golden: dict):
        self.chunks = data["chunks"]
        self.by_text = {q["query"]: data["rankings"][q["id"]] for q in golden["queries"]}
        self.searches = 0

    def similarity_search(self, query: str, top_k: int = 5, **_settings) -> list[dict]:
        """The recorded candidates in order; the scores only encode the rank. An
        unknown query raises, so a changed query builder can't pass unnoticed."""
        self.searches += 1
        out = []
        for rank, cid in enumerate(self.by_text[query][:top_k]):
            source_id, chunk_type = self.chunks[str(cid)]
            score = 1.0 - rank / 100
            out.append({"id": cid, "source_id": source_id, "chunk_type": chunk_type, "raw_content": "",
                        "similarity": score, "score": score})
        return out
