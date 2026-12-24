# oly-agent/eval — retrieval evaluation harness (RAG-M6).
#
# metrics.py       recall@k, MRR, nDCG@k, source diversity (pure)
# queries.py       the production-SHAPED query set (built with retrieve.py's own
#                  query builders) + the legacy 22 free-form questions
# build_golden.py  candidate pool per query (dense ∪ hybrid) → LLM-graded 0/1/2
#                  → golden.json  (paid, run once per corpus change)
# run_eval.py      score the live retriever against golden.json under production
#                  settings and compare with baseline.json (exit 1 on regression)
#
# Every module here runs as `python -m eval.<name>` from oly-agent/, so the agent's
# own modules are on sys.path and `shared` is installed (CLEAN-5). Only
# oly-ingestion has to be added, for VectorLoader and eval_queries. This is the
# one place that does it (REFAC-15 / REFAC-49): appended, so nothing there can
# shadow an agent module.
import sys
from pathlib import Path

_INGESTION = str(Path(__file__).resolve().parents[2] / "oly-ingestion")
if _INGESTION not in sys.path:
    sys.path.append(_INGESTION)
