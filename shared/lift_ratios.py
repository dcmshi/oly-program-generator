# shared/lift_ratios.py
"""How the lifts should stand to each other — the one table of ratio ranges.

The dashboard's Lift Ratios panel, the session prompt's Lift Ratios section and
the emphasis hint (FEAT-29) all read `LIFT_RATIOS` through `evaluate_ratios`;
never write a second copy of a range.

Every number is from the ingested corpus (`sources`: knowledge_chunks ids with
the words they rest on). Two thresholds per side:
  low / high              the typical range; outside it the verdict is a neutral
                          "below" / "above" with no advice, because the sources
                          warn against reading much into it (Everett, 7744:
                          "if you fall outside a range, don't panic").
  clear_low / clear_high  where a source calls the ratio a problem, or a wider
                          published range ends. Beyond it the verdict is "low" /
                          "high" and says what the source makes of it. None when
                          the corpus gives no second threshold for that side.
A new ratio, or a changed number, needs its citation.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, NamedTuple

Verdict = Literal["low", "below", "ok", "above", "high"]


class Citation(NamedTuple):
    author: str
    title: str
    chunk_id: int
    quote: str              # verbatim but for whitespace


@dataclass(frozen=True)
class LiftRatio:
    key: str
    label: str
    numerator: str          # intensity references, as in AthleteContext.maxes
    denominator: str
    low: float
    high: float
    clear_low: float | None
    clear_high: float | None
    low_means: str | None   # shown past clear_low; names whose reading it is
    high_means: str | None
    sources: tuple[Citation, ...]

    @property
    def range_authors(self) -> str:
        return ", ".join(dict.fromkeys(c.author for c in self.sources))


@dataclass(frozen=True)
class RatioResult:
    ratio: LiftRatio
    value: float            # rounded to 0.01, which is also what the verdict judges
    verdict: Verdict
    message: str


_EVERETT_RATIOS = "The Relation of Snatch, Clean & Jerk and Squat Weights"
_ROMAN = "The Training of the Weightlifter"
_DRECHSLER = "The Weightlifting Encyclopedia: A Guide to World Class Performance"
_LAPUTIN = "Managing the Training of Weightlifters"
_LI = "Assessing the Technical Preparedness of Weightlifters"
_KONO = "Weightlifting, Olympic Style"
_GUO = "Chinese Weightlifting: Technical Mastery and Training"

LIFT_RATIOS: tuple[LiftRatio, ...] = (
    LiftRatio(
        key="snatch_cj", label="Snatch / C&J", numerator="snatch", denominator="clean_and_jerk",
        low=0.78, high=0.83, clear_low=0.75, clear_high=0.85,
        low_means="Kono: most likely snatch technique; Roman: give the snatch exercises a larger share",
        high_means="Kono: leg power, clean or jerk technique; "
                   "Drechsler: more time on the C&J, squat and clean pull",
        sources=(
            Citation("Everett", _EVERETT_RATIOS, 7743, "the snatch about 78-83% of the clean & jerk"),
            Citation("Takano", "Weightlifting Programming: A Winning Coach's Guide", 5152,
                     "the snatch will fall in the range of 78-82% of the clean & jerk"),
            Citation("Roman", _ROMAN, 12886, "An optimal snatch to the clean and jerk ratio is 78%"),
            # his lagging example is 120 / 160 = 0.75; Chernyak's historical range starts there too
            Citation("Roman", _ROMAN, 12886, "then the portion of snatch exercises is increased"),
            Citation("Chernyak", "Stabilizing the Technique of the Jerk", 8318,
                     "the snatch to clean and jerk ratio is 75 – 82%"),
            Citation("Kono", _KONO, 13698, "If it reads less than approximately 80% of your C&J, "
                                           "you need to work, most likely, on your Snatch technique"),
            Citation("Kono", _KONO, 13698, "If your C&J does not measure up to 125% of your Snatch lift, "
                                           "you need to work either on your: 1) leg power"),
            Citation("Drechsler", _DRECHSLER, 6135, "his snatch is more than 85% of his C&J when the "
                                                    "typical relationship is closer to 80%"),
            Citation("Drechsler", _DRECHSLER, 6135, "spent in the C&J and related exercises (the squat and the "
                                                    "clean pull)"),
        ),
    ),
    LiftRatio(
        key="snatch_back_squat", label="Snatch / Back Squat", numerator="snatch", denominator="back_squat",
        low=0.60, high=0.65, clear_low=0.58, clear_high=0.70,
        low_means="Everett: strength isn't reaching the lift, work on technique, speed and maybe pulling strength",
        high_means="Everett: already lifting a large share of the squat, build squat strength",
        sources=(
            Citation("Li", _LI, 8799, "60 – 62% for the snatch and 80 – 82% for the clean and jerk"),
            # his grades: poor, satisfactory, good, excellent
            Citation("Li", _LI, 8801, "55 – 59% 60 – 65% 66 – 70% 71%& above"),
            Citation("Li", _LI, 8800, "T/S 58-62%"),
            Citation("Chernyak", _LAPUTIN, 6524, "is equal to a mean of 62% of the squat"),
            Citation("Charniga", "A Weightlifter’s Excess Bodyweight and Sport Results", 8243,
                     "in the middle weight classes was an average of 63 to 65% and only 59% in the 105+ kg class"),
            Citation("Everett", _EVERETT_RATIOS, 7744,
                     "emphasizing technique, speed and maybe pulling strength is a more appropriate strategy"),
            Citation("Everett", _EVERETT_RATIOS, 7744, "emphasizing increasing squat strength is a good strategy"),
        ),
    ),
    LiftRatio(
        # Several sources relate the front squat to the C&J, not to a separate clean max.
        key="front_squat_cj", label="Front Squat / C&J", numerator="front_squat", denominator="clean_and_jerk",
        low=1.08, high=1.18, clear_low=1.05, clear_high=None,
        low_means="Everett: essentially no strength reserve in the clean, build squat strength",
        high_means=None,
        sources=(
            Citation("Laputin & Oleshko", _LAPUTIN, 6521, "front squat, from 116 to 108%"),
            Citation("Everett", "Ask Greg: Improving Clean: Power Clean and Snatch: Overhead Squat Ratios", 7616,
                     "the clean & jerk should be 85-90% of the front squat"),
            Citation("Guo", _GUO, 14210, "Front Squat 118 30kg more"),
            # a 95 % clean is a front squat of 1.05 x the clean
            Citation("Everett", "Olympic Weightlifting: A Complete Guide for Athletes and Coaches", 4535,
                     "cleaning 95% of his or her best front squat"),
        ),
    ),
    LiftRatio(
        key="back_squat_cj", label="Back Squat / C&J", numerator="back_squat", denominator="clean_and_jerk",
        low=1.25, high=1.35, clear_low=1.20, clear_high=1.40,
        low_means="Everett: build squat strength; Roman: give squats a larger share",
        high_means="Everett: strength isn't reaching the lift, work on technique, speed and maybe pulling strength; "
                   "Roman: squat less",
        sources=(
            Citation("Everett", _EVERETT_RATIOS, 7743, "the back squat be about 125-135% of the clean"),
            Citation("Laputin & Oleshko", _LAPUTIN, 6521, "back squat, from 135 to 127%"),
            Citation("Ivanov", "The Relative Value of the Back Squat in the Training of Weightlifters", 8847,
                     "typically 127 to 139% of the clean and jerk for top lifters"),
            Citation("Guo", _GUO, 14210, "Back Squat 131 50kg more"),
            Citation("Drechsler", _DRECHSLER, 6043, "Most lifters can squat from 120% to 140% of their best C&J"),
            Citation("Everett", _EVERETT_RATIOS, 7744, "emphasizing increasing squat strength is a good strategy"),
            Citation("Everett", _EVERETT_RATIOS, 7744,
                     "emphasizing technique, speed and maybe pulling strength is a more appropriate strategy"),
            Citation("Roman", _ROMAN, 12889, "The portion of squats in the general volume of training is increased "
                                             "when the results in this exercise lags behind the optimum"),
            Citation("Roman", _ROMAN, 12889, "The loading in squats is reduced when the achievements in this "
                                             "exercise exceed the optimum"),
        ),
    ),
)


def _judge(ratio: LiftRatio, value: float) -> tuple[Verdict, str]:
    if ratio.clear_low is not None and ratio.low_means and value < ratio.clear_low:
        return "low", ratio.low_means
    if ratio.clear_high is not None and ratio.high_means and value > ratio.clear_high:
        return "high", ratio.high_means
    if value < ratio.low:
        return "below", "Below the typical range, not a problem on its own"
    if value > ratio.high:
        return "above", "Above the typical range, not a problem on its own"
    return "ok", "Within the typical range"


def evaluate_ratios(maxes: Mapping[str, float | None]) -> list[RatioResult]:
    """Every ratio both of whose lifts have a max, in table order. `maxes` is
    keyed by intensity reference; pass recorded maxes only — an estimated one is
    itself a ratio and would always look balanced."""
    results = []
    for ratio in LIFT_RATIOS:
        num, den = maxes.get(ratio.numerator), maxes.get(ratio.denominator)
        if not num or not den:
            continue
        value = round(num / den, 2)
        results.append(RatioResult(ratio, value, *_judge(ratio, value)))
    return results
