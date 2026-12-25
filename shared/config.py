# shared/config.py
"""
Unified settings for both the ingestion pipeline and the programming agent.
Loads from environment variables / .env file.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from shared.llm_models import PROVIDERS, openrouter_model_id

# Search for .env upward from the repo root, then fall back to oly-ingestion/
_here = Path(__file__).parent
for _candidate in [
    _here.parent / ".env",              # repo root
    _here.parent / "oly-ingestion" / ".env",  # ingestion dir (where keys live)
    Path(".env"),                        # cwd fallback
]:
    if _candidate.exists():
        load_dotenv(_candidate)
        break


# Known placeholder values shipped in .env.example — never valid signing keys
_PLACEHOLDER_SECRET_KEYS = frozenset({"change_me_to_a_random_64_char_hex_string"})

# Default model per role. Sonnet-class for anything that reasons over long text;
# Haiku-class for label/summary tasks (classifier fallback, chunk context,
# relabelling, eval grading) where the extra capability buys nothing.
#
# The agent's generation / explanation roles run on Sonnet 5 with thinking
# disabled: the 2026-09-16 baseline (eval/model_baseline, athlete 1, 8 sessions)
# had it 8/8 first-try like Sonnet 4.6 at 16% lower cost and 27% lower latency,
# while adaptive thinking at a 4,096 output budget produced no text at all
# (TODO MODEL-1). Ingestion followed on 2026-09-20 (MODEL-1b): every ingestion
# call site passes thinking_kwargs(..., "disabled"), and on one Catalyst article
# + one Everett window Sonnet 5 extracted principles with no parse errors at
# −45% cost and −60% latency, folding 4.6's near-duplicate rules into fewer,
# broader ones (13+12 → 7+6). Sonnet 5 is also $2/$10 vs 4.6's $3/$15.
#
# These are the defaults under LLM_PROVIDER=anthropic.
DEFAULT_LLM_MODEL = "claude-sonnet-5"
DEFAULT_LIGHT_MODEL = "claude-haiku-4-5-20251001"
DEFAULT_GENERATION_MODEL = "claude-sonnet-5"
DEFAULT_GENERATION_THINKING = "disabled"
# The strong model that settles what the golden-set judges dispute (ADJUDICATOR_MODEL,
# eval/judge_holdout + judge_adjudicate), under either provider. It graded the
# EVAL-6 hold-out; a truth set graded by another model can't be compared with it.
DEFAULT_ADJUDICATOR_MODEL = "claude-opus-5-5"

# Embedding providers (see Settings.embedding_provider) and the model each one
# defaults to; openai_compat has none — name the server's model.
DEFAULT_EMBEDDING_MODELS = {"openai": "text-embedding-3-large",   # EMBED-1, 2026-09-22
                            "openai_compat": "",
                            "local": "Qwen/Qwen3-Embedding-0.6B"}
EMBEDDING_PROVIDERS = tuple(DEFAULT_EMBEDDING_MODELS)
DEFAULT_EMBEDDING_PROVIDER = "openai"
DEFAULT_EMBEDDING_DIM = 1536      # the width of the knowledge_chunks.embedding vector(N) column

# OpenRouter is the default provider since 2026-09-22 (MODEL-2 revisit), and
# under it the roles default to the open models the dev .env had run since
# 2026-09-20. Principle extraction on 8 fixed number-dense windows
# (principle_model_compare): Kimi K3 5.6 % of numeric claims unsupported by the
# window, Sonnet 5 4.5 % (and one refusal, on Vorobyev), Sonnet 4.6 11.5 %; at
# $0.12 / $0.20 / $0.28. Kimi's random empty replies are retried
# (PRINCIPLE_EMPTY_RETRIES). The light role (labels, context, relabel) is
# DeepSeek V4.1 Flash; the golden-set judge is GLM-5.3 Flash (JUDGE-1).
DEFAULT_LLM_PROVIDER = "openrouter"
DEFAULT_OPENROUTER_PROVIDER_SORT = "price"
OPENROUTER_PROVIDER_SORTS = ("price", "throughput", "latency", "none")
FLEX_FALLBACK_POLICIES = ("ask", "standard", "fail")
DEFAULT_OPENROUTER_LLM_MODEL = "moonshotai/kimi-k3"
DEFAULT_OPENROUTER_LIGHT_MODEL = "deepseek/deepseek-v4.1-flash"
DEFAULT_OPENROUTER_JUDGE_MODEL = "z-ai/glm-5.3-flash"
# Vision OCR moved off Kimi K3 to GPT-6.1 Sol on 2026-10-12 (OCR-ROLE,
# logs/ocr_model_compare_20261012_candidates.json: 8 groups × 5 pages from the
# four scanned books, nine models at default reasoning). Sol lost no page,
# never declined, and led every accuracy measure — peer agreement 0.620 vs
# Kimi's 0.522, number recall 0.999 vs 0.804 (Kimi also transcribed only the
# left half of some Kono spreads) — at $0.30 vs Kimi's $0.96 for the 40 pages.
# Gemini's recitation filter cut the Roman pages (MODEL-4).
# Under LLM_PROVIDER=anthropic the role stays on llm_model.
DEFAULT_OPENROUTER_VISION_MODEL = "openai/gpt-6.1-sol"
# Program-template parsing moved off Kimi K3 to GPT-6.1 Sol on 2026-10-12
# (template_model_compare, 10 hand-checked sections): Sol 8/10 sections fully
# right and 27/29 spot facts in both repeat runs (7/10, 27/29 on 2026-10-11)
# at $0.24-0.26 a run, vs Kimi's 7/10, 27/29 at $0.41 on a sound provider.
# Under LLM_PROVIDER=anthropic the role stays on llm_model.
DEFAULT_OPENROUTER_TEMPLATE_MODEL = "openai/gpt-6.1-sol"
# OPENROUTER_PROVIDER_IGNORE: provider slugs OpenRouter must never route to.
# InferenceNet's fp4 Kimi K3 endpoint became the cheapest on 2026-10-12 and
# answered most template sections with an empty program — {"duration_weeks":
# 0} after 15 tokens, stop end_turn — where Moonshot and Chutes parsed the same
# section in full (scratchpad diag; template runs 2026-10-12 rep1/rep2 kimi).
DEFAULT_OPENROUTER_PROVIDER_IGNORE = "inference-net"
# Generation + explanation moved to GPT-6.1 Sol on 2026-10-11 (MODEL-3,
# eval/archive/model_baseline_20261011T215736Z.json): 8/8 first-try, $0.0110 / session
# billed vs Kimi K3's $0.0166, closer to the session rep targets, 93 % of
# exercises citing a context chunk vs 62 %. Sol can't turn reasoning off; it
# generates at effort medium (low was $0.0087 but further off the rep targets)
# and explains at low (thinking "disabled" → adaptive + low, shared.llm).
DEFAULT_OPENROUTER_GENERATION_MODEL = "openai/gpt-6.1-sol"
# Thinking / effort that come with a default model when GENERATION_THINKING /
# GENERATION_EFFORT are unset; a model picked by env keeps
# DEFAULT_GENERATION_THINKING, so switching back to Kimi doesn't turn thinking on.
DEFAULT_GENERATION_REASONING_BY_MODEL = {"openai/gpt-6.1-sol": ("adaptive", "medium")}


def _env(name: str, default: str = "") -> str:
    """The environment variable, or `default` when it is unset *or blank* —
    a plain getenv with a default returns "" for a `LLM_MODEL=` line, which made
    the model id "anthropic/" (BUG-65)."""
    value = os.getenv(name)
    return value if value and value.strip() else default


@dataclass
class Settings:
    # ── Database ──────────────────────────────────────────────
    database_url: str = ""
    db_pool_min: int = 1
    db_pool_max: int = 10

    # ── Embedding model ───────────────────────────────────────
    # EMBEDDING_PROVIDER (oly-ingestion/loaders/embedders.py):
    #   openai         OpenAI (OPENAI_API_KEY)                              — the default
    #   openai_compat  any OpenAI-shaped /v1/embeddings server: Together, Ollama,
    #                  text-embeddings-inference … (EMBEDDING_BASE_URL, EMBEDDING_API_KEY)
    #   local          a sentence-transformers model on this machine (CPU is enough)
    # EMBEDDING_MODEL names the model in that provider's namespace; every provider
    # fits vectors to embedding_dim (the vector(N) column), and the per-row
    # embedding_model tag keeps spaces apart. Switching = reembed.py + golden/baseline
    # rebuild (docs/RETRIEVAL_EVAL.md).
    embedding_provider: str = ""
    embedding_model: str = ""
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_dim: int = DEFAULT_EMBEDDING_DIM

    # ── Model roles ───────────────────────────────────────────
    # Blank defaults resolve in __post_init__ (explicit arg > env > default) so a
    # model can be switched per run without a code edit — LLM_MODEL,
    # GENERATION_MODEL, EXPLANATION_MODEL, LIGHT_MODEL.
    #   llm_model         ingestion heavy lifting: principle extraction, program-template
    #                     parsing (needs a Sonnet-class model)
    #   vision_model      vision OCR of scanned PDFs (VISION_MODEL; blank = the
    #                     provider default — Sol under OpenRouter, llm_model under
    #                     Anthropic)
    #   light_model       cheap label/summary tasks: classifier fallback, --contextualize,
    #                     relabel_chunk_types.py, golden-set grading (a Haiku-class model)
    #   generation_model  the agent's per-session generation call
    #   explanation_model the agent's program rationale call
    llm_model: str = ""
    llm_max_tokens: int = 4096
    light_model: str = ""
    judge_model: str = ""        # golden-set grader (JUDGE-1); blank = light_model
    adjudicator_model: str = ""  # settles what the judges dispute (ADJUDICATOR_MODEL, REFAC-50)
    # TEMPLATE_MODEL: program-template parsing only; blank = GPT-6.1 Sol under
    # openrouter (DEFAULT_OPENROUTER_TEMPLATE_MODEL), llm_model under anthropic. Split out
    # on 2026-09-20 because Kimi K3 handles principle extraction and OCR but
    # returned one empty template parse in four (a silently lost program), and
    # DeepSeek's long template outputs came back as malformed JSON — templates
    # stay on Sonnet 5 while the rest of the role moves.
    template_model: str = ""
    vision_model: str = ""

    # ── Agent LLM settings ────────────────────────────────────
    generation_model: str = ""
    generation_max_tokens: int = 4096
    generation_temperature: float = 0.3   # dropped automatically on models that reject it (Claude, GPT)
    explanation_model: str = ""
    explanation_max_tokens: int = 2048   # Sonnet 5 rationales overran 1024 (baseline: stop_reason=max_tokens)
    explanation_temperature: float = 0.7
    # Thinking mode ("adaptive" / "disabled"; blank resolves to
    # DEFAULT_GENERATION_THINKING — set "adaptive" explicitly for the model's own
    # default, and raise generation_max_tokens with it) and effort ("" = model
    # default, low … max) per role — env GENERATION_THINKING / GENERATION_EFFORT /
    # EXPLANATION_THINKING / EXPLANATION_EFFORT. Resolved by
    # shared.llm.thinking_kwargs(), which no-ops on models that lack the field.
    generation_thinking: str = ""
    generation_effort: str = ""
    explanation_thinking: str = ""
    explanation_effort: str = ""

    # ── Retry / error handling ───────────────────────────────
    max_generation_retries: int = 2
    max_parse_retries: int = 2
    retry_delay_seconds: float = 1.0

    # ── Retrieval ────────────────────────────────────────────
    vector_search_top_k: int = 5

    # ── Cost tracking ────────────────────────────────────────
    cost_limit_per_program: float = 1.00

    # ── API keys / provider ───────────────────────────────────
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    # LLM_PROVIDER: "openrouter" (default, DEFAULT_LLM_PROVIDER) — OpenRouter's
    # Anthropic-compatible endpoint with OPENROUTER_API_KEY — or "anthropic"; the model roles
    # below are rewritten to OpenRouter ids in __post_init__. LLM_BASE_URL
    # overrides the endpoint (blank = the provider's default).
    llm_provider: str = ""
    openrouter_api_key: str = ""
    llm_base_url: str = ""
    # OPENROUTER_PROVIDER_SORT: how OpenRouter picks among the providers serving a
    # model — "price" (default: generation and ingestion are offline, so the
    # cheapest backend wins over latency), "throughput", "latency", or "none" for
    # OpenRouter's own load balancing. Sent with require_parameters, so a provider
    # that can't honour structured outputs is never picked. Ignored on anthropic.
    openrouter_provider_sort: str = ""
    # OPENROUTER_PROVIDER_IGNORE: comma-separated provider slugs never routed to
    # (sent as provider.ignore); "none" clears the default list.
    openrouter_provider_ignore: str = ""
    # FLEX_FALLBACK: what to do when OpenAI's flex tier (half price, asked for under
    # price routing) stays unavailable — "ask" (default: block and ask on the
    # terminal whether to pay standard processing, 2x; with no terminal — the web
    # worker, a background run — abort), "standard" (switch without asking),
    # "fail" (abort). An abort raises shared.llm.FlexUnavailable: ingestion marks
    # its run failed (resumable), generation fails the program.
    flex_fallback: str = ""

    # ── Web / deployment ──────────────────────────────────────
    secret_key: str = ""   # session signing key; MUST be set in production via SECRET_KEY env var
    redis_url: str = ""    # optional Redis URL for rate limiter (e.g. redis://localhost:6379)
    https_only: bool = False  # set HTTPS_ONLY=true in production to enable Secure cookie flag
    # ALLOW_SIGNUP=false closes /setup to visitors (SEC-2): each account can queue paid
    # generations. The first account and a logged-in admin's stay possible.
    allow_signup: bool = True
    # The header a reverse proxy puts the client's address in (e.g. X-Real-IP), for
    # the rate limits (SEC-3). Set it only behind a proxy that writes it: a client could
    # otherwise choose its own address. Blank = the socket's address.
    trusted_proxy_header: str = ""
    api_docs: bool = False    # API_DOCS=true serves /docs, /redoc and /openapi.json — development only
    # Blank defaults resolve in __post_init__ (explicit arg > env > default) so
    # env vars can't silently override an explicitly passed value (INF-L8).
    log_format: str = ""      # "json" for production — set via LOG_FORMAT env var (default "text")
    log_level: str = ""       # set via LOG_LEVEL env var (default "INFO")

    # ── Paths (ingestion pipeline) ────────────────────────────
    sources_dir: Path = Path("./sources")
    logs_dir: Path = Path("./logs")

    # ── Ingestion behavior ────────────────────────────────────
    batch_size: int = 50
    validate_chunks: bool = True

    def __post_init__(self):
        import logging
        _log = logging.getLogger(__name__)

        env_db = _env("DATABASE_URL", "")
        self.database_url = self.database_url or env_db or "postgresql://oly:oly@localhost:5432/oly_programming"
        if not env_db and "localhost" in self.database_url:
            _log.warning(
                "DATABASE_URL is not set — using localhost fallback. "
                "Set DATABASE_URL in environment for production deployments."
            )

        self.openai_api_key = self.openai_api_key or _env("OPENAI_API_KEY", "")
        self.embedding_provider = (self.embedding_provider
                                   or _env("EMBEDDING_PROVIDER", DEFAULT_EMBEDDING_PROVIDER)).strip().lower()
        if self.embedding_provider not in EMBEDDING_PROVIDERS:
            raise ValueError(f"EMBEDDING_PROVIDER must be one of {EMBEDDING_PROVIDERS}, got {self.embedding_provider!r}")
        self.embedding_model = self.embedding_model or _env(
            "EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODELS[self.embedding_provider])
        self.embedding_base_url = self.embedding_base_url or _env("EMBEDDING_BASE_URL", "")
        self.embedding_api_key = self.embedding_api_key or _env("EMBEDDING_API_KEY", "")
        if self.embedding_provider == "openai_compat" and not (self.embedding_model and self.embedding_base_url):
            raise ValueError("EMBEDDING_PROVIDER=openai_compat needs EMBEDDING_MODEL and EMBEDDING_BASE_URL")
        self.anthropic_api_key = self.anthropic_api_key or _env("ANTHROPIC_API_KEY", "")
        self.llm_provider = (self.llm_provider or _env("LLM_PROVIDER", DEFAULT_LLM_PROVIDER)).strip().lower()
        self.openrouter_api_key = self.openrouter_api_key or _env("OPENROUTER_API_KEY", "")
        self.llm_base_url = self.llm_base_url or _env("LLM_BASE_URL", "")
        self.openrouter_provider_sort = (self.openrouter_provider_sort
                                         or _env("OPENROUTER_PROVIDER_SORT", DEFAULT_OPENROUTER_PROVIDER_SORT)).strip().lower()
        self.openrouter_provider_ignore = (self.openrouter_provider_ignore
                                           or _env("OPENROUTER_PROVIDER_IGNORE",
                                                        DEFAULT_OPENROUTER_PROVIDER_IGNORE)).strip()
        if self.openrouter_provider_sort not in OPENROUTER_PROVIDER_SORTS:
            raise ValueError(f"OPENROUTER_PROVIDER_SORT must be one of {OPENROUTER_PROVIDER_SORTS}, "
                             f"got {self.openrouter_provider_sort!r}")
        self.flex_fallback = (self.flex_fallback or _env("FLEX_FALLBACK", "ask")).strip().lower()
        if self.flex_fallback not in FLEX_FALLBACK_POLICIES:
            raise ValueError(f"FLEX_FALLBACK must be one of {FLEX_FALLBACK_POLICIES}, got {self.flex_fallback!r}")
        if self.llm_provider not in PROVIDERS:
            raise ValueError(f"LLM_PROVIDER must be one of {PROVIDERS}, got {self.llm_provider!r}")

        if not self.openai_api_key and self.embedding_provider == "openai":
            _log.warning("OPENAI_API_KEY is not set — embeddings and vector search will fail")
        if self.llm_provider == "openrouter":
            if not self.openrouter_api_key:
                _log.warning("OPENROUTER_API_KEY is not set — LLM calls will fail")
        elif not self.anthropic_api_key:
            _log.warning("ANTHROPIC_API_KEY is not set — LLM calls will fail")

        self.redis_url = self.redis_url or _env("REDIS_URL", "")

        self._resolve_model_roles()

        self.https_only = self.https_only or _env("HTTPS_ONLY", "").lower() in ("1", "true", "yes")

        self.allow_signup = self.allow_signup and _env("ALLOW_SIGNUP", "").strip().lower() not in ("0", "false", "no")

        self.trusted_proxy_header = (self.trusted_proxy_header or _env("TRUSTED_PROXY_HEADER", "")).strip()
        self.api_docs = self.api_docs or _env("API_DOCS", "").strip().lower() in ("1", "true", "yes")

        # Explicit arg > env > default — matches every other field (INF-L8)
        self.log_format = self.log_format or _env("LOG_FORMAT", "text")
        self.log_level  = self.log_level or _env("LOG_LEVEL", "INFO")

        self.secret_key = self.secret_key or _env("SECRET_KEY", "")
        if self.secret_key in _PLACEHOLDER_SECRET_KEYS:
            # A copied-but-unedited .env would otherwise sign sessions with a
            # public string from the repo (INF-L9)
            _log.warning(
                "SECRET_KEY is the committed .env.example placeholder — ignoring it. "
                "Generate a real key: python -c \"import secrets; print(secrets.token_hex(32))\""
            )
            self.secret_key = ""
        if not self.secret_key:
            import secrets
            self.secret_key = secrets.token_hex(32)
            _log.warning(
                "SECRET_KEY is not set — sessions will be invalidated on every restart. "
                "Set SECRET_KEY in environment for production deployments."
            )

    def _resolve_model_roles(self) -> None:
        """Model roles and their reasoning: explicit arg > env > default (see the
        field comments). The defaults depend on the provider: the open models only
        exist on OpenRouter, so LLM_PROVIDER=anthropic keeps the Claude defaults."""
        claude = self.llm_provider == "anthropic"

        def role(value: str, var: str, claude_default: str, openrouter_default: str) -> str:
            model = value or _env(var, claude_default if claude else openrouter_default)
            return model if claude else openrouter_model_id(model)

        self.llm_model = role(self.llm_model, "LLM_MODEL", DEFAULT_LLM_MODEL, DEFAULT_OPENROUTER_LLM_MODEL)
        self.light_model = role(self.light_model, "LIGHT_MODEL", DEFAULT_LIGHT_MODEL, DEFAULT_OPENROUTER_LIGHT_MODEL)
        self.template_model = role(self.template_model, "TEMPLATE_MODEL", self.llm_model, DEFAULT_OPENROUTER_TEMPLATE_MODEL)
        self.vision_model = role(self.vision_model, "VISION_MODEL", self.llm_model, DEFAULT_OPENROUTER_VISION_MODEL)
        self.judge_model = role(self.judge_model, "JUDGE_MODEL", self.light_model, DEFAULT_OPENROUTER_JUDGE_MODEL)
        self.adjudicator_model = role(self.adjudicator_model, "ADJUDICATOR_MODEL",
                                      DEFAULT_ADJUDICATOR_MODEL, DEFAULT_ADJUDICATOR_MODEL)
        self.generation_model = role(self.generation_model, "GENERATION_MODEL",
                                     DEFAULT_GENERATION_MODEL, DEFAULT_OPENROUTER_GENERATION_MODEL)
        self.explanation_model = role(self.explanation_model, "EXPLANATION_MODEL",
                                      DEFAULT_GENERATION_MODEL, DEFAULT_OPENROUTER_GENERATION_MODEL)

        gen_thinking, gen_effort = DEFAULT_GENERATION_REASONING_BY_MODEL.get(
            self.generation_model, (DEFAULT_GENERATION_THINKING, ""))
        self.generation_thinking = self.generation_thinking or _env("GENERATION_THINKING", gen_thinking)
        self.generation_effort = self.generation_effort or _env("GENERATION_EFFORT", gen_effort)
        self.explanation_thinking = (self.explanation_thinking
                                     or _env("EXPLANATION_THINKING", DEFAULT_GENERATION_THINKING))
        self.explanation_effort = self.explanation_effort or _env("EXPLANATION_EFFORT", "")

    def ensure_working_dirs(self) -> None:
        """Create the ingestion working directories.

        Called explicitly by the ingestion entry points — NOT in __post_init__,
        so importing Settings from the web app, agent, or tests doesn't scatter
        empty ./sources and ./logs dirs into whatever the CWD happens to be.
        """
        self.sources_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
