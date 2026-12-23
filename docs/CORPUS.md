# Knowledge Corpus

State of the ingested source material backing retrieval. Update this file after
any ingest, re-ingest, or bulk delete.

**Totals (2026-12-22, live counts):** 8,051 chunks (7,610 live, 441 quarantined) · 5,099 principles (94 marked duplicate, over 72 canonical rows) · 762 sources · 47 templates. Five research papers were re-ingested that day from Europe PMC JATS (the *Re-ingested* note under the tables); principles, sources and templates did not change. **The golden set has not been extended and the retrieval gate has not been re-run since**, so the baseline in `docs/RETRIEVAL_EVAL.md` predates these chunks.
**Totals (2026-12-09, late):** 7,987 chunks (7,552 live, 435 quarantined) · 5,099 principles (94 marked duplicate, over 72 canonical rows) · 762 sources · 47 templates. Vorobyev (#21) re-OCR'd and re-ingested that evening (OCR-FLIP: 216 upside-down pages; 121 → 133 chunks, 182 → 235 principles). Earlier that day: Since 2026-10-12: Catalyst top-ups and the *Snatch Error Correction Manual* (#30, 852), then the 2026-12-09 corpus-gap batch, rows #31–#36 (sources 864–869: the SRC-1/2/3/5/6/8 items in TODO.md). `dedupe_principles.py` re-run after the batch: 10 new links, all within the batch's own sources. The golden set was extended the same day; the baseline was not re-frozen (`docs/RETRIEVAL_EVAL.md`).
**Totals (2026-10-12):** 7,292 chunks (6,969 live, 323 quarantined) · 4,205 principles (81 marked duplicate) · 744 sources · 45 templates; every vector on `text-embedding-3-large` (EMBED-1; the `-small` rollback table `emb_backup_small_20260922` was dropped 2026-10-12). Since 2026-09-22: Kono (#27, source 807) re-OCR'd with GPT-6.1 Sol and re-ingested — 201 → 238 chunks, 174 → 113 principles (audit: 0 unsupported), its 2 templates (one Chapter 4 workout parsed twice) now stored as prose; `dedupe_principles.py` re-run (81 links, 63 canonical rules); golden set extended over the new Kono candidates, gate unchanged (nDCG@5 0.7953).
**Snapshot 2026-09-22, evening:** 7,255 chunks (6,933 live, 322 quarantined) · 4,266 principles (99 marked duplicate) · 744 sources · 47 templates. Since that morning: test-fixture source 46 deleted, Cissik's Medvedyev summary (#28), 12 open-access papers (#29, AUD-5).
There is one corpus database — the machine this repo runs on. Earlier notes about a separate
"corpus DB machine" and a diverging "dev copy" described the same box; the runbook that was
kept for replaying ops elsewhere is retired (`docs/DB-MACHINE-RUNBOOK.md` is history only).
**Snapshot 2026-09-20:** 4,607 chunks · 2,234 principles · 612 sources · 39 templates —
Medvedev re-chunked (613 × 324 chars → 143 × 1,430; the OCR'd session labels were being read
as headings), `relabel_chunk_types.py` applied (`concept` 50 % → 22 % of the corpus), Takano /
Medvedev page-fragment templates deleted. Golden set + baseline rebuilt the same day.
**Snapshot after the book additions, 2026-09-21:** 6,835 chunks (6,550 live, 285 quarantined) ·
4,182 principles · 732 sources · 47 templates — rows 12–27 below. Rows 19–27 went through the OCR-QA
gate (0 unresolved pages) and the per-source Jev quarantine pass at ingest; the dedupe / relabel /
golden-set rebuild ran afterwards (`docs/RETRIEVAL_EVAL.md`).

**Snapshot after the full re-ingest, 2026-09-16:** 5,077 chunks · 2,135 principles · 612
sources · 49 templates. All seven PDF sources re-chunked on joined pages with
`--contextualize` (runbook §8b), Catalyst re-crawled (428 articles → 1,055 chunks, 2.5 per
article, was ≈ 1), Charniga ingested from the Wayback Machine (168 of 209 articles → 1,001
chunks; 41 snapshots are 51-char stubs and stay pending). Every chunk written that day carries
a `context_prefix`.

---

## Ingested Sources

Listed in ingestion order. `source_id` is the row in `sources`; the profile is
the `SOURCE_PROFILE_MAP` entry in `processors/source_profiles.py` that controls chunk
size.

| # | Source | Format | `source_id` | Profile | Chunks | Principles |
|---|--------|--------|------------:|---------|-------:|-----------:|
| 1 | Everett — *Olympic Weightlifting* | EPUB | 507 | programming | 587 | 76 |
| 2 | Zatsiorsky — *Science and Practice of Strength Training* | PDF | 51 | theory_heavy | 333 (was 430 page-chunks; 22.6 paras/chunk) | 347 |
| 3 | Drechsler — *Weightlifting Encyclopedia* | PDF | 52 | theory_heavy | 790 (was 603 page-chunks; 14.6 paras/chunk) | 459 |
| 4 | Catalyst Athletics articles (2026-10-19: + #2261, #2273 via `url_lists/catalyst_new.json`, + 9 of 30 *General Training* articles — section 1 crawled from now on, the 21 off-topic CrossFit/fitness posts marked done unfetched) | Web | — (415 rows with chunks, + 11) | web (dynamic) | 1,055 (was 446) + 31 | 495 |
| 5 | Laputin — *Managing the Training of Weightlifters* | PDF (vision OCR) | 499 | soviet | 101 (was 110; 8.9 paras/chunk) | 125 |
| 6 | Takano — *Weightlifting Programming* | PDF | 2 | programming | 106 (was 218; 8.7 paras/chunk) | 141 |
| 7 | Medvedev — *A Program of Multi-Year Training in Weightlifting* (1986; the `sources` row was titled *A System of…* until 2026-09-20) | PDF (vision OCR) | 501 | soviet | 141 (+2 quarantined; was 613 × 324 chars before the 2026-09-20 session-label fix) | 188 (+18 templates) |
| 8 | Everett — *Olympic Weightlifting for Sports* | PDF | 502 | programming | 25 (was 172; 10.5 paras/chunk) | 40 |
| 9 | Israetel — *Scientific Principles of Hypertrophy Training* | EPUB | 504 | programming | 206 | 21 |
| 10 | Starrett — *Becoming a Supple Leopard* | EPUB | 505 | theory_heavy | 137 | 16 |
| 11 | Dan John — *Intervention* | PDF | 506 | programming | 123 (was 266; 17.0 paras/chunk) | 66 |
| 12 | Charniga — sportivnypress.com (Wayback) | Web | — (208 rows) | web (dynamic) | 1,245 (was 1,001; 40 bot-check stubs recovered 2026-09-20) | 344 |
| 13 | Stronger by Science — 29 curated articles (`url_lists/sbs.json`) | Web | — (29 rows) | web (dynamic) | 285 | 140 |
| 14 | JTS / Max Aita — 24 articles of 98 listed (`url_lists/jts.json`) | Web | — (24 rows) | web (dynamic) | 82 | 20 |
| 15 | Pendlay — beginner program (Lift Vault mirror) | Web | — | web (dynamic) | 7 | 10 |
| 16 | Pritchard — taper thesis + 2 accepted manuscripts | PDF | 742–744 | research | 132 | 100 |
| 17 | Research sweep — 13 open-access papers (table below) | PDF / Europe PMC text | 745–752, 794–798 | research | 355 (+7; 303 before four of them were re-ingested 2026-12-22) | 138 |
| 18 | Kono — *Championship Weightlifting* excerpt (Catalyst) | Web | — | web (dynamic) | 2 | 0 |
| 19 | Roman — *The Training of the Weightlifter* (1986, tr. 1988) | PDF (vision OCR, scan) | 799 | soviet | 150 (+5 quarantined) | 421 |
| 20 | Verkhoshansky — *Programming and Organization of Training* (1985, tr. 1988) | PDF (vision OCR, `--force-vision`) | 800 | theory_heavy | 89 (+6) | 31 |
| 21 | Vorobyev — *A Textbook on Weightlifting* (1978) | PDF (vision OCR, scan; `--flip-pages 40,44,47-57,83,118-319` — 216 pages scanned upside down, re-OCR'd turned and re-ingested 2026-12-09, OCR-FLIP) | 801 | theory_heavy | 123 (+10) | 235 |
| 22 | Bompa & Buzzichelli — *Periodization of Strength Training for Sports*, 4th ed. | EPUB (Kobo) | 802 | programming | 250 | 536 |
| 23 | Zhekov / Charniga — *Weightlifting Training and Technique* | EPUB (Kobo) | 803 | theory_heavy | 81 | 86 (+2 templates) |
| 24 | Charniga — *Weightlifting Training and Biomechanics* | EPUB (Kobo) | 804 | theory_heavy | 113 | 0 |
| 25 | Charniga — *There Is No System* | EPUB (Kobo) | 805 | theory_heavy | 56 (14 deduped vs the Wayback essays) | 26 (+2 templates) |
| 26 | Charniga — *A De-Masculinization of Strength* | EPUB (Kobo) | 806 | theory_heavy | 101 | 0 |
| 27 | Kono — *Weightlifting, Olympic Style* (2010) | PDF (vision OCR, scan; re-OCR'd with GPT-6.1 Sol 2026-10-12) | 807 | programming | 230 (+8) | 113 |
| 28 | Cissik — blog summary of Medvedyev's *A System of Multi-Year Training* (2026), stopgap for row 8 below | Web + 7 hand-transcribed table images (`sources/url_lists/cissik_medvedyev.py`) | 808 | web (dynamic) | 4 | 52 (14 recommendations cleared 2026-09-22 — see note) |
| 29 | AUD-5 open-access papers (12, Europe PMC JATS): deload — Bell 2023 Delphi consensus, Rogerson 2024 survey, Coleman 2024 RCT; sleep — Doherty 2021; injury — Lee 2026 youth/adult surveillance, Huebner 2022 older lifters, Tung 2024 systematic review; RIR-RPE — Helms 2016; female athletes — Colenso-Semple 2023 menstrual cycle; concurrent training — Schumann 2022; ISSN protein 2017 and caffeine 2021 position stands | Europe PMC text | 809–820 | research (the first papers to actually get it — see note) | 385 (+36; Doherty re-ingested 2026-12-22) | 32 |
| 30 | Everett — *Snatch Error Correction Manual* (Catalyst, 2018 PDF) | PDF (text layer, `--contextualize`) | 852 | programming | 34 (25 `fault_correction`, 9 `concept`; 0 quarantined) | 17 (13 `technique`) |
| 31 | Pierce, Hornsby & Stone — *Weightlifting for Children and Adolescents: A Narrative Review* (Sports Health 2022; SRC-5) | PDF (text layer, saved by hand, `--contextualize`) | 864 | research | 21 (+8) | 25 |
| 32 | Verkhoshansky & Verkhoshansky — *Special Strength Training: Manual for Coaches* (2011; SRC-8) | PDF (vision OCR, image-only scan; `--max-pages 134` leaves out the photo-only back cover) | 865 | theory_heavy | 65 (+8) | 210 (its 6 templates, all jump / rowing / American football / tennis programs, deleted 2026-12-09 as not weightlifting) |
| 33 | Slater & Phillips — *Nutrition guidelines for strength sports* (J Sports Sci 2011; SRC-6) | PDF (text layer, saved by hand) | 866 | research | 20 (+15: cover sheet, references) | 0 (no principle category covers nutrition) |
| 34 | Comfort et al. — *NSCA Position Statement on Weightlifting for Sports Performance* (JSCR 2023; SRC-1) | PDF (text layer) | 867 | research | 60 (+23: references, download banners) | 23 |
| 35 | Foreman — *Olympic Weightlifting for Masters: Training at 30, 40, 50 & Beyond* (Catalyst, 2014; SRC-2) | EPUB | 868 | programming | 128 (+5) | 151 (+3 templates) |
| 36 | Buitrago & Ma — *Chinese Weightlifting: Technical Mastery and Training* (Ma Strength, 2018; SRC-3) | PDF (vision OCR, `--force-vision`: the text layer is glyph-shifted garbage; `--blank-pages` for the 18 chapter-opener photos) | 869 | programming | 222 (+43: TOC, figure lists, bibliography) | 415 |

Papers (#16, #17, #29): until 2026-09-22 `pipeline.py --type article` sized every article by word count and never consulted `SOURCE_PROFILE_MAP`, so rows 16–17 were chunked with the web profiles despite being mapped to `research`; `_select_chunker` now lets a mapped title win (#29 is the first batch on `research` 700/150). Rows 16–17 keep their chunks until a re-ingest, which four papers of row 17 have had (next note). #29 yielded few principles (32 from 12 papers) — reviews and surveys state findings, not rules.

Re-ingested 2026-12-22 with the fixed JATS extractor (tables as one block, formulas kept, `<floats-group>` tables read) and `--contextualize`. Chunks whose text did not change were kept by hash; the ones the pipeline no longer produces were deleted.

| Paper | `source_id` | PMCID | Live chunks |
|---|--:|---|--:|
| Hornsby 2017 | 747 | PMC5969034 | 37 |
| Suarez 2019 | 748 | PMC6628423 | 20 (+4 quarantined) |
| Huebner 2022 (master weightlifters) | 749 | PMC8910750 | 40 (+3) |
| Stavropoulos 2025 | 751 | PMC11843885 | 21 |
| Doherty 2021 | 812 | PMC8072992 | 41 (+2) |

Their files are the `… (JATS 2026-12).txt` ones in `sources/research/`; the September extractions are still beside them. The runs also extracted new principles, which were removed again: several turned one survey's findings into rules for every athlete (BUG-83, open). Check a paper's principles after ingesting it.

Cissik (#28): 14 of its 52 principles had a `recommendation` number the post never states (juvenile ceiling 85 %, technique-learning ceilings 60/70/75 %, ≤ 6 sessions/week, GPP shares stored as `volume_modifier`, monthly lift counts as `total_reps_max`, the competition-week 13–16 % share as a 0.15 modifier). Their `recommendation` was set to `{}` on 2026-09-22; the rule name and `rationale` (which keeps the source's real figures) are unchanged. Supported numbers were kept (pulls ≤ 90 %, the 50–80 / 80–90 / 95 %+ zones, 850/1500 ≈ 0.57).

Takano (#6) produced 16 generic program templates in March and 18 chapter-titled ones on the
2026-09-16 re-ingest; the page-fragment duplicates were deleted on 2026-09-20 and 18 remain.
Everett *for Sports* (#8) produced 11 exercises in March; the 2026-09-16 run upserted 6 existing
names and created none. The principle counts jumped (161 → 748) because the joined-page
sections reach the extractor whole — Zatsiorsky alone yields 347; cross-source near-duplicates
are marked by `dedupe_principles.py` (88 as of 2026-09-21, `duplicate_of`).

Medvedev (#7) is a catalogue of day-by-day sessions (`1. P. Cl.: 70 x 5, 80 x 2 x 2 …`). The
OCR renders the session labels as markdown headings, which both splitters read as section
breaks, so it came out as 613 chunks of ~324 chars even after the page-join fix. Fixed on
2026-09-20 (`OCR_LABEL_LOOKAHEAD` + the week-boundary flush, see CLAUDE.md): 143 chunks of
~1,430 chars, one or two log weeks each.

### Files on disk (`oly-ingestion/sources/`, gitignored)

Renamed 2026-09-20 to `Author - Title (Year, Publisher).ext` so a title in this table maps
to one file; the OCR cache is keyed by file hash, so renames cost nothing. Keep the scheme
for new books, and make the `--title` you pass match the `SOURCE_PROFILE_MAP` key.

| # | File |
|---|---|
| 1 | `Greg Everett - Olympic Weightlifting_ A Complete Guide for Athletes & Coaches (2016, Catalyst Athletics).epub` |
| 2 | `Vladimir Zatsiorsky, William Kraemer, Andrew Fry - Science and Practice of Strength Training (2021, 3rd ed, Human Kinetics).pdf` |
| 3 | `Arthur Drechsler - The Weightlifting Encyclopedia (1998, A is A Communications).pdf` |
| 5 | `N.P. Laputin, V.G. Oleshko - Managing the Training of Weightlifters (1982, Sportivny Press).pdf` |
| 6 | `Bob Takano - Weightlifting Programming_ A Winning Coach's Guide (2012, Catalyst Athletics).pdf` |
| 7 | `A.S. Medvedev - A Program of Multi-Year Training in Weightlifting (1986, Sportivny Press 1995).pdf` — plus the `… (OCR text reconstructed 2026-09-20).txt` the 2026-09-20 re-chunk ran from |
| 8 | `Greg Everett - Olympic Weightlifting for Sports (2012, Catalyst Athletics).pdf` |
| 9 | `Mike Israetel - Scientific Principles of Hypertrophy Training (2021, Renaissance Periodization).epub` |
| 10 | `Kelly Starrett - Becoming a Supple Leopard (2015, 2nd ed, Victory Belt).epub` |
| 11 | `Dan John - Intervention (2013, On Target Publications).pdf` |
| 19 | `R.A. Roman - The Training of the Weightlifter (1986, Sportivny Press 1988, scan).pdf` |
| 20 | `Y.V. Verkhoshansky - Programming and Organization of Training (1985, Sportivny Press 1988, scan).pdf` |
| 21 | `A.N. Vorobyev - A Textbook on Weightlifting (1978, Sportivny Press, scan).pdf` |
| 22 | `Tudor Bompa, Carlo Buzzichelli - Periodization of Strength Training for Sports (2021, 4th ed, Human Kinetics).epub` |
| 23–26 | `Ilya Zhekov, Andrew Charniga - Weightlifting Training and Technique (2020, Sportivny Press).epub`, `Andrew Charniga - {Weightlifting Training and Biomechanics, There Is No System, A De-Masculinization of Strength} (2019, Sportivny Press).epub` |
| 27 | `Tommy Kono - Weightlifting, Olympic Style (2010, Hawaii Kono Weightlifting, scan).pdf` |
| 30 | `Greg Everett - Snatch Error Correction Manual (2018, Catalyst Athletics).pdf` |
| 32 | `Y. Verkhoshansky, N. Verkhoshansky - Special Strength Training_ Manual for Coaches (2011, Verkhoshansky SSTM, scan).pdf` |
| 35 | `Matt Foreman - Olympic Weightlifting for Masters_ Training at 30, 40, 50 & Beyond (2014, Catalyst Athletics).epub` |
| 36 | `Manuel Buitrago, Ma Jianping - Chinese Weightlifting_ Technical Mastery and Training (2018, Ma Strength).pdf` |
| 16–17, 31, 33, 34 | `research/<Author Year - short title (journal)>.pdf|.txt` |

`sources` rows with no chunks, kept for the run history: 3 and 53 (March 2026 Laputin attempts;
499 is the live one), 4 (Zatsiorsky; 51 is live), 5 (*A System of Multi-Year Training* — a
placeholder, the book was never obtained), 6 (*Exercise Taxonomy* manual — seeds exercises, not
chunks), and — until 2026-09-22 — 46 (`__test__ Pipeline FailTest`, a test fixture that leaked into
this DB; deleted with its one failed run). Separately, 17 web sources own no chunks: 3 appear only in `chunk_sources` (their
text was deduplicated against an earlier source), and 14 completed their runs without producing
any chunks.

Chunk counts for rows 1–18 are totals including quarantined rows (they were written before the
quarantine pass existed); rows 7 and 19–27 give live chunks with the quarantined count in
parentheses. Live counts per source: `select source_id, count(*) from knowledge_chunks where not
quarantined group by 1`.

### Notes

- **Everett (#1)** was re-ingested 2026-03-18 after the EPUB paragraph-extraction
  fix (was 198 chunks / 44 principles at `source_id=1`).
- **Catalyst (#4)** was re-crawled on 2026-09-16 after the HTML paragraph fix (1,055 chunks, 2.5 per article).
- **All seven PDF sources (#2, #3, #5, #6, #7, #8, #11) were ingested *before* the
  PDF page-join fix (RAG-H1, 2026-09-15)** and are chunked by page: 100% of the
  PyMuPDF chunks were single-paragraph, Medvedev 269-char fragments — all seven were
  re-ingested on 2026-09-16 (and Medvedev again on 2026-09-20 for the session-label fix).
  Result: fewer, larger chunks (Takano 229 → ~160 at mean ~590 est. tokens;
  Zatsiorsky ~0.9 chunks/page at mean ~810) and chapter metadata on nearly every
  chunk instead of 3%. Evidence and measurements: [RAG_RESEARCH.md §5.1](RAG_RESEARCH.md).

---

## Planned Additions

Task #23 in [../TODO-audit-2026-07-03.md](../TODO-audit-2026-07-03.md). Everything
here was **not yet ingested** when written. As of 2026-09-21 every row has gone in except
row 8 (*A System of…*), the Kono *Championship Weightlifting* book (row 11 — only the free
excerpt) and Verkhoshansky's *Special Strength Training* (row 10 — his *Programming and
Organization of Training* went in instead); see *Status of rows 1–12* below. The table is
kept as written, ordered by the original ingest priority (free material first).

The gaps this is meant to close: concrete Soviet loading prescriptions beyond
Medvedev, competition tapering/peaking (nothing in the corpus covers it), and
beginner-level structured programming (`RETRIEVAL_EVAL` Q4 returns 0 hits).

Half of these need buying, and one is print-only, so the last column records what
to fall back on when the primary route doesn't work out — a blocked row shouldn't
silently stall the gap it was meant to fill.

| # | Source | Fills | Route · profile | Primary access | Substitute if that falls through |
|--:|--------|-------|-----------------|----------------|----------------------------------|
| 1 | **Charniga** — translated essays (~215) | Soviet methodology, restoration, technique | `ingest_web.py --site charniga` · web (dynamic) | **Free.** Wayback CDX — sportivnypress.com is defunct (DNS gone; Charniga died Jan 2025). Steps in [DB-MACHINE-RUNBOOK.md](DB-MACHINE-RUNBOOK.md) §8 | None needed — the Archive *is* the source of record |
| 2 | **Stronger by Science** (Nuckols) articles | Periodization + tapering, modern evidence base | `ingest_web.py --site sbs` (site config still to write) · web | **Free** HTML | #5 covers programming but not tapering; #3/#4 cover tapering but not periodization |
| 3 | **Pritchard** — *Tapering Strategies to Enhance Maximal Strength* (PhD thesis, AUT 2017) | Tapering/peaking — the largest single gap | PDF · `research` | **Free** open-access PDF ([AUT repository](https://openrepository.aut.ac.nz/items/8319a680-1486-4c46-96dc-5736e3a7d732)) | #4, which is much narrower |
| 4 | **Pritchard et al.** — short-term training cessation as a taper (accepted manuscript) | Tapering — cessation protocols | PDF · `research` | **Free** ([Bond repository](https://pure.bond.edu.au/ws/files/27624950/AM_Short_term_training_cessation_as_a_method_of_tapering_to_improve_maximal_strength.pdf)) | Largely subsumed by #3 if that lands; also a [higher-vs-lower intensity taper AM](https://pure.bond.edu.au/ws/files/29759929/AM_Higher_vs._Lower_Intensity_Strength_Training_Taper_Effects_on_Neuromuscular_Performance.pdf) |
| 5 | **JTS / Max Aita** programming articles | Beginner → structured programming (`RETRIEVAL_EVAL` Q4 = 0 hits) | `ingest_web.py --site jts`, or a curated URL list · web | **Free** HTML ([jtsstrength.com](https://www.jtsstrength.com/programming-for-weightlifting/)) | #6, for the beginner gap only |
| 6 | **Pendlay** — beginner program (archived) | Same beginner gap as #5 | single-page web or PDF · web | **Free** via a [Lift Vault](https://liftvault.com/programs/olympic/glenn-pendlay-beginner-olympic-weightlifting-program-spreadsheet/) mirror of the old Pendlay.com article | #5 |
| 7 | **R.A. Roman** — *The Training of the Weightlifter* | Concrete %/volume/frequency tables feeding Prilepin-style validation | book · `soviet` | **Buy.** Russian Weightlifting Library ebook compilation (Amazon/Kobo/Google Play) — cleanest text; print in stock at [EliteFTS](https://elitefts.com/collections/best-books-to-read) | **#1 partially covers this** — the Charniga essays include Roman and Prilepin pieces formerly on Sportivny Press. Ingest #1 first and re-measure the gap before buying |
| 8 | **A.S. Medvedev** — whichever volume is not yet ingested | The second Medvedev volume | book · `soviet` | **Buy** Kindle: [B08HYBSGWS](https://www.amazon.com/System-Multi-Year-Training-Weightlifting-Russian-ebook/dp/B08HYBSGWS) *(A System of Multi-Year Training)* or [B08H8S4WT4](https://www.amazon.com/Program-Multi-Training-Weightlifting-Russian-ebook/dp/B08H8S4WT4) *(A Program of…)* — whichever is **not** `source_id=501` | None. #1 is thin on Medvedev specifically |
| 9 | **A.N. Vorobyev** — *A Textbook on Weightlifting* | Soviet theory | book · `theory_heavy` | **Buy** ([Amazon B0007BVA9M](https://www.amazon.com/textbook-weightlifting-N-Vorobyev/dp/B0007BVA9M)) | Library / interlibrary loan, or archive.org controlled digital lending |
| 10 | **Verkhoshansky** — *Special Strength Training: Manual for Coaches* | The strength-limiter query family | book · `theory_heavy` | **Buy** the official ebook from [verkhoshansky.com](https://www.verkhoshansky.com/) (~€55, bundled with Block Training System) — clean text | Used print, ISBN 9788890403828 (~$30–54, [BooksRun](https://booksrun.com/9788890403828-special-strength-training-manual-for-coaches)) + `--vision` OCR |
| 11 | **Tommy Kono** — *Weightlifting, Olympic Style* + *Championship Weightlifting* | Thin `fault_correction` retrieval | book · `programming` | **Print only — no legitimate ebook exists.** Both self-published in Honolulu ([Densho](https://encyclopedia.densho.org/Tommy_Kono/)); used copies on eBay, then `--vision` OCR of the owned copy | Free single-chapter [Catalyst excerpt](https://www.catalystathletics.com/article/63/Championship-Weightlifting-by-Tommy-Kono-Book-Excerpt/) — enough to test the retrieval gain before paying ~$120 |
| 12 | **Bompa & Buzzichelli** — *Periodization* | `periodization` chunk_type coverage | book · `programming` | **Buy** Kindle: *Periodization of Strength Training for Sports*, 4th ed. 2021 ([171820308X](https://www.amazon.com.be/-/en/Periodization-Strength-Training-Sports-Tudor/dp/171820308X)) | *Periodization Training for Sports*, 3rd ed. ([1450469434](https://www.amazon.com.be/-/en/Tudor-Bompa/dp/1450469434)). Avoid the Human Kinetics app ebook either way — Kindle extracts far more cleanly |

### Prerequisites and rules

- **The `research` profile (rows 3–4) exists since 2026-09-20** at `soviet`'s 700/150;
  the three Pritchard titles are in `SOURCE_PROFILE_MAP`.
- **Rows 2, 5 and 6 are curated URL lists**, not crawls: `sources/url_lists/{sbs,jts,pendlay}.json`
  (committed — the rest of `sources/` is ignored), ingested with
  `ingest_web.py --site urls --url-file …`. `fetch_generic_article` picks the tightest
  WordPress container holding the article, drops share/related/affiliate/TOC widgets and
  the trailing related-posts block, takes the author from `<meta name="author">` or the
  byline, and skips pages under `GENERIC_MIN_WORDS` (JTS video landing pages). To add
  articles, append URLs to the list and re-run; `sources/urls_progress.json` skips the rest.
- **Add every book title to `SOURCE_PROFILE_MAP` before ingesting it** — see the
  profile section below. Rows 1–2 and 5–6 are web ingests and never consult it.
- **Prefer clean ebook text to OCR.** Compare the Everett/Israetel EPUBs against
  the vision-OCR'd Laputin/Medvedev. Reserve `--vision` for scanned copies you own —
  which, since the Russian Weightlifting Library ebooks were delisted, is how Roman,
  Vorobyev, Verkhoshansky and Kono (rows 19–21, 27) went in, all through the OCR-QA gate.
- **Public-domain Saxon/Sandow texts are out of scope** (wrong era to be useful here).
- **Re-run the retrieval eval after each batch** and update
  [RETRIEVAL_EVAL.md](RETRIEVAL_EVAL.md), the Ingested Sources table above, and the
  corpus table in `README.md`.

### Status of rows 1–12 (updated 2026-09-22, checked against `sources` and `oly-ingestion/sources/`)

| Row | Status | Ingested as |
|---|---|---|
| 1–6 | ✅ 2026-09-16 / 09-20 | Ingested Sources #12–#16 |
| 7 Roman | ✅ 2026-09-21 — used print scan, `--vision` | #19 (`source_id` 799) |
| 8 Medvedev *A System of…* | ◐ **Book not obtained** (print and ebook both unavailable 2026-09-22; `sources` row 5 is an empty placeholder). Stopgap: Cissik's summary with its tables — stages, GPP share, NL per month by class, pre-competition weekly variants, intensity-zone and exercise-category distributions | #28 (808) |
| 9 Vorobyev | ✅ 2026-09-21 — *A Textbook on Weightlifting* (1978) scan, `--vision` | #21 (801) |
| 10 Verkhoshansky | ✅ *Programming and Organization of Training* 2026-09-21 (scan, `--force-vision`); *Special Strength Training* 2026-12-09 (bought scan, `--vision`) | #20 (800), #32 (865) |
| 11 Kono | ◐ *Weightlifting, Olympic Style* ✅ 2026-09-21 (scan, `--vision`); *Championship Weightlifting* only as the free Catalyst excerpt | #27 (807), #18 |
| 12 Bompa | ✅ 2026-09-21 — Kobo EPUB (4th ed.) | #22 (802) |
| — Charniga compilations (Kobo) | ✅ 2026-09-21 — the four still-sold Sportivny Press ebooks | #23–#26 (803–806) |
| — Laputin clean text | Not obtained (the OCR'd `source_id=499` stays) | — |

The 2026-09-20 notes below explain the routes; they predate the purchases.

- **Rows 7, 8, 9 and Verkhoshansky (row 10) were one purchase — and are now delisted.**
  Sportivny Press moved the *Russian Weightlifting Library* to ebooks in 2019–2020 (Kobo,
  Google Play, Nook, Apple, Amazon; publisher Andrew Charniga). Checked 2026-09-20: none of
  them is on Kobo or Nook any more and Google Play shows "not available in your country" in
  CA/US/UK — pulled after Charniga's death. Still sold digitally: only Charniga's own
  compilations (*Weightlifting Training and Technique* — the Zhekov / Dvorkin / Roman
  articles — *Training and Biomechanics*, *There is No System*, *De-Masculinization*) on
  [Kobo CA](https://www.kobo.com/ca/en/ebook/weightlifting-training-and-technique). For the
  books themselves the legitimate route is now used print ([EliteFTS](https://elitefts.com/products/the-training-of-the-weightlifter),
  Westside Barbell list Roman) plus `--vision` OCR. The list as it was: Roman *The Training of the
  Weightlifter* and *The Snatch, the Clean and Jerk*; Medvedyev *A System of…* and
  *A Program of…* (row 8: `source_id=501` is *A Program of…* — its title page says so; the DB title was wrong until 2026-09-20 — so buy *A System of…*,
  [B08HYBSGWS](https://www.amazon.com/System-Multi-Year-Training-Weightlifting-Russian-ebook/dp/B08HYBSGWS));
  Vorobyev *Weightlifting: Textbook for the Institutes of Sport of the USSR*;
  Verkhoshansky *Fundamentals of Special Strength Training in Sport* **and**
  *Programming and Organization of Training* (the latter is the periodization text —
  closer to this corpus's gap than *Special Strength Training: Manual for Coaches*);
  Laputin & Oleshko (a clean-text replacement for the OCR'd `source_id=499`); and the
  Zhekov/Lukashev compilation *Weightlifting Training and Technique* (biomechanics).
  Bompa (row 12) is on [Kobo CA](https://www.kobo.com/ca/en/ebook/periodization-of-strength-training-for-sports) as an EPUB.
- **Row 11 (Kono)** — the free Catalyst excerpt is ingested (`sources/url_lists/extras.json`);
  *Weightlifting, Olympic Style* followed as an OCR'd scan on 2026-09-21.
- **Row 12 (Bompa)** — bought on Kobo 2026-09-20 (4th ed. EPUB) with the four Charniga
  compilations; imported via [KOBO-IMPORT.md](KOBO-IMPORT.md), ingested 2026-09-21.

### Sweep 2026-09-20 — added beyond the plan

Open-access research that speaks directly to the taper / block-periodization gaps,
all under the `research` profile in `sources/research/` (gitignored):

| Source | How obtained | Why |
|---|---|---|
| Winwood, Travis, Barnes, Keogh & Pritchard 2026 — *Tapering and Peaking in the Weight Lifting Sports: a systematic review of athletes' self-reported strategies* (Sports Med) | Springer OA PDF | Subsumes the paywalled 2023 JSCR paper that was in "Chasing" — 146 weightlifters, taper length 8.0 ± 4.4 d, linear/step, last heavy session ~5.9 d out |
| Travis et al. 2021 — step vs exponential taper in strength athletes (Front Physiol) | Europe PMC JATS → text | Concrete 6-week peaking block with the week-by-week table |
| Hornsby et al. 2017 — strength/RFD/power in weightlifters across five months (Sports) | Europe PMC | Stone-group block periodization with the actual weightlifting program; its tables sit in `<floats-group>` and were missing until 2026-12-22 |
| Suarez et al. 2019 — phase-specific RFD changes through a block cycle in weightlifters (Sports) | Europe PMC | Same group, second block program with loading percentages |
| Huebner et al. 2022 — how master weightlifters train (IJERPH) | Europe PMC | Frequency / volume / concurrent-training practices by age band |
| Soriano et al. 2019 — weightlifting overhead pressing derivatives review (Sports Med) | Europe PMC | Exercise selection for jerk / overhead work |
| Stavropoulos et al. 2025 — light vs heavy priming the day before competition (JFMK) | Europe PMC | Competition-week prescription |
| Huebner et al. 2019 — performance development youth → senior, age of peak (Front Physiol) | Frontiers PDF | Long-term development context for the `novice` / masters bands |
| Suchomel, Comfort & Stone 2015 — *Weightlifting Pulling Derivatives: rationale for implementation and application* (Sports Med) | Salford repository AM, saved by hand | Pull-variation selection and loading |
| Suchomel et al. 2021 — *Training for Muscular Strength: methods for monitoring and adjusting training intensity* (Sports Med) | ECU repository AM, saved by hand | Autoregulation / RPE / velocity prescriptions |
| Stone et al. 2021 — *Periodization and Block Periodization in Sports: emphasis on strength-power training* (JSCR) | ECU repository AM, saved by hand | The block-periodization argument behind the Hornsby / Suarez programs |
| DeWeese, Hornsby, Stone & Stone 2015 — *The training process: planning for strength–power training in track and field*, Parts 1 + 2 (J Sport Health Sci, OA) | ScienceDirect, saved by hand | The practical Stone-model write-up (phases, emphasis, loading by block) |

Europe PMC full text is fetched with `extractors/jats_extractor.py` (`python -m
extractors.jats_extractor <PMCID> <dest.txt>`): JATS XML → `#` headings, `\n\n`
paragraphs, tab-separated table rows, references dropped; tables and figure captions kept in an
article-level `<floats-group>` follow the body under `## Tables and Figures`. Prefer it to a publisher PDF
whenever a paper has a PMCID — no columns, running heads or hyphenation to undo. The
repositories (ECU, Salford, ScienceDirect, MDPI, Springer) refuse scripted downloads
(403); a paper without a PMCID has to be saved from a browser into `sources/research/`
and ingested with `--type article`.

### Chasing — paywalled, author request the only route

- **Storey & Smith 2012** — Auckland ResearchSpace holds abstract only (Springer
  copyright). ResearchGate or a direct author request.
- ~~**Winwood, Keogh, Travis & Pritchard 2023**~~ — superseded by the 2026 open-access
  systematic review above, which reports the same survey.

### Considered and skipped

- **Chidlovski Lift Up** — history and meet results; almost no prescriptive content.
- **Mash Elite** free hybrid/super-total programs — noisy, weakly structured.
- **Saxon / Sandow** public-domain books — wrong era for this corpus.
- **Catalyst training programs** (`/olympic-weightlifting-training-program/`, 79) —
  now app-only ($39–59); the public page is a blurb. The free daily-workout archive
  is the remaining Catalyst program data if ever wanted, but it is uncurated.
- **Torokhtiy guides** (torokhtiy.com, ~100 weightlifting posts) — SEO copy; the
  "N-day / N-week program" pages describe phases without a program, and shop banners
  leak into the text. Not worth the noise next to Catalyst + JTS.
- **USA Weightlifting / IWF coaching manuals** — only pirated copies circulate.
- **JTS video posts** — 74 of the 98 listed URLs are video landing pages and fall under
  `GENERIC_MIN_WORDS`; 24 articles ingested.

---

## Chunk Sizing Profiles

| Profile | Used for | Chunk size | Overlap |
|---------|----------|-----------:|--------:|
| `theory_heavy` | Zatsiorsky, Drechsler, Starrett | 1100 tokens | 250 |
| `programming` | Everett, Takano, Israetel, Dan John | 900 tokens | 200 |
| `soviet` | Laputin, Medvedev (data-dense, OCR'd) | 700 tokens | 150 |
| `research` | Pritchard thesis + manuscripts (papers: short dense paragraphs, numbers throughout) | 700 tokens | 150 |
| web article | Catalyst, Charniga | 500–1100 (dynamic) | 100–250 |

Sizes are counted with tiktoken `cl100k_base` since 2026-09-15 (RAG-M2). Every
source above was ingested under the earlier words × 1.3 estimate, which
under-counted numeric notation ~5×, so re-ingested sources will report different
chunk counts even before the RAG-H1 page-join effect.

**Always add a new source title to `SOURCE_PROFILE_MAP` in
`oly-ingestion/processors/source_profiles.py` before ingesting it.** Matching is by
substring against the source title; an unrecognised title silently falls back to
the `programming` profile (900 tokens).

This applies to books (`pipeline.py`) only. The web path (`ingest_web.py`) sizes
each article dynamically with `for_web_article(word_count)` and never reads
`SOURCE_PROFILE_MAP`.

---

## Retrieval

Chunks are retrieved by pgvector cosine similarity with
`VECTOR_SEARCH_MIN_SIMILARITY = 0.45` (`shared/constants.py`), filtered in SQL
before `top_k` is applied. The graded, gated retrieval eval is `oly-agent/eval/`
(`build_golden --extend`, then `run_eval` against `baseline.json`); see
[RETRIEVAL_EVAL.md](RETRIEVAL_EVAL.md) and re-run it after any corpus or
retrieval change.
