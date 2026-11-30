"""
Pipeline helpers: deterministic description + strict checks on the model's evaluation.

Python writes the descriptive part straight from the session facts, so every
number, day and title is correct by construction. Since v5 the facts leave out
the warm-up (the first days, when the simulation settles whatever the player
does), long games are described in weeks, and debt and the most-used actions
are reported.

The model writes only the evaluative part, and it is accepted only if:
  * it contains no digits outside quoted event or option names,
  * every quoted name is a real event, option or action,
  * a decision is connected to a score change only where the before/after
    evidence labels (evidence_labels.py) allow it, and then only as timing,
  * it praises no score that fell and mentions debt when the game ended in debt.
Otherwise a deterministic template is used.

A first attempt at v4 asked the model to write around {PLACEHOLDERS}; Phi-3.5
could not hold that format (see experiments/v4/COMPARISON.md), hence this design.
"""
from difflib import SequenceMatcher
from pathlib import Path
import re
import zlib

from context_card import (AXES, CAUSAL_PHRASES, _money, _sentences, _signed_money, validate_part, week)

MAX_DECISIONS = 6
DECISIONS_LISTED_IN_FULL = 4   # up to this many decisions are all listed; more: the 3 with most impact
TOP_ACTIONS = 3
STEADY_POINTS = 4.0   # a score that moved less than this is "about level": neither a strength nor a weak spot
                      # (the platform's scale calls such changes "barely" or "very slightly")
# Unused actions worth suggesting first (staff-support actions), in order of preference.
SUGGESTION_ORDER = ["wellness program", "counseling services", "peer support", "burnout training",
                    "protected admin time", "hire nurse", "hire doctor"]
# Never offered as a "useful next step": cutting staff or capacity, or switching policies on/off.
NEVER_SUGGEST_PREFIXES = ("fire ", "decommission ", "withdraw ", "enact ")
TOKEN_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
QUOTE_RE = re.compile(r'"([^"]+)"')
HEDGES = ("may ", "might", "could", "possibly", "perhaps", "potentially", "likely", "seems", "appears", "suggests", "hint")
# Words that claim a decision changed something (hedged or not). A sentence naming a decision may use
# them only when the evidence labels allow a link for that decision.
EFFECT_WORDS = ("may have", "might have", "could have", "likely", "impacted", "affected", "influenced", "contributed",
                "helped", "led to", "resulted", "due to", "because", "boosted", "stabilized", "prevented", "worsened",
                "strengthened", "undermined", "hurt", "paid off", "played a role", "caused", "triggered", "thanks to",
                "reflection of", "result of", "driven by", "leading to")
# Words that only describe a score's movement; they count as a link only next to a score name
# ("coincided with a decrease in patient experience"), not in "an area ripe for improvement".
SCORE_MOVE = r"(?:improv|declin|fell|rose|drop|increas|decreas|coincid|enhanc|lower|higher|boost)"
# A sentence that says a decision did NOT change the scores ("did not yield a direct impact on patient health")
# agrees with the evidence, so it is not treated as a link, unless it also uses a word that claims an effect.
NO_LINK_RE = re.compile(r"\b(?:did not|didn't|does not|do not|not|no|without)\s+(?:\w+\s+){0,3}?"
                        r"(?:direct(?:ly)?\s+|clear(?:ly)?\s+|measurabl[ey]\s+)?"
                        r"(?:impact|effect|affect|influenc|alter|correlat|link|connect|translat|yield|chang|show|tied|reflect)")
CLAIMED_EFFECT = ("may have", "might have", "could have", "likely", "contributed", "helped", "led to", "resulted",
                  "due to", "because", "boosted", "thanks to", "caused", "triggered", "paid off", "played a role",
                  "supported", "stabilized", "prevented", "reflection of", "result of", "driven by", "leading to")
MORE_CAUSES = ("affected", "influenced", "reflection of", "result of", "driven by", "stemmed from", "attributable",
               "owing to", "leading to")
# How a sentence can state that a score went down, or that it did not move.
FALL_STATE = r"(?:fell|fall|declin|decreas|drop|lower|downturn|worse|weak|setback)"
LEVEL_STATE = r"(?:static|unchanged|steady|stable|stability|steadiness|constant|maintained|held|consistent)"
OPPORTUNITY = r"(?:opportunit|room to|room for|area|improve|enhance|growth|refine|next time|future)"
PRAISE_WORDS = ("strength", "good work", "well done", "excellent", "commendable", "impressive", "success")
CONTRAST_WORDS = ("but", "however", "while", "although", "though", "despite", "yet", "fell", "declin", "dropped",
                  "lower", "decreas", "opportunit", "room to")


# ------------------------------------------------------------------ time words

def when(f: dict, day: int) -> str:
    return f"week {week(day)}" if f.get("long_game") else f"Day {day}"


def span(f: dict, a: int, b: int) -> str:
    if f.get("long_game"):
        wa, wb = week(a), week(b)
        return f"in week {wa}" if wa == wb else f"between week {wa} and week {wb}"
    return f"between Day {a} and Day {b}"


def on_when(f: dict, day: int) -> str:
    """'in week 7' / 'on Day 15'."""
    return f"in {when(f, day)}" if f.get("long_game") else f"on {when(f, day)}"


def times(n: int) -> str:
    return "once" if n == 1 else "twice" if n == 2 else f"{n} times"


def _article(number: int) -> str:
    return "an" if str(number).startswith(("8", "11", "18")) else "a"


def frequency(n: int) -> str:
    return "once" if n <= 1 else "a few times" if n <= 3 else "several times" if n <= 7 else "repeatedly"


# ------------------------------------------------------------------ phrases

def _score_phrase(a: dict) -> str:
    delta = a["end"] - a["start"]
    if abs(delta) < 0.05:
        return f"{a['label']} stayed at {a['start']:.1f}"
    verb = "rose" if delta > 0 else "fell"
    return f"{a['label']} {verb} from {a['start']:.1f} to {a['end']:.1f}"


def _decision_phrase(f: dict, d: dict) -> str:
    if d["chosen"] == "Take no action":
        choice = "the player took no action"
    else:
        cost = f" (cost {_money(d['cost'])})" if d["cost"] else ""
        choice = f'the player chose "{d["chosen"]}"{cost}'
    return f'{on_when(f, d["day"])}, at the event "{d["title"]}", {choice}'


def suggestable_unused(f: dict) -> list:
    unused = [a for a in f["actions_unused"] if not a.startswith(NEVER_SUGGEST_PREFIXES)]
    return [a for a in SUGGESTION_ORDER if a in unused] + [a for a in unused if a not in SUGGESTION_ORDER]


def build_phrases(f: dict) -> dict:
    """Ordered dict: name -> ready-made, fully factual phrase."""
    s = {}
    s["MONEY"] = (f"the hospital started with {_money(f['start_balance'])} and ended with "
                  f"{_money(f['end_balance'])} ({_signed_money(f['end_balance'] - f['start_balance'])})")
    s["PATIENTS"] = f"{f['treated']:,} patients were treated, {f['ok']:,} of them successfully ({f['success_pct']}%)"
    r = f["resignations"]
    s["RESIGNATIONS"] = "no staff members resigned" if r == 0 else f"{r} staff member{'s' if r != 1 else ''} resigned"
    for key, _ in AXES:
        s["SCORE_" + key.upper()] = _score_phrase(f["axes"][key])
    for i, e in enumerate(f["episodes"], 1):
        word = "rose" if e["to"] > e["from"] else "fell"
        avg = "weekly average " if e.get("weekly") else ""
        s[f"SWING{i}"] = f"{avg}{e['axis']} {word} from {e['from']:.1f} to {e['to']:.1f} {span(f, e['start_day'], e['end_day'])}"
    ranked_decs = sorted(f["decisions"], key=lambda d: -d.get("impact_score", 0))
    top_decs = sorted(ranked_decs[:MAX_DECISIONS], key=lambda d: d["day"])
    for i, d in enumerate(top_decs, 1):
        s[f"DEC{i}"] = _decision_phrase(f, d)
        s[f"DEC{i}_REF"] = f'the {when(f, d["day"])} decision at "{d["title"]}"'
        s[f"DEC{i}_TITLE"] = d["title"]
    for i, a in enumerate(suggestable_unused(f)[:2], 1):
        s[f"UNUSED_{i}"] = a
    return s


def strengths_and_weak_spots(f: dict):
    """Scores that rose / fell clearly (by STEADY_POINTS or more) after the warm-up."""
    up = [f["axes"][k]["label"] for k, _ in AXES if f["axes"][k]["end"] - f["axes"][k]["start"] >= STEADY_POINTS]
    down = [f["axes"][k]["label"] for k, _ in AXES if f["axes"][k]["end"] - f["axes"][k]["start"] <= -STEADY_POINTS]
    return up, down


def steady_scores(f: dict) -> list:
    up, down = strengths_and_weak_spots(f)
    return [label for _, label in AXES if label not in up and label not in down]


def _capitalize_sentences(text: str) -> str:
    def up(m):
        return m.group(1) + m.group(2).upper()
    text = re.sub(r"(^\s*)([a-z])", up, text)
    return re.sub(r"([.!?]\s+)([a-z])", up, text)


def fill(text: str, phrases: dict) -> str:
    return _capitalize_sentences(TOKEN_RE.sub(lambda m: phrases.get(m.group(1).upper(), m.group(0)), text))


def _join_and(items: list) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


# ------------------------------------------------------------------- drafts

def _style_index(f: dict, n: int) -> int:
    """Pick a phrasing variant from the session itself, so the same log always gives the same text.

    (Python's built-in hash() of a string changes between runs, so it is not used here.)
    """
    key = f"{f.get('scenario', '')}|{f.get('start_balance', 0):.0f}|{f.get('end_balance', 0):.0f}|{f.get('last_day', 0)}"
    return zlib.crc32(key.encode("utf-8")) % n


def _debt_sentence(f: dict) -> str:
    periods = f.get("debt_periods") or []
    if not periods:
        return ""
    total = f.get("days_in_debt") or sum(b - a + 1 for a, b in periods)
    first = when(f, periods[0][0])
    if f.get("ended_in_debt"):
        return f"It went into debt in {first} and ended the game in debt, after {total} days in debt in total."
    return f"It was in debt for {total} days in total, starting in {first}, and ended the game out of debt."


def _actions_sentence(f: dict) -> str:
    counts = f.get("action_counts") or []
    if not counts:
        return "No actions were bought during the session."
    items = []
    for a in counts[:TOP_ACTIONS]:
        n = times(a["count"])
        if a["first_day"] is None:
            items.append(f"{a['name']} ({n})")
        elif a["first_day"] == a["last_day"] or (f.get("long_game") and week(a["first_day"]) == week(a["last_day"])):
            items.append(f"{a['name']} ({n}, {on_when(f, a['first_day'])})")
        else:
            items.append(f"{a['name']} ({n}, {span(f, a['first_day'], a['last_day'])})")
    if len(counts) == 1:
        return f"The only action bought was {items[0]}."
    return f"The most-used actions were {_join_and(items)}."


def draft_descriptive(p: dict, f: dict, style_idx: int = None) -> str:
    """Neutral, factual description, phrased in one of three variants.

    Wording rule: report what happened, never how good it was (no "positive",
    "pivotal", "achieving", "held to"), and no time words the facts do not support.
    Score trends start after the warm-up, and the text says so.
    """
    if style_idx is None:
        style_idx = _style_index(f, 3)
    pick = lambda opts: opts[style_idx % len(opts)]
    length = f"{week(f['last_day'])}-week" if f.get("long_game") else f"{f['last_day']}-day"

    start, end = f["start_balance"], f["end_balance"]
    money = f"{_money(start)} to {_money(end)} ({_signed_money(end - start)})"
    parts = [pick([
        f"Over the {length} session, the hospital's balance went from {money}.",
        f"The hospital's balance moved from {money} during the {length} simulation.",
        f"Across the {length} run, the hospital's funds changed from {money}.",
    ]), _debt_sentence(f)]

    r = f["resignations"]
    res = ("no staff members resigned" if r == 0 else
           "1 staff member resigned" if r == 1 else f"{r} staff members resigned")
    staff = (f", and staff numbers went from {f['staff_start']} to {f['staff_end']}"
             if f.get("staff_start") is not None and f.get("staff_end") is not None and f["staff_start"] != f["staff_end"] else "")
    pct = f"{f['success_pct']}%" if f.get("success_pct") is not None else "an unknown share"
    parts.append(pick([
        f"In total, {f['treated']:,} patients were treated, {f['ok']:,} of them successfully ({pct}); {res}{staff}.",
        f"Of the {f['treated']:,} patients treated, {f['ok']:,} were treated successfully ({pct}); {res}{staff}.",
        f"The hospital treated {f['treated']:,} patients with a success rate of {pct} ({f['ok']:,} successful); {res}{staff}.",
    ]))

    rose, fell, flat = [], [], []
    for k, label in AXES:
        a = f["axes"][k]
        d = a["end"] - a["start"]
        if abs(d) < STEADY_POINTS:   # same rule as the evaluation: a small move is not called a rise or a fall
            flat.append(f"{label} ({a['start']:.1f} to {a['end']:.1f})")
        elif d > 0:
            rose.append(f"{label} rose from {a['start']:.1f} to {a['end']:.1f}")
        else:
            fell.append(f"{label} fell from {a['start']:.1f} to {a['end']:.1f}")
    w = f.get("warmup_days") or 0
    lead = pick([
        f"Leaving out the first {w} days, when the simulation settles whatever the player does, ",
        f"After {_article(w)} {w}-day settling-in period that the player cannot influence, ",
        f"Measured from the end of the {w}-day settling-in period, ",
    ]) if w else ""
    main = f"{_join_and(rose)}, while {_join_and(fell)}" if rose and fell else _join_and(rose or fell)
    level = f"{_join_and(flat)} stayed about level" if flat else ""
    s3 = lead + "; ".join(x for x in (main, level) if x) + "."
    parts.append(_capitalize_sentences(s3))

    swings = []
    for e in f["episodes"][:2]:
        noun = "rise" if e["to"] > e["from"] else "fall"
        avg = "weekly average " if e.get("weekly") else ""
        swings.append(f"a {noun} in {avg}{e['axis']} from {e['from']:.1f} to {e['to']:.1f} {span(f, e['start_day'], e['end_day'])}")
    if swings:
        parts.append(pick([
            f"The largest score swings were {_join_and(swings)}.",
            f"Notable score swings included {_join_and(swings)}.",
            f"Among the largest score movements were {_join_and(swings)}.",
        ]))

    # all decisions when there are only a few; otherwise the 3 with the most impact (cost, action taken,
    # size of the following week's score change), listed in time order
    decisions = f["decisions"]
    if len(decisions) > DECISIONS_LISTED_IN_FULL:
        decisions = sorted(sorted(decisions, key=lambda d: -d.get("impact_score", 0))[:3], key=lambda d: d["day"])
    decs = [_decision_phrase(f, d) for d in decisions]
    if decs:
        parts.append(pick([
            "Key decisions were: " + "; ".join(decs) + ".",
            "The player's decisions included: " + "; ".join(decs) + ".",
            "Decisions at key events included: " + "; ".join(decs) + ".",
        ]))
    parts.append(_actions_sentence(f))
    return " ".join(x for x in parts if x)


def draft_evaluative(p: dict, f: dict) -> str:
    """Encouraging evaluation built only from computed phrases (fallback for the model's text)."""
    up, down = strengths_and_weak_spots(f)
    ups = ["{SCORE_%s}" % k.upper() for k, _ in AXES if f["axes"][k]["label"] in up]
    downs = ["{SCORE_%s}" % k.upper() for k, _ in AXES if f["axes"][k]["label"] in down]
    parts = []
    if ups:
        parts.append(f"A clear strength of this run is that, after the settling-in period, {_join_and(ups)}.")
    if downs:
        parts.append(f"The best opportunity for next time is that {_join_and(downs)}, which leaves room to improve.")
    if f.get("ended_in_debt"):
        parts.append("The hospital ended the game in debt, so keeping spending under control is an important goal for next time.")
    if "UNUSED_1" in p:
        # unused-action names are raw labels ("wellness program", "hire nurse"), so quote them instead of
        # building a sentence that needs articles and verb agreement
        names = _join_and(['"' + p[k] + '"' for k in ("UNUSED_1", "UNUSED_2") if k in p])
        parts.append(f"Options that were not used in this run, such as {names}, could be useful next steps.")
    if "DEC1_REF" in p and len(parts) < 4:
        parts.append("Looking back at {DEC1_REF} is a good starting point for planning a different approach.")
    parts.append("With these insights, the next session is a good chance to build on what worked.")
    return fill(" ".join(parts), p)


# -------------------------------------------------------------- acceptance

def _numbers(text: str) -> set:
    text = re.sub(r"APOLLO\s?2028", "APOLLO", text, flags=re.IGNORECASE)  # the game's name is not a fact
    return {re.sub(r"\D", "", m) for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


GAME_NAME_OPENER = re.compile(r"^(?:In|Within|During|Throughout|During the course of|In the context of)\s+the\s+"
                              r"APOLLO\s?2028(?:\s+Business\s+Game)?\s*,\s*")
GAME_NAME_INSIDE = re.compile(r"\s+(?:of|in|within|throughout)\s+the\s+APOLLO\s?2028(?:\s+Business\s+Game)?")


def drop_game_name(text: str):
    """The prompt asks the model not to name the game; remove the common "In the APOLLO2028 Business Game, ..."
    phrasing instead of rejecting the text for it. Returns (text, note_or_None)."""
    out = []
    for sent in _sentences(text):
        new = GAME_NAME_OPENER.sub("", sent)
        new = GAME_NAME_INSIDE.sub("", new)
        out.append(new[:1].upper() + new[1:] if new else new)
    cleaned = " ".join(out)
    return (cleaned, "removed the game's name") if cleaned != " ".join(_sentences(text)) else (text, None)


def trim_sentences(text: str, max_n: int = 5):
    """Shorten to max_n sentences, keeping the first max_n-1 and the closing one. Returns (text, note_or_None)."""
    sents = _sentences(text)
    if len(sents) <= max_n:
        return text, None
    return " ".join(sents[:max_n - 1] + [sents[-1]]), f"trimmed from {len(sents)} to {max_n} sentences (kept the closing sentence)"


def _quotes(text: str) -> set:
    return set(QUOTE_RE.findall(text.replace("“", '"').replace("”", '"')))


def validate_rewrite(draft: str, text: str, facts: dict) -> list:
    """The rewrite may change the wording but not the facts."""
    problems = []
    want, got = _numbers(draft), _numbers(text)
    got_extra = {n for n in got - want if n != str(facts["last_day"])}
    if want - got:
        problems.append("keep every number from the draft exactly; missing: " + ", ".join(sorted(want - got)[:5]))
    if got_extra:
        problems.append("remove numbers that are not in the draft: " + ", ".join(sorted(got_extra)[:5]))
    qw, qg = _quotes(draft), _quotes(text)
    if qw - qg:
        problems.append('keep every quoted title/option exactly as in the draft; missing: ' + "; ".join(sorted(qw - qg)[:3]))
    if qg - qw:
        problems.append("do not add or change quoted titles: " + "; ".join(sorted(qg - qw)[:3]))
    # neutrality, wrong-day, sentence count and score/balance coverage reuse the v3 checks
    for p in validate_part(facts, draft, text, "descriptive"):
        duplicate = "not on the fact card" in p or p.startswith("name at least")
        if p not in problems and not duplicate:
            problems.append(p)
    return problems


def _clean_quote(q: str) -> str:
    return re.sub(r"^[\s\"'.,:;!?-]+|[\s\"'.,:;!?-]+$", "", q)


def _normalize(s: str) -> str:
    return re.sub(r"[^\w\s]", "", s.lower()).strip()


def _matches(q_str: str, target_pool) -> bool:
    nq = _normalize(q_str)
    if not nq:
        return False
    for target in target_pool:
        nt = _normalize(target)
        if nq == nt:
            return True
        # partial or near matches only for specific quotes: a single generic word such as
        # "Strategic" must not count as naming a decision
        if len(nq) < 12 or len(nq.split()) < 2:
            continue
        if nq in nt or nt in nq:
            return True
        if SequenceMatcher(None, nq, nt).ratio() >= 0.82:
            return True
    return False


def decision_names(d: dict) -> set:
    """Names that identify one decision: its event title, the title's 2+-word parts, and the chosen option."""
    names = {d["title"], d["chosen"]}
    for part in re.split(r":|—| - ", d["title"]):
        if len(part.strip().split()) >= 2:
            names.add(part.strip())
    return names


# Phi-3.5 sometimes emits a garbled word ("underscs", "achsement"). Words of five or more letters are checked
# against the system word list (/usr/share/dict/words, present on macOS and most Linux installs); the check is
# skipped when no word list is available.
WORD_LIST = Path("/usr/share/dict/words")
EXTRA_WORDS = {"wellbeing", "proactive", "workforce", "sustainability", "midpoint", "interconnectedness",
               "prioritizing", "prioritize", "prioritise", "healthcare", "onboarding", "upskilling", "decommissioning",
               "decommissioned", "teamwork", "skillset", "gameplay", "mindset", "underscores", "underscored", "underscoring"}
SUFFIXES = ("", "s", "es", "ed", "d", "ing", "ly", "er", "ers", "est", "ness", "ment", "ments", "al", "ity",
            "ive", "ion", "ions", "ful")
# /usr/share/dict/words has base forms only, so common irregular forms are listed here
IRREGULAR_FORMS = set("""began begun brought built bought caught chose chosen dealt drew drawn drove driven fought
found forgot forgotten froze gave given grew grown held kept knew known laid led left lent lost made meant met
paid ran rose risen sought sold sent shown shook shot spent spoke spoken stood stole struck swore taken taught
thought threw thrown took understood undertook went wore worn won written wrote empathetic""".split())
_WORDS = None


def _known_words() -> set:
    global _WORDS
    if _WORDS is None:
        _WORDS = ({w.strip().lower() for w in WORD_LIST.read_text(errors="ignore").split()}
                  if WORD_LIST.exists() else set())
    return _WORDS


def garbled_words(text: str, facts: dict) -> list:
    words = _known_words()
    if not words:
        return []
    vocab = EXTRA_WORDS | IRREGULAR_FORMS
    for d in facts.get("decisions", []):
        vocab |= set(re.findall(r"[a-z]+", " ".join([d["title"], d["chosen"], *d["not_chosen"]]).lower()))
    for a in facts.get("actions_used", []) + facts.get("actions_unused", []):
        vocab |= set(re.findall(r"[a-z]+", a.lower()))
    vocab |= set(re.findall(r"[a-z]+", str(facts.get("scenario", "")).lower()))

    def known(w):
        if w in vocab:
            return True
        for suf in SUFFIXES:
            if suf and not w.endswith(suf):
                continue
            stem = w[:len(w) - len(suf)] if suf else w
            if {stem, stem + "e", stem[:-1] + "y" if stem.endswith("i") else stem} & words:
                return True
            if len(stem) > 2 and stem[-1] == stem[-2] and stem[:-1] in words:  # planned -> plan
                return True
        return False

    return sorted({w for w in re.findall(r"[a-z]+", text.lower()) if len(w) >= 5 and not known(w)})


def _near(sentence: str, label: str, state: str, words: int = 5) -> bool:
    """True if a state word (regex) is within `words` words of the score name, with no other score name between."""
    others = [l for _, l in AXES if l != label]
    for m in re.finditer(re.escape(label), sentence):
        before = sentence[:m.start()].split()[-words:]
        after = sentence[m.end():].split()[:words]
        for side, seq in (("before", before), ("after", after)):
            text = " ".join(seq)
            hit = re.search(state, text)
            if not hit:
                continue
            between = text[hit.end():] if side == "before" else text[:hit.start()]
            if not any(o in between for o in others):
                return True
    return False


STOP = {"with", "from", "that", "this", "only", "their", "your", "into", "over", "for", "the", "and", "all", "take",
        "action", "event", "decision", "choice", "chose", "level", "levels"}


def _content_stems(text: str) -> set:
    return {w[:5] for w in re.findall(r"[a-z]+", text.lower()) if len(w) >= 4 and w not in STOP}


def _paraphrased(sentence: str, d: dict) -> bool:
    """A decision is named without quotes when most content words of its chosen option (or its title) appear,
    e.g. "purchasing vaccines for high-risk staff" for "Purchase Vaccines for High-Risk Staff Only"."""
    have = _content_stems(sentence)
    for name in (d["chosen"], d["title"]):
        want = _content_stems(name)
        if len(want) >= 3 and len(want & have) >= max(3, round(0.6 * len(want))):
            return True
    return False


def validate_evaluative(text: str, facts: dict, phrases: dict, whole_text: bool = True) -> list:
    """Checks on the model's evaluation. facts["decision_links"] (from run_hybrid_generation) maps a
    decision's day to the scores it may be linked to, e.g. {43: {"patient experience": "fell"}}."""
    problems = []
    low = text.lower()

    all_valid_targets = set()
    for d in facts["decisions"]:
        all_valid_targets |= decision_names(d) | set(d["not_chosen"])
    for a in facts.get("actions_used", []) + facts.get("actions_unused", []):
        all_valid_targets.add(a)
    for k in ("UNUSED_1", "UNUSED_2"):
        if k in phrases:
            all_valid_targets.add(phrases[k])

    raw_quotes = _quotes(text)
    recognized_raw = {q for q in raw_quotes if _clean_quote(q) and _matches(_clean_quote(q), all_valid_targets)}
    bad = sorted(_clean_quote(q) for q in raw_quotes if _clean_quote(q) and q not in recognized_raw)
    if bad:
        problems.append("these quoted names are not recognized event titles or options: " + "; ".join(bad[:3]))

    # digits are allowed only inside real quoted names ("Counter-Offer: +10% Pay for All Nurses")
    unquoted = text
    for q in recognized_raw:
        unquoted = unquoted.replace(f'"{q}"', '""')
    digits = re.findall(r"\d+", re.sub(r"APOLLO\s?2028", "APOLLO", unquoted, flags=re.IGNORECASE))
    if digits:
        problems.append("write no digits outside quoted event or option names (found: " + ", ".join(digits[:4])
                        + "); refer to scores by name and direction")

    if facts["decisions"]:
        if not any(_matches(_clean_quote(q), set().union(*(decision_names(d) for d in facts["decisions"])))
                   for q in recognized_raw):
            problems.append("cite at least one decision by copying its event title (or chosen option) in double quotes")

    up, down = strengths_and_weak_spots(facts)
    unused = [phrases[k].lower() for k in ("UNUSED_1", "UNUSED_2") if k in phrases]
    fall_named = any(_near(sl, w, f"(?:{FALL_STATE}|{OPPORTUNITY})", 8)
                     for sl in (x.lower() for x in _sentences(text)) for w in down)
    if not (fall_named or any(u in low for u in unused)):
        problems.append("mention a score that fell (say that it fell) or an action that was never used")
    if facts.get("ended_in_debt") and "debt" not in low:
        problems.append("say that the hospital ended the game in debt")

    links = facts.get("decision_links") or {}
    for sent in _sentences(text):
        sl_full = sent.lower().replace("“", '"').replace("”", '"')
        quoted = [_clean_quote(q) for q in QUOTE_RE.findall(sl_full)]
        named = [d for d in facts["decisions"]
                 if any(_matches(q, {n.lower() for n in decision_names(d)}) for q in quoted)
                 or _paraphrased(QUOTE_RE.sub("", sl_full), d)]
        sl = QUOTE_RE.sub('""', sl_full)      # words inside quoted names ("Decline - Hope ...") are not claims
        moved = [label for _, label in AXES if _near(sl, label, SCORE_MOVE, 6)]
        effect = [w for w in EFFECT_WORDS if re.search(rf"\b{re.escape(w)}", sl)] + (["score movement"] if moved else [])
        denies_link = bool(NO_LINK_RE.search(sl)) and not any(w in sl for w in CLAIMED_EFFECT)
        if named and effect and not denies_link:
            for d in named:
                allowed = links.get(d["day"], {})
                scores_named = moved or [label for _, label in AXES if label in sl]
                if not allowed:
                    problems.append(f'do not connect "{d["title"]}" to changes in the scores (wording such as '
                                    f'{", ".join(effect[:2])}): the data shows no change that can be tied to it')
                elif any(s not in allowed for s in scores_named):
                    problems.append(f'"{d["title"]}" may only be mentioned together with '
                                    + ", ".join(f"{s} ({v})" for s, v in allowed.items()))
        elif not named:
            hit = [w for w in CAUSAL_PHRASES + MORE_CAUSES if w in sl]
            if hit and not any(h in sl for h in HEDGES):
                problems.append("do not state causes as facts: " + ", ".join(hit[:2]))
        for label in down:
            if _near(sl, label, LEVEL_STATE):
                problems.append(f"{label} fell after the settling-in period; do not call it level or stable")
        for label in up:
            if _near(sl, label, FALL_STATE):
                problems.append(f"{label} rose after the settling-in period; do not say it fell")
        if any(p in sl for p in PRAISE_WORDS) and not any(c in sl for c in CONTRAST_WORDS):
            praised = [s for s in down if s in sl]
            if praised:
                problems.append(f"do not praise {', '.join(praised)}: it fell after the settling-in period")

    odd = garbled_words(text, facts)
    if odd:
        problems.append("check the spelling of: " + ", ".join(odd[:4]))

    n = len(_sentences(text))
    if not 3 <= n <= 5:
        problems.append(f"write 3-5 sentences, not {n}")
    if not whole_text:   # one sentence on its own: only the sentence-level rules apply
        problems = [x for x in problems if not x.startswith(WHOLE_TEXT_PROBLEMS)]
    return problems


CITE_PROBLEM = "cite at least one decision"
MENTION_PROBLEM = "mention a score that fell"
DEBT_PROBLEM = "say that the hospital ended the game in debt"
COUNT_PROBLEM = "write 3-5 sentences"
WHOLE_TEXT_PROBLEMS = (CITE_PROBLEM, MENTION_PROBLEM, DEBT_PROBLEM, COUNT_PROBLEM)
# a sentence that points back to the one before it ("This ...", "Despite these obstacles ...")
REFERS_BACK = re.compile(r"^(?:\W*\w+\W+){0,2}?(?:this|these|that|those|such|it|they|thus|therefore|hence|similarly)\b",
                         re.IGNORECASE)
MIN_MODEL_SENTENCES = 2
MAX_DROPPED = 2      # more than this and what is left of the model's text no longer reads as one paragraph
LEADING_CONNECTOR = re.compile(r"^(?:Additionally|Moreover|Furthermore|Similarly|Conversely|Notably|Also|Likewise),\s*")


def repair_evaluative(text: str, problems: list, facts: dict, phrases: dict):
    """Keep the model's text when only part of it is wrong, instead of falling back to the template:
    1. drop each sentence that breaks a sentence-level rule (an unsupported link or cause, praise of a fallen
       score, digits, a misspelled word, an unknown quoted name), plus a following sentence that refers back
       to it ("This ...");
    2. for each required item still missing (a decision title, a score that fell, debt), add one fixed,
       digit-free, forward-looking sentence at the end.
    At least MIN_MODEL_SENTENCES model sentences must remain, and no more fixed sentences than model ones.
    Returns (repaired_text, note), or (None, None) when the text cannot be saved this way."""
    if not problems:
        return None, None
    sents = _sentences(text)
    kept, dropped, skip_next = [], 0, False
    for sent in sents:
        if skip_next and REFERS_BACK.match(sent):
            dropped += 1
            continue
        own = [x for x in validate_evaluative(sent, facts, phrases, whole_text=False)]
        skip_next = bool(own)
        if own:
            dropped += 1
        else:
            kept.append(sent)
    if len(kept) < MIN_MODEL_SENTENCES or dropped > MAX_DROPPED:
        return None, None
    if dropped and kept and kept[0] != sents[0]:   # the paragraph now starts mid-way: drop "Additionally, ..."
        first = LEADING_CONNECTOR.sub("", kept[0])
        kept[0] = first[:1].upper() + first[1:]
    missing = validate_evaluative(" ".join(kept), facts, phrases)
    added = []
    if any(x.startswith(MENTION_PROBLEM) for x in missing):
        _, down = strengths_and_weak_spots(facts)
        if down:
            added.append(f"{down[0][0].upper() + down[0][1:]} fell after the settling-in period, "
                         "so it is the clearest opportunity to improve next time.")
        elif "UNUSED_1" in phrases:
            added.append(f'Options that were not used, such as "{phrases["UNUSED_1"]}", could be worth trying next time.')
    if any(x.startswith(DEBT_PROBLEM) for x in missing):
        added.append("The hospital ended the game in debt, so keeping spending under control is an important goal "
                     "for next time.")
    if any(x.startswith(CITE_PROBLEM) for x in missing) and "DEC1_TITLE" in phrases:
        added.append(f'Looking back at the decision at "{phrases["DEC1_TITLE"]}" is a good starting point for '
                     "planning the next session.")
    if not dropped and not added:
        return None, None
    room = max(MIN_MODEL_SENTENCES, 5 - len(added))
    if len(added) > room:
        return None, None
    # stay within five sentences: drop model sentences from the end, or else from the middle (keeping the
    # last one, which may carry a required item such as the debt)
    options = [kept[:room]] + ([kept[:room - 1] + [kept[-1]]] if len(kept) > room else [])
    note = ", ".join(x for x in (f"dropped {dropped} sentence(s) that broke a rule" if dropped else "",
                                 f"added {len(added)} fixed sentence(s)" if added else "") if x)
    for model_part in options:
        candidate = " ".join(model_part + added)
        if not validate_evaluative(candidate, facts, phrases):
            return candidate, note
    return " ".join(options[0] + added), note
