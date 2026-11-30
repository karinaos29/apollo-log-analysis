# v5 Comparison: year-long games

**Model:** Phi-3.5-mini only. **Runs:** 9 year-long Stockholm games (364 days) and the 5 short test logs, each with seeds 42, 1 and 2 (42 reports).
**Outputs:** short logs in `experiments/v5/<scenario>/<strategy>/` (seed 42) and `experiments/v5/repeats/` (seeds 1, 2). The Stockholm games are in `experiments/stockholm/v5/team_N/` and `experiments/stockholm/v5/repeats/`.
**Previous round:** [v4](../v4/COMPARISON.md). **Stockholm review:** [REVIEW.md](../stockholm/REVIEW.md).

## 1. What changed from v4

| Problem in v4 on year-long games | Fix in v5 | File |
|---|---|---|
| No warm-up cut, so "patient health rose from 50.0" (a warm-up value) | Trends start after max(7 days, 5% of the game), the platform's rule; the text says so | `context_card.py`, `report_draft.py` |
| Days and daily noise in a 364-day game | Weeks; swings found on weekly averages of full weeks after the warm-up | `context_card.py` |
| A 1.4-point move called "rose" | Moves under 4 points are "stayed about level", in both parts | `report_draft.py` |
| Missing facts | Debt (start, end, days), staff numbers, most-used actions; all decisions listed when there are 4 or fewer | `context_card.py`, `report_draft.py` |
| Digit rule rejected option names such as "Counter-Offer: +10% Pay for All Nurses" | Digits are allowed inside real quoted names | `report_draft.py` |
| The template could suggest "fire nurse" | Fire, decommission, withdraw and enact are never suggested | `report_draft.py` |
| The model linked decisions to score changes freely | Evidence labels per decision. A link is allowed only for an unusual, new, unshared change, and only as "at the same time". Otherwise the check rejects the sentence | `evidence_labels.py`, `run_hybrid_generation.py`, `report_draft.py` |
| Contradictions (a fallen score called "stable"), praise of fallen scores, missing debt | Checks for each | `report_draft.py` |
| Garbled words ("underscs", "wellbe") | Spelling check against the system word list | `report_draft.py` |
| Template fallback for 9 of 9 Stockholm games | The prompt names the exact title and score to mention. When the rewrite fails, a fix-up step drops at most 2 rule-breaking sentences and adds fixed sentences for missing items | `run_hybrid_generation.py`, `report_draft.py` |
| — | A note for the player: the facts come from the log; the evaluation is AI-written and can contain mistakes | `run_hybrid_generation.py` |

## 2. Results

| | v4 as-is (Stockholm) | v5 first try (Stockholm) | **v5 final (Stockholm)** | **v5 final (short logs)** |
|---|---|---|---|---|
| Runs | 9 | 9 | 27 | 15 |
| Model text accepted as is | 0 | 3 | **11** | **7** |
| Model text after the fix-up step | — | — | 16 | 8 |
| Deterministic template | 9 | 6 | **0** | **0** |
| Time per report | ~45 s | ~50 s | ~40 s | ~35 s |

The description is written by Python, so it is identical for every seed and correct by construction. It was read for all 9 Stockholm games. Money, debt, patients, staff, the warm-up lead, weekly swings, all 4 forced decisions and the most-used actions all match the log.

## 3. Hand reading of the evaluations (what is still wrong)

Better than v4 and than the platform's stored feedback:
- Almost every text now says that the decisions are not linked to score changes, instead of inventing causes.
- No text praises a score that fell.
- Every text in a game that ended in debt says so.

What remains, and why the checks miss it:
1. **Implied links through general actions**, e.g. "the staff wellbeing score's stability suggests that these efforts had a positive impact". Actions are not named the way decisions are, so they aren't checked against the evidence.
2. **A new repeated phrase:** "while not directly linked to score changes" appears in most texts. The prompt asks the model to say it at most once, and Phi-3.5 often ignores that.
3. **The fix-up step can make a paragraph read less smoothly.** Examples: a leftover "This balance…" that refers back, or a strength missing because its sentence was dropped (Team 8 seed 42 mentions only the fallen cost score). The fixed sentences ("Looking back at the decision at … is a good starting point…") repeat across reports.
4. **Wrong pairings of option and event** are still possible, e.g. an option attributed to the wrong event. No check compares option–event pairs written in free text.
5. **Run-to-run variation:** the same game gives different texts per seed. All are within the rules, but they emphasise different things.

## 4. How far this is from production

- **The descriptive part is ready** for both short and year-long games.
- **The evaluative part** now produces model text for every run tested, and the checks catch the errors that matter most for players: wrong direction, praise of a fall, missing debt, and unsupported decision → score links. Items 1 and 4 above still need a human eye or a stronger model. The player note covers this risk for now.
- Before deployment:
  - run it on more year-long sessions, especially the "Baseline" and "Daily Grind" scenarios;
  - have the supervisor read a sample of `llm+fix` reports;
  - decide whether `llm+fix` text or the template should be shown when the model fails.
