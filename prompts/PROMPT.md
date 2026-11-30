# Prompt Design

The raw JSON log is first converted to a compact table by
`scripts/legacy/table_converter.py` (format conversion only: no trends, shifts or
correlations are computed). The "find the key shifts and changes" step still
happens **inside the prompt**, as the model's first task, using the model's own
reasoning over the table.
The output then has two distinct parts, matching what the current PDF
already does structurally:

- **Descriptive part** — what happened, factually, from the system's point of
  view (matches `game_story_text`'s role, but should also reference the
  trajectory/events, not just static end totals)
- **Evaluative part** — a higher-level assessment of what it meant, tone
  always encouraging/positive even when results were mixed (matches
  `text_summary`'s role)

This is a 3-turn conversation with the model (same chat session, so later
turns can refer to the earlier analysis).

The prompts below are the version in `scripts/legacy/run_generation.py` (pipeline v2).
The v1 prompts, which received the full raw JSON, are described in
`experiments/v1/`.

---

### Table input

The log is flattened into four blocks (about 2.5–5.7 KB instead of 64–184 KB):

1. **Final outcome summary** — scenario, length, final financial result,
   patients treated (successful/unsuccessful), resignations, final axis scores
2. **Daily metrics table** — one row per day: the four axis scores, finance,
   cumulative patients treated successfully/unsuccessfully, resignations
   (`|`-delimited, finance with thousands separators, human-readable column
   names such as `patient health`)
3. **Event log** — day, event title, the solution the player chose and its
   cost, or "informational" for weekly summaries
4. **Actions taken vs never taken** — strategic actions only (dashboard
   `unlock_*` actions are excluded)

### System prompt

```
You are assisting with the APOLLO2028 Business Game, a hospital-management
simulation. Players are scored on four axes: Patient Experience, Patient
Health, Cost Reduction, and Staff Wellbeing. Simulations can run up to 60
days, and every day matters equally - do not let the most recent days
dominate your analysis; a player's early and mid-game decisions are just
as important as how they finished. After each session, players receive a
report with two parts: a DESCRIPTION of what happened, and an EVALUATION
of what it meant. You will be given the simulation log as a compact table
(a final outcome summary, a daily metrics table, an event log, and an
actions-used summary). Work through this in three steps as instructed,
one at a time.
```

### Turn 1 — Analysis (no output shown to player)

`{early_range}`, `{mid_range}`, `{late_range}` are the run split into thirds
(e.g. Day 0-20, Day 21-40, Day 41-60 for a 60-day run).

```
Here is the simulation log, converted into a compact table:

<TABLE>

TASK 1 - Analyze this log internally before writing anything player-facing.
The daily metrics table covers all {total_days} days of the run, from Day 0
to Day {total_days}. Review the FULL table - early days ({early_range}),
middle days ({mid_range}), and late days ({late_range}) all matter equally.
Do not let the final rows dominate your analysis just because they come
last. Identify:
- the overall trend of each of the four scores (staff wellbeing,
  patient health, patient experience, cost reduction) across the run
- any sharp increases or decreases, and the day they occurred - scan the
  whole table, including {early_range}
- whether any sharp change coincides with an entry in the event log, and if
  so, which event and what choice was made
- any notable absences: actions listed as "never used" in the actions
  summary, especially if a related score was declining
- overall outcome: days completed, patients treated and success rate,
  staff resignations, final financial result

List these findings as short bullet points. Include at least one bullet
about something from {early_range} and one about {mid_range} - not only
the ending.
```

### Turn 2 — Descriptive part

```
TASK 2 - Using only the findings above, write the DESCRIPTIVE part of the
report: 3-5 sentences, factual and neutral in tone, written from the
system's point of view. You must include:
- the starting financial balance (Day 0) and the ending financial balance
- the overall outcome
- at least one specific moment from the first half of the run AND one from
  the second half (a day, an event, or a sharp change) - do not describe only
  the ending
Do not include judgment or evaluation here.
```

### Turn 3 — Evaluative part

```
TASK 3 - Now write the EVALUATIVE part: 3-5 sentences giving a high-level
assessment of what these results mean for the player. Reference at least one
specific, concrete detail from the findings - it does not have to be from the
ending, pick whichever moment is most meaningful. The tone must remain
encouraging and constructive throughout, even where results were weak or
mixed.
```

---

## Pipeline v5 (current): year-long games, warm-up cut, evidence labels

Same split as v4 (Python writes the description, the model writes only the evaluation), changed after
running both pipelines on the 364-day Stockholm workshop games:

- **Warm-up cut.** Score trends start after the first 7 days, or 5% of the game (18 days for a year), the
  platform's own rule. The description says so: "Leaving out the first N days, when the simulation settles
  whatever the player does, …". A score that moved less than 4 points is described as "stayed about level",
  in both the description and the evaluation.
- **Long games** (over 60 days) are described in weeks; swings are found on weekly averages of the full weeks
  after the warm-up, because year-long daily values are noisy.
- **New facts** in the description: debt (when it started, whether the game ended in debt), staff numbers,
  and the three most-used actions. All forced decisions are listed when there are at most four.
- **Evaluation prompt** (`TASK_EVALUATIVE` in `scripts/run_hybrid_generation.py`): the digit-free fact list
  now says which scores rose, fell or stayed level after the warm-up, whether the hospital was in debt, the
  most-used actions, and for each decision what the data shows afterwards (from `evidence_labels.py`):
  either "no score change can be tied to it" or the score changes a link is allowed for. Rules given to the
  model:
  - no digits except inside quoted event or option names;
  - cite at least one decision by its exact title;
  - do not say or suggest that a decision changed a score, not even with "may have", unless the decision
    list allows it, and then only as "happened at the same time";
  - praise only scores that rose;
  - say that the hospital ended in debt when it did;
  - one paragraph, end with a forward-looking sentence.

  The two required items are spelled out for the specific game under "Your paragraph must contain:", e.g.
  `at least one event title copied exactly in double quotes, for example "Nurses Hand In Their Notice"` and
  `the name of a score that fell: patient health or patient experience`. Phi-3.5 often skipped them when
  they were only stated as general rules.
- **Checks** (`validate_evaluative` in `scripts/report_draft.py`) enforce the same rules, plus:
  - a sentence that names a decision (in quotes, or paraphrased with most of the words of its option or title)
    may not put a score next to a movement word ("coincided with a decrease in patient experience") unless the
    evidence allows that link; a sentence that *denies* a link ("did not directly influence the scores") is fine;
  - a sentence that names no decision may not state a cause without hedging ("led to", "a direct reflection of",
    "leading to", …);
  - a score that fell may not be called stable, steady or unchanged, and a score that rose may not be said to fall;
  - a spelling check against the system word list (`/usr/share/dict/words`), which catches Phi-3.5's garbled
    words such as "underscs" and "wellbe".
  "In the APOLLO2028 Business Game, …" openers are removed before checking.
- **When a check fails:** one rewrite. If it still fails, `repair_evaluative` tries to keep the model's text:
  it drops the sentences that break a rule (and a following sentence that refers back to them, such as
  "Despite these obstacles …"), then adds one fixed, digit-free sentence for each required item that is still
  missing (a fallen score, the debt, a decision title). At least two model sentences must remain and at most
  two may be dropped; a leftover "Additionally," at the start is removed. The output
  file marks this as `llm+fix` and logs the repaired text. Only if that fails is the deterministic template
  used (it never suggests firing, decommissioning or policy switches, and it mentions debt).
- **Player note** in every report: the facts come from the log, the evaluation is AI-written and can
  contain mistakes.

---

## Pipeline v4 (previous): deterministic facts + constrained model text

Placeholder prompting and model rewriting of the factual text both failed with Phi-3.5
(see `experiments/v4/COMPARISON.md`), so the roles are split:

- **Descriptive part:** written by Python (`scripts/report_draft.py`) from the computed
  facts, so every number, day and title is exact. The prompt `TASK_REWRITE` in
  `scripts/run_hybrid_generation.py` (rewrite the draft as smooth prose, keep every number and
  quoted title character for character, add nothing) is only used with `--rewrite-descriptive`.
- **Evaluative part (model):** a fresh single-turn prompt with a digit-free fact list (scores that
  rose/fell, resignations, decisions as "event title -> choice", unused actions). Rules given to
  the model: write no digits; cite at least one decision by its exact event title in double quotes;
  mention a score that fell or an unused action as an opportunity; suggest effects of decisions only
  with hedged wording ("may have", "could", "might"); one paragraph; do not mention the game name;
  end with a forward-looking, encouraging sentence.
- **Acceptance:** the evaluation is checked (no digits, quoted names exact, a decision cited,
  hedged causality, 3-5 sentences; longer text is trimmed keeping the closing sentence). One rewrite
  request lists the problems; if it still fails, a deterministic encouraging template is used.

---

## Pipeline v3 (previous): context card

`scripts/context_card.py` computes a fact card from the log (balances, patients,
per-score change with lowest/highest day, notable swings, every player decision
with its event title, chosen option, cost and the score change over the next week,
strategic actions used/never used). The model no longer analyses the log: the
chain is two turns, and each output is validated against the card (one rewrite
if it fails). The prompts live in `scripts/legacy/run_card_generation.py`; their content:

- **System prompt:** write the end-of-session report from a FACT CARD; use only
  card facts, copy figures exactly, keep each decision on its own day, say that
  score changes after a decision happened *afterwards* (never that it caused them),
  plain prose.
- **Turn 1 (descriptive):** 3-5 neutral sentences containing the exact starting and
  ending balance, patients treated, all four scores with direction, and at least
  two decisions by exact event title and day; no praise/criticism words; description
  only. A one-shot style example from a different, made-up session is included.
- **Turn 2 (evaluative):** 3-5 encouraging sentences referring to at least one
  decision by event title and day, plus one score that fell or one unused strategic
  action; no new facts; weaknesses framed as opportunities.
- **Rewrite request (only when validation fails):** lists the specific problems and
  asks for the whole part to be rewritten.

Decoding: temperature 0.3, top_p 0.9, seed 42, num_ctx 4096, num_predict 600.
Results and known defects: `experiments/v3/COMPARISON.md`.

---

## Open questions

- Whether the model reliably keeps Task 2 purely descriptive vs. sneaking in
  judgment (a common failure mode) — in v2 it still leaks evaluation
- Whether the model carries mandatory facts (financial balances, all four
  axes) into the report on 60-day logs — in v2 it did not; in v3 it does, but it
  can still attach numbers to the wrong score (see `experiments/v3/COMPARISON.md`)
- Whether it's better to run Tasks 1–3 as one multi-turn chat (context
  carries over) or as separate calls where you manually paste Task 1's
  output into Task 3's prompt — multi-turn is simpler to start with
- Whether the numbers should be filled in by code (placeholders or fixed
  sentences) instead of written by the model
- French output: once the English version works, test asking for both
  languages in one pass vs. a separate translation call
