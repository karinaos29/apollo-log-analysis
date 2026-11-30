"""
Pipeline v4: deterministic draft + constrained model edits.

  descriptive : Python writes the factual text. Optionally (--rewrite-descriptive) the
                model may rewrite it into smoother prose; the rewrite is accepted only if
                every number and quoted title is unchanged (validate_rewrite). With
                Phi-3.5 this never passed (0 of 5), so it is off by default.
  evaluative  : the model writes freely but may use no digits and must cite a
                decision by its exact quoted event title (validate_evaluative).

Each part gets one retry with the specific problems listed; if it still fails,
the deterministic text is used and the log says so (mode "draft"/"template").

Requires Ollama running locally with the model pulled.

Usage:
    python run_hybrid_generation.py path/to/log.json phi3.5 [output_dir] [--seed N] [--rewrite-descriptive]

The default seed (42) writes output_<model>.md; any other seed writes output_<model>_seed<N>.md.
"""
import sys
import time
from pathlib import Path

from context_card import clean_generation, compute_facts
from evidence_labels import LABELS, evidence, players
from report_draft import (build_phrases, draft_descriptive, draft_evaluative, frequency, steady_scores,
                          drop_game_name, repair_evaluative, strengths_and_weak_spots, trim_sentences, validate_evaluative,
                          validate_rewrite)

PLAYER_NOTE = ("This report was generated automatically from your game data. The facts are calculated directly "
               "from the game log; the evaluation is written by an AI model and can contain mistakes.")
from llm_client import DEFAULT_SEED, OPTIONS, RETRY_TEMPLATE, chat, unload

SYSTEM_PROMPT = """You help write the end-of-session report for the APOLLO2028 Business Game, a \
hospital-management simulation. The report has two parts: a DESCRIPTION of what happened and an \
EVALUATION of what it meant. Players are scored on four axes: patient experience, patient health, \
cost reduction and staff wellbeing. Write in plain prose, no bullet points, no headings. Never invent facts."""

TASK_REWRITE = """Below is a factual DRAFT of the descriptive part of the report, written by a program.

DRAFT:
{draft}

Rewrite it as smooth, natural, neutral prose. Rules:
- Keep EVERY number, dollar amount, day and every quoted event title or option name exactly as in the draft, \
character for character.
- Do not add, remove or change any fact. Do not add opinions, praise or criticism, and do not say that one \
thing caused another.
- Write 3-5 sentences (you may merge sentences, but never drop a fact).
Output only the rewritten text."""

TASK_EVALUATIVE = """Write the EVALUATIVE part of the end-of-session report: 3-5 encouraging, constructive \
sentences about what the results mean for the player.

FACTS (all you may rely on):
- Scenario: {scenario}
- {money_line}
- {debt_line}
- Scores are compared from the end of the settling-in period (the first days, when the simulation settles \
whatever the player does) to the end of the game.
- Scores that rose: {rose}
- Scores that fell: {fell}
- Scores that stayed about level: {steady}
- Staff resignations: {resign}
- Decisions the player made (event title -> what the player chose), and what the data shows afterwards:
{decisions}
- Actions the player used most: {actions}
- Strategic actions that were never used (examples): {unused}

Your paragraph must contain:{cite_line}
- {must_mention}.

Rules:
- Write no digits, except inside quoted event or option names. Describe scores by name and direction only.
- Do not say or suggest that a decision changed a score, not even with "may have" or "could have", unless the \
decision list above says a link is allowed for that decision and score. Even then, say only that they happened \
at the same time. Say at most once that decisions are not linked to score changes.
- Praise only scores that rose. Frame a score that fell or an unused action as an opportunity for next time.\
{debt_rule}
- Do not introduce any facts beyond the list above.
- One paragraph; do not mention the name of the game or restate these instructions.
- End with one forward-looking, encouraging sentence.
Output only the evaluation."""


def decision_evidence(f: dict, player: dict) -> dict:
    """Before/after labels for each decision: {day: {"links": {score: "rose"|"fell"}, "text": "..."}}."""
    by_day = {m["day"]: m for m in evidence(player)["moments"] if m["kind"] == "decision"}
    out = {}
    for d in f["decisions"]:
        m = by_day.get(d["day"])
        if not m or "scores" not in m:
            out[d["day"]] = {"links": {}, "text": "it came during the settling-in period, so no link to the scores can be judged"}
            continue
        links = {LABELS[aim]: ("rose" if s["label"].startswith("rose") else "fell")
                 for aim, s in m["scores"].items()
                 if (s["label"].startswith("rose after") or s["label"].startswith("fell after")) and "shared" not in s["label"]}
        if links:
            text = ("a link is allowed only for: " + ", ".join(f"{k} ({v} unusually afterwards, with no other "
                                                                  f"decision at that time)" for k, v in links.items())
                    + "; say only that these happened at the same time")
        else:
            text = "no score change can be tied to it (do not connect it to any score)"
        out[d["day"]] = {"links": links, "text": text}
    return out


def evaluative_prompt(f: dict, p: dict) -> str:
    up, down = strengths_and_weak_spots(f)
    unused_list = " or ".join(p[k] for k in ("UNUSED_1", "UNUSED_2") if k in p)
    money_line = ("The hospital ended with more money than it started with." if f["end_balance"] > f["start_balance"]
                  else "The hospital ended with less money than it started with.")
    if f.get("ended_in_debt"):
        debt_line, debt_rule = ("The hospital went into debt and ended the game in debt.",
                                "\n- Say that the hospital ended the game in debt.")
    elif f.get("debt_periods"):
        debt_line, debt_rule = "The hospital was in debt for part of the game but ended out of debt.", ""
    else:
        debt_line, debt_rule = "The hospital was never in debt.", ""
    ev = f.get("decision_evidence") or {}
    lines = []
    for d in f["decisions"]:
        choice = "chose to take no action" if d["chosen"] == "Take no action" else f'chose "{d["chosen"]}"'
        note = ev.get(d["day"], {}).get("text")
        lines.append(f'  - "{d["title"]}" -> {choice}' + (f". Data: {note}." if note else ""))
    cite_line = ("\n- at least one event title copied exactly in double quotes, for example "
                 f'"{p["DEC1_TITLE"]}";' if "DEC1_TITLE" in p else "")
    if down:
        must_mention = "the name of a score that fell: " + " or ".join(down)
    else:
        must_mention = "an action that was never used, as an idea for next time: " + (unused_list or "none")
    actions = ", ".join(f'{a["name"]} ({frequency(a["count"])})' for a in (f.get("action_counts") or [])[:3]) or "none"
    unused = ", ".join(p[k] for k in ("UNUSED_1", "UNUSED_2") if k in p) or "none"
    return TASK_EVALUATIVE.format(
        scenario=f["scenario"], money_line=money_line, debt_line=debt_line, debt_rule=debt_rule,
        rose=", ".join(up) or "none", fell=", ".join(down) or "none", steady=", ".join(steady_scores(f)) or "none",
        resign="none" if f["resignations"] == 0 else "some", decisions="\n".join(lines) or "  - none",
        actions=actions, unused=unused, cite_line=cite_line, must_mention=must_mention)


def attempt(messages, model, check, kind, fallback_text, mode_fallback, log, post=None, seed=None, repair=None):
    """One call, one targeted retry, then (if given) a small fixed repair of either draft, then the deterministic
    fallback. Returns (text, raw_model_text, mode)."""
    def one(msgs):
        raw, tokens, cut = chat(msgs, model, seed)
        raw, note = clean_generation(raw, cut)
        if post:
            raw, note_post = post(raw)
            note = "; ".join(n for n in (note, note_post) if n) or None
        if note:
            log.append(f"{kind}: {note}")
        if tokens > OPTIONS["num_ctx"] * 0.9:
            log.append(f"WARNING: {kind} prompt used {tokens} of {OPTIONS['num_ctx']} tokens")
        return raw

    raw = one(messages)
    problems = check(raw)
    if not problems:
        log.append(f"{kind}: passed validation first try")
        return raw, raw, "llm"
    log.append(f"{kind}: first draft failed -> " + "; ".join(problems))
    retry = messages + [
        {"role": "assistant", "content": raw},
        {"role": "user", "content": RETRY_TEMPLATE.format(problems="\n".join(f"- {x}" for x in problems), part=kind)},
    ]
    raw2 = one(retry)
    problems2 = check(raw2)
    if not problems2:
        log.append(f"{kind}: rewrite passed validation")
        return raw2, raw2, "llm"
    log.append(f"{kind}: rewrite still failing -> " + "; ".join(problems2))
    if repair:
        for name, draft, probs in (("rewrite", raw2, problems2), ("first draft", raw, problems)):
            fixed, note = repair(draft, probs)
            if fixed and not check(fixed):
                log.append(f"{kind}: {name} repaired ({note}); repaired text passed validation")
                log.append(f"{kind}: repaired text is: {fixed}")
                return fixed, raw2, "llm+fix"
    log.append(f"{kind}: => USING {mode_fallback.upper()} TEXT")
    return fallback_text, raw2, mode_fallback


def _post_evaluative(text: str):
    text, note1 = drop_game_name(text)
    text, note2 = trim_sentences(text, 5)
    return text, "; ".join(n for n in (note1, note2) if n) or None


def run(json_path: str, model: str, output_dir: str = None, rewrite_descriptive: bool = False, seed: int = None):
    seed = DEFAULT_SEED if seed is None else seed
    facts = compute_facts(json_path)
    facts["decision_evidence"] = decision_evidence(facts, players(json_path)[0])
    facts["decision_links"] = {day: e["links"] for day, e in facts["decision_evidence"].items()}
    phrases = build_phrases(facts)
    draft_d = draft_descriptive(phrases, facts)
    log = []

    print(f"=== Model: {model} ===\n")
    t0 = time.time()

    if rewrite_descriptive:
        descriptive, raw_d, mode_d = attempt(
            [{"role": "system", "content": SYSTEM_PROMPT},
             {"role": "user", "content": TASK_REWRITE.format(draft=draft_d)}],
            model, lambda t: validate_rewrite(draft_d, t, facts), "descriptive", draft_d, "draft", log, seed=seed)
    else:
        descriptive, raw_d, mode_d = draft_d, "(not requested: descriptive part is the deterministic draft)", "draft"
        log.append("descriptive: deterministic draft (model rewrite disabled; enable with --rewrite-descriptive)")
    print("--- Descriptive part ---\n" + descriptive + "\n")

    eval_template = draft_evaluative(phrases, facts)
    evaluative, raw_e, mode_e = attempt(
        [{"role": "system", "content": SYSTEM_PROMPT},
         {"role": "user", "content": evaluative_prompt(facts, phrases)}],
        model, lambda t: validate_evaluative(t, facts, phrases), "evaluative", eval_template, "template", log,
        post=lambda t: _post_evaluative(t), seed=seed,
        repair=lambda t, probs: repair_evaluative(t, probs, facts, phrases))
    print("--- Evaluative part ---\n" + evaluative + "\n")

    elapsed = time.time() - t0
    print(f"(total time: {elapsed:.1f}s | descriptive: {mode_d}, evaluative: {mode_e})")
    for line in log:
        print("  " + line)

    out_dir = Path(output_dir) if output_dir else Path(".")
    out_dir.mkdir(parents=True, exist_ok=True)
    # the default seed gives the canonical output file; other seeds are repeat runs
    suffix = "" if seed == DEFAULT_SEED else f"_seed{seed}"
    out_path = out_dir / f"output_{model.replace(':', '_')}{suffix}.md"
    # The scorer reads only the Descriptive/Evaluative sections, so everything else
    # goes first and the Evaluative section stays last.
    out_path.write_text(
        f"# Output — {model} (pipeline v5: deterministic draft + checked model evaluation)\n\n"
        f"*(Generation time: {elapsed:.1f}s | seed: {seed})*\n\n"
        f"*(Source — descriptive: {mode_d}, evaluative: {mode_e})*\n\n"
        f"## Note shown to the player\n{PLAYER_NOTE}\n\n"
        f"## Python draft of the descriptive part\n{draft_d}\n\n"
        f"## Validation log\n" + "\n".join(f"- {l}" for l in log) + "\n\n"
        f"## Raw model output (last attempt)\n### Raw descriptive\n{raw_d}\n\n### Raw evaluative\n{raw_e}\n\n"
        f"## Descriptive part\n{descriptive}\n\n"
        f"## Evaluative part\n{evaluative}\n"
    )
    print(f"Saved to {out_path}")
    unload(model)  # free RAM on 8 GB Mac


if __name__ == "__main__":
    argv = sys.argv[1:]
    seed = None
    if "--seed" in argv:
        i = argv.index("--seed")
        seed = int(argv[i + 1])
        del argv[i:i + 2]
    args = [a for a in argv if not a.startswith("--")]
    if len(args) < 2:
        print("Usage: python run_hybrid_generation.py <log.json> <model_name> [output_dir] [--seed N] [--rewrite-descriptive]")
        sys.exit(1)
    run(args[0], args[1], args[2] if len(args) > 2 else None, "--rewrite-descriptive" in argv, seed)
