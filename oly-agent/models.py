# oly-agent/models.py
"""
Data classes used throughout the agent pipeline.

Flow: AthleteContext -> ProgramPlan -> RetrievalContext
      -> GenerationResult -> ValidationResult -> ProgramOutcome
"""

from dataclasses import dataclass, field
from typing import Literal

Trend = Literal["ascending", "stable", "descending"]


@dataclass
class AthleteContext:
    """Full picture of where the athlete is right now. Output of ASSESS step."""
    athlete: dict                       # full athletes row
    level: str                          # beginner / intermediate / advanced / elite
    maxes: dict[str, float]             # {"snatch": 100.0, "clean_and_jerk": 125.0, ...}
                                        # keyed by intensity_reference, not exercise name
    active_goal: dict | None            # athlete_goals row, or None
    previous_program: dict | None       # last completed program summary
    recent_logs: list[dict]             # last 2 weeks of training_log_exercises rows
    technical_faults: list[str]         # from athletes.technical_faults
    injuries: list[str]                 # from athletes.injuries
    sessions_per_week: int
    weeks_to_competition: int | None    # calculated from goal.competition_date
    # DB-recorded maxes only (before estimation merge). maxes_snapshot uses this
    # so an estimate later "improving" to a real value isn't reported as strength
    # progress (audit5-L3). Defaults to None; the orchestrator falls back to
    # `maxes` for any caller that didn't populate it.
    recorded_maxes: dict[str, float] | None = None
    # Demographics (AUD-5), None when the profile leaves them blank. age_years
    # is computed from athletes.date_of_birth (never the retired `age` column)
    # in the athlete's timezone; age_band comes from AGE_BANDS.
    biological_sex: str | None = None   # "male" / "female"
    age_years: int | None = None
    age_band: str | None = None         # youth / junior / senior / masters
    bodyweight_kg: float | None = None
    weight_class: str | None = None     # IWF class label, e.g. "89", "+109"
    # PLAN-3b: recorded (not estimated) snatch and clean / C&J maxes within
    # COLD_START_MAX_RECENCY_DAYS — a first program then skips the cold-start ceiling.
    recent_tested_maxes: bool = False
    # COACH-1: set by coach.apply_constraints — the coach's free-text note and
    # the constraint record (generation_params.coach); None for a normal run.
    coach_note: str | None = None
    coach_constraints: dict | None = None


@dataclass
class WeekTarget:
    """Volume and intensity targets for a single week of the program."""
    week_number: int
    volume_modifier: float              # 1.0 = baseline, 0.6 = deload
    intensity_floor: float              # min % for competition lifts
    intensity_ceiling: float            # max % for competition lifts
    total_competition_lift_reps: int    # Prilepin's target for the week
    reps_per_set_range: list[int]       # [min, max] reps per set for this week
    is_deload: bool
    # PLAN-3c: {"squat": {floor, ceiling, reps, sources}, "pull": {...}} for this week
    strength_targets: dict | None = None
    volume_table: str = "prilepin"      # PLAN-3d: which table sized this week's comp-lift reps
    # Reps per set on the full classic lifts (CLASSIC_LIFT_NAMES); None = the
    # week's range applies to them too (a beginner learning the lifts).
    classic_reps_per_set_range: list[int] | None = None
    # Reps per set on their power / hang / block / muscle / pause variants
    # (VARIANT_LIFT_REPS_PER_SET, DOSE-1a); None = the week's range applies
    # (a beginner learning the lifts, or a snapshot from before DOSE-1a).
    variant_reps_per_set_range: list[int] | None = None


@dataclass
class SessionTemplate:
    """Shape of a single training session (what kind of work goes here)."""
    day_number: int
    label: str                          # e.g. "Snatch + Squat"
    primary_movement: str               # movement_family for the main lift
    secondary_movements: list[str]      # supporting work families
    session_volume_share: float         # fraction of weekly volume (e.g. 0.30)
    notes: str = ""
    # DOG-2m: accessory families for this day (hinge, row, press, core, carry).
    # Kept out of secondary_movements, so the retrieval query and golden set
    # are unchanged. Snapshots from before DOG-2m have none.
    accessory_families: list[str] = field(default_factory=list)


@dataclass
class ProgramPlan:
    """Shape of the program before exercises are generated. Output of PLAN step."""
    phase: str                          # training_phase enum value
    duration_weeks: int
    sessions_per_week: int
    deload_week: int | None             # which week is the deload?

    weekly_targets: list[WeekTarget]
    session_templates: list[SessionTemplate]

    active_principles: list[dict]       # programming_principles rows
    supporting_chunks: list[dict]       # knowledge_chunks that informed the plan

    # Cold-start constraints (populated by plan.py when no prior history)
    intensity_ceiling_override: float | None = None
    max_complexity: int = 5             # max exercise complexity level (1-5)


@dataclass
class RetrievalContext:
    """All knowledge gathered before generation. Output of RETRIEVE step."""
    fault_exercises: dict[str, list[dict]]      # movement family ("snatch"/"clean") -> matching exercises from DB
    template_references: list[dict]             # the athlete's similar completed programs, template-shaped (FIX-5)
    programming_rationale: list[dict]           # knowledge_chunks (periodization/rationale)
    fault_correction_chunks: list[dict]         # knowledge_chunks (fault_correction)
    available_substitutions: dict[str, list]    # exercise_name -> substitute exercises
    active_principles: list[dict]               # programming_principles constraints
    prilepin_targets: dict[str, dict]           # zone_key -> Prilepin data
    available_exercises: list[dict]             # exercises rows the LLM can select from
    available_complexes: list[dict] = field(default_factory=list)  # exercise_complexes rows offered (PLAN-3a)
    population_chunks: list[dict] = field(default_factory=list)    # female / youth / masters chunks (RAGX-8)


@dataclass
class GenerationResult:
    """Result of a single session generation attempt. Output of GENERATE step."""
    exercises: list[dict] | None        # parsed exercises, or None on failure
    raw_response: str
    input_tokens: int
    output_tokens: int
    status: str                         # success / parse_error / validation_error / failed
    error_message: str | None
    attempt_number: int
    # Prompt-cache tokens across all attempts (billed at 0.1x / 1.25x the input
    # rate); `input_tokens` alone excludes the cached prefix.
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    # What OpenRouter billed across all attempts, or None when any attempt
    # carried no bill (first-party API) — then estimate_cost prices the tokens.
    billed_cost_usd: float | None = None


@dataclass
class ValidationResult:
    """Output of VALIDATE step for a single session."""
    is_valid: bool
    errors: list[str]                   # hard failures — must fix before saving
    warnings: list[str]                 # soft issues — worth surfacing to athlete
    session_comp_reps: dict             # zone -> reps prescribed in this session
                                        # caller accumulates for weekly tracking


@dataclass
class ProgramOutcome:
    """Computed when a program transitions to 'completed' status."""
    program_id: int
    athlete_id: int

    maxes_delta: dict[str, float]       # {"snatch": +3.0, "clean_and_jerk": +2.0}

    sessions_prescribed: int
    sessions_completed: int
    adherence_pct: float

    avg_rpe_deviation: float            # positive = harder than intended
    avg_make_rate: float | None         # across competition lifts (0.0-1.0); None = none logged
    make_rate_by_lift: dict[str, float] = field(default_factory=dict)  # per intensity_reference
    phase_verdict: dict = field(default_factory=dict)  # phase progression explanation

    # Volume signals for next program
    avg_weekly_reps: float = 0.0
    rpe_trend: Trend = "stable"
    make_rate_trend: Trend = "stable"

    athlete_feedback: str | None = None  # free text from training_logs


@dataclass(frozen=True)
class BlockAnchor:
    """What one week's session prompts are anchored on (AUD-4, DOG-2e): the
    anchor week's same-day session summaries, and whether this week opens a
    new wave (shown the previous wave's anchor, asked to rotate variants).
    The default — no templates — is week 1's. Moved from the orchestrator
    (CLEAN-4) so build_session_prompt takes it whole."""
    week: int = 1
    templates: dict[int, str] = field(default_factory=dict)
    new_wave: bool = False
