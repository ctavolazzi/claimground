#!/usr/bin/env python3
"""claimground: claim graph first, prose second.  v0.0.10

Engine for building the burden of proof behind one falsifiable sentence.
Phase 1 grounds a claim graph in sources (refutation can only happen here,
before any prose exists). Phase 2 renders prose over a closed graph and
holds every sentence accountable to it.

The LOGIC layer is pure: plain state dict, append-only writes, no I/O.
The CLI operates on a state.json file:

    python3 claimground_lib.py validate  state.json
    python3 claimground_lib.py fetch     state.json [--cache-dir dir] [--dom] [--refresh]
    python3 claimground_lib.py verify    state.json [--cache-dir dir] [--strict]
    python3 claimground_lib.py close     state.json [--record]
    python3 claimground_lib.py plan      state.json [--apply]
    python3 claimground_lib.py fill      state.json <spec_id> <prose.txt>
    python3 claimground_lib.py check     state.json <spec_id> [--accept]
    python3 claimground_lib.py verdict   state.json
    python3 claimground_lib.py render    state.json <out.html> [--cache-dir dir]
    python3 claimground_lib.py argdown   state.json <out.argdown>
    python3 claimground_lib.py map       state.json <out.svg> [--mobile]
    python3 claimground_lib.py replay    state.json <out.html> [--mobile]
    python3 claimground_lib.py gif       state.json <out.gif> [width_cap] [--mobile]

The check runs five layers, each owning a failure mode the others cannot
catch: 1 bytes (word band, banned strings, pointers), 2 extraction (which
sentences assert something checkable), 3 mapping (no checkable sentence
without a grounded node; declared aliases and fused-pair matching), 4
coverage (every spec claim actually expressed; silent omission fails), 5
custody (numerals must trace to the mapped claim or its source quote;
quoted strings must match a recorded quote). More layers than this would
mean judging meaning, which stays human.

State schema (all lists append-only; latest record wins):
    nodes     [{id, text, aliases?, kind?, derivation?}]   claims; nodes[0] is root
              aliases: author-declared alternate phrasings the mapper may
              accept; they live in the graph so every accepted synonym is
              on the record
              kind="computed" with derivation={inputs:[claim_id], formula, expr?, note?}:
              a derived claim grounded by its inputs rather than one URL;
              optional expr is evaluated safely via AST (False -> BROKEN)
    edges     [{kind: need|attack, src, dst}]
              [{kind: ground, claim, source, locator, quote?}]
    sources   [{id, ref, url?, bears_on}]
    grades    [{source, grade: LIVE|DEAD|SAYS_OTHERWISE|WALLED, claim?,
                quote?, date?, note?}]
              WALLED: paywalled or robot-blocked. A refusal is not a dead
              citation, and it is never laundered into support: WALLED
              grounds nothing (only LIVE does) but stays on the record.
    holes     [{claim, why}]
    linchpin  [claim_id]          latest wins
    leaves    [claim_id]
    specs     [{id, claims, register, label, target}]
    bindings  [{spec, address}]
    prose     [{address, kind: placeholder|fill, text}]
    trail     [{event, judgments?, ...}]
    done      [spec_id]
    constraints {banned?: [extra strings], map_threshold?, word_tol?, voice?}
    meta      {slug?, date?, title?}

Grown from the throwaway prototype in prototype/ (its question: does the
two-phase model feel right driven by hand). Stdlib only.
"""

import ast
import hashlib
import html
import json
import operator
import os
import re
import sys
from datetime import date
from pathlib import Path

VERSION = "0.0.10"

BANNED_DEFAULT = ["\u2014", "man" "ifesto"]  # escaped/split on purpose:
                                             # this source never contains
                                             # its own banned strings
MAP_THRESHOLD_DEFAULT = 0.6
WORD_TOL_DEFAULT = (0.5, 1.6)

STOP = set("""the a an and or of for to in on with is are was were it its
this that who which as at by be but not from over under across their our
your my we you they he she""".split())

ASSERT_STEMS = {"caus", "reduc", "worsen", "increas", "improv", "study",
                "studi", "show", "found", "percent", "accord", "lead",
                "led", "suggest", "cost", "doubl", "halv", "cut", "grow",
                "grew", "fell", "rose", "requir", "prov", "measur"}


# =====================================================================
# LOGIC  (portable, pure, no I/O)
# =====================================================================

def _stem(tok):
    for suf in ("ing", "ed", "es", "s"):
        if tok.endswith(suf) and len(tok) - len(suf) >= 3:
            tok = tok[: -len(suf)]
            break
    if tok.endswith("e") and len(tok) > 3:
        tok = tok[:-1]
    return tok


def tokens(text):
    raw = re.findall(r"[a-z0-9']+", text.lower())
    return {_stem(t.replace("'", "")) for t in raw if t not in STOP}


def words(text):
    return len(re.findall(r"\d+(?:[.,]\d+)*[A-Za-z]*|[A-Za-z0-9']+", text))


def _constraints(state):
    c = state.get("constraints") or {}
    return {"banned": BANNED_DEFAULT + list(c.get("banned", [])),
            "map_threshold": c.get("map_threshold", MAP_THRESHOLD_DEFAULT),
            "word_tol": tuple(c.get("word_tol", WORD_TOL_DEFAULT)),
            "voice": c.get("voice", "plain declarative")}


def node(state, cid):
    return next(n for n in state["nodes"] if n["id"] == cid)


def need_children(state, cid):
    return [e["dst"] for e in state["edges"]
            if e["kind"] == "need" and e["src"] == cid]


def attackers_of(state, cid):
    return [e["dst"] for e in state["edges"]
            if e["kind"] == "attack" and e["src"] == cid]


def ground_edges(state, cid):
    return [e for e in state["edges"]
            if e["kind"] == "ground" and e["claim"] == cid]


def latest_grade_rec(state, sid, cid=None):
    """Latest grade record for source sid, optionally scoped to claim cid.
    When cid is specified, claim-specific records take precedence over a
    subsequent source-wide LIVE grade (a global LIVE never silently erases
    a claim-specific SAYS_OTHERWISE), while a subsequent source-wide DEAD
    or WALLED reachability failure supersedes earlier grades."""
    r = None
    for rec in state["grades"]:
        if rec["source"] != sid:
            continue
        rc = rec.get("claim")
        if cid is None:
            r = rec
        elif rc == cid:
            r = rec
        elif rc is None:
            if (r is not None and r.get("claim") == cid
                    and r.get("grade") == "SAYS_OTHERWISE"
                    and rec.get("grade") == "LIVE"):
                continue
            r = rec
    return r or {}


def latest_grade(state, sid, cid=None):
    return latest_grade_rec(state, sid, cid).get("grade")


def is_computed(state, cid):
    return node(state, cid).get("kind") == "computed"


def computed_inputs(state, cid):
    n = node(state, cid)
    if n.get("kind") != "computed":
        return []
    deriv = n.get("derivation")
    if not isinstance(deriv, dict):
        return []
    ins = deriv.get("inputs")
    return list(ins) if isinstance(ins, list) else []


_SAFE_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARYOPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_CMPOPS = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}


def eval_derivation(expr):
    """Safely evaluate a pure numeric/comparison expression via AST.
    Supports int/float literals, unary +/-, binary +-*/ // % **, and
    comparisons (< <= > >= == !=). Raises ValueError on anything else."""
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("empty expression")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError("syntax error: %s" % exc.msg) from None

    def _ev(n):
        if isinstance(n, ast.Expression):
            return _ev(n.body)
        if isinstance(n, ast.Constant):
            if isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
                return n.value
            raise ValueError("only numeric literals are allowed")
        if isinstance(n, ast.UnaryOp) and type(n.op) in _SAFE_UNARYOPS:
            return _SAFE_UNARYOPS[type(n.op)](_ev(n.operand))
        if isinstance(n, ast.BinOp) and type(n.op) in _SAFE_BINOPS:
            left = _ev(n.left)
            right = _ev(n.right)
            if isinstance(n.op, ast.Pow) and abs(right) > 100:
                raise ValueError("exponent out of bounds")
            try:
                return _SAFE_BINOPS[type(n.op)](left, right)
            except ZeroDivisionError:
                raise ValueError("division by zero") from None
        if isinstance(n, ast.Compare):
            left = _ev(n.left)
            for op, comp in zip(n.ops, n.comparators):
                if type(op) not in _SAFE_CMPOPS:
                    raise ValueError("unsupported comparison operator")
                right = _ev(comp)
                if not _SAFE_CMPOPS[type(op)](left, right):
                    return False
                left = right
            return True
        raise ValueError("unsupported expression element: %s" % type(n).__name__)

    return _ev(tree)


def computed_eval(state, cid):
    """Return (has_expr, value, error) for a computed claim node."""
    n = node(state, cid)
    deriv = n.get("derivation") if isinstance(n.get("derivation"), dict) else {}
    expr = deriv.get("expr")
    if expr is None or (isinstance(expr, str) and not expr.strip()):
        return False, None, None
    try:
        return True, eval_derivation(expr), None
    except ValueError as exc:
        return True, None, str(exc)


def judgment_stats(state):
    """Measure ACH judgment load per leaf. Uses explicit trail 'judgments'
    counts when recorded, otherwise infers baseline judgments from grades,
    holes, and work_across events."""
    explicit = [t["judgments"] for t in state["trail"]
                if isinstance(t.get("judgments"), int)
                and not isinstance(t.get("judgments"), bool)]
    leaves = [n["id"] for n in state["nodes"]
              if not need_children(state, n["id"])]
    if explicit:
        total = sum(explicit)
        src = "explicit"
    else:
        wa = sum(1 for t in state["trail"] if t.get("event") == "work_across")
        comp = sum(1 for n in state["nodes"] if n.get("kind") == "computed")
        total = len(state["grades"]) + len(state["holes"]) + wa + comp
        src = "inferred"
    per_leaf = round(total / len(leaves), 2) if leaves else 0.0
    return {"total": total, "leaves": len(leaves), "per_leaf": per_leaf,
            "source": src}


def floating(state):
    holed = {h["claim"] for h in state["holes"]}
    return [n["id"] for n in state["nodes"]
            if not need_children(state, n["id"])
            and not ground_edges(state, n["id"])
            and not computed_inputs(state, n["id"])
            and n["id"] not in holed]


def _graph_cycles(state, kinds=("need",)):
    """Return any cycles across edges of the given kinds as lists of claim ids."""
    nids = {n["id"] for n in state["nodes"]}
    color = {}  # 0/absent=unvisited, 1=visiting, 2=done
    stack = []
    cycles = []

    def next_nodes(cid):
        out = []
        if "need" in kinds:
            out += need_children(state, cid)
        if "attack" in kinds:
            out += attackers_of(state, cid)
        if "derive" in kinds:
            out += [inp for inp in computed_inputs(state, cid) if inp in nids]
        return out

    def dfs(cid):
        color[cid] = 1
        stack.append(cid)
        for nxt in next_nodes(cid):
            st = color.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                cycles.append(stack[idx:] + [nxt])
            elif st == 0:
                dfs(nxt)
        stack.pop()
        color[cid] = 2

    for n in state["nodes"]:
        cid = n["id"]
        if color.get(cid, 0) == 0:
            dfs(cid)
    return cycles


def _need_cycles(state):
    return _graph_cycles(state, kinds=("need", "derive"))


def need_chain(state):
    if not state["nodes"]:
        return []
    nids = {n["id"] for n in state["nodes"]}
    seen, queue = [], [state["nodes"][0]["id"]]
    while queue:
        c = queue.pop(0)
        if c in seen:
            continue
        seen.append(c)
        queue += need_children(state, c)
        queue += [inp for inp in computed_inputs(state, c) if inp in nids]
    return seen


def _need_leaves(state, cid):
    seen, queue, leaves = set(), [cid], []
    while queue:
        c = queue.pop(0)
        if c in seen:
            continue
        seen.add(c)
        kids = need_children(state, c)
        if kids:
            queue += kids
        else:
            leaves.append(c)
    return leaves


def _live_grounded(state, cid, _seen=None):
    seen = set() if _seen is None else _seen
    if cid in seen:
        return False
    if is_computed(state, cid):
        inputs = computed_inputs(state, cid)
        if not inputs:
            return False
        has_expr, val, err = computed_eval(state, cid)
        if has_expr and (err is not None or val is False):
            return False
        nids = {n["id"] for n in state["nodes"]}
        if any(inp not in nids for inp in inputs):
            return False
        return all(fully_grounded(state, inp, seen | {cid}) for inp in inputs)
    return any(latest_grade(state, e["source"], cid) == "LIVE"
               for e in ground_edges(state, cid))


def fully_grounded(state, cid, _seen=None):
    seen = set() if _seen is None else _seen
    if cid in seen:
        return False
    leaves = _need_leaves(state, cid)
    return bool(leaves) and all(_live_grounded(state, leaf, seen) for leaf in leaves)


def _contradicted(state, cid):
    seen = []
    for g in state["grades"]:
        if g["grade"] == "SAYS_OTHERWISE" and g.get("claim") == cid:
            if g["source"] not in seen:
                seen.append(g["source"])
    for sid in seen:
        if latest_grade(state, sid, cid) == "SAYS_OTHERWISE":
            return sid
    return None


def try_close(state):
    """The 6-step rule (plus cycle, computed-derivation, and live-leaf guards).
    Pure read; appends nothing."""
    if not state["nodes"]:
        return ("OPEN", [])
    fl = floating(state)
    if fl:
        return ("OPEN", fl)
    chain = need_chain(state)
    chain_set = set(chain)
    for cyc in _need_cycles(state):
        if any(cid in chain_set for cid in cyc):
            return ("BROKEN", cyc[0], "need cycle")
    holed = {h["claim"] for h in state["holes"]}
    for cid in chain:
        if cid in holed:
            return ("BROKEN", cid, "ungroundable")
    for cid in chain:
        if _contradicted(state, cid):
            return ("BROKEN", cid, "source contradicts")
    for cid in chain:
        if is_computed(state, cid):
            has_expr, val, err = computed_eval(state, cid)
            if has_expr and err is not None:
                return ("BROKEN", cid, "derivation error")
            if has_expr and val is False:
                return ("BROKEN", cid, "derivation false")
    for e in state["edges"]:
        if e["kind"] == "attack":
            target, attacker = e["src"], e["dst"]
            if fully_grounded(state, attacker) and not fully_grounded(state, target):
                return ("BROKEN", target, "attack stands")
    if state["linchpin"]:
        lp = state["linchpin"][-1]
        if not _live_grounded(state, lp):
            return ("BROKEN", lp, "linchpin bare")
    unlive = [cid for cid in _need_leaves(state, state["nodes"][0]["id"])
              if not _live_grounded(state, cid)]
    if unlive:
        return ("OPEN", unlive)
    return ("CLOSED",)


def record_refuted(state, claim_id, cause):
    state["trail"].append({"event": "verdict", "verdict": "REFUTED",
                           "claim": claim_id, "cause": cause})


def plan_passages(state):
    """Auto-cut: main line, one spec per attack subtree, linchpin alone.
    Every node lands in exactly one spec."""
    lp = state["linchpin"][-1] if state["linchpin"] else None
    attack_roots = [e["dst"] for e in state["edges"] if e["kind"] == "attack"]
    attack_subs = []
    for a in attack_roots:
        seen, queue = [], [a]
        while queue:
            c = queue.pop(0)
            if c in seen:
                continue
            seen.append(c)
            queue += need_children(state, c)
        attack_subs.append(seen)
    in_attack = {c for sub in attack_subs for c in sub}
    taken = set()
    specs = []

    def add_spec(claims, label):
        claims = [c for c in claims if c not in taken]
        if not claims:
            return
        taken.update(claims)
        n_src = sum(len(ground_edges(state, c)) + len(computed_inputs(state, c))
                    for c in claims)
        claim_words = sum(words(node(state, c)["text"]) for c in claims)
        specs.append({"id": "p%d" % (len(specs) + 1), "claims": claims,
                      "register": "argument", "label": label,
                      "target": max(12 * len(claims) + 5 * n_src, claim_words)})

    add_spec([n["id"] for n in state["nodes"]
              if n["id"] not in in_attack and n["id"] != lp], "main line")
    for sub in attack_subs:
        add_spec(sub, "objection")
    if lp:
        add_spec([lp], "linchpin")
    return specs


def materialize(state, specs):
    for sp in specs:
        state["specs"].append(sp)
        addr = "blk%d" % (len(state["bindings"]) + 1)
        state["bindings"].append({"spec": sp["id"], "address": addr})
        placeholder = ("[[passage: %s | %s | ~%dw]]"
                       % (sp["id"],
                          " / ".join(node(state, c)["text"] for c in sp["claims"]),
                          sp["target"]))
        state["prose"].append({"address": addr, "kind": "placeholder",
                               "text": placeholder})
        state["trail"].append({"event": "materialize", "spec": sp["id"],
                               "address": addr})


def _address_of(state, spec_id):
    return next(b["address"] for b in state["bindings"]
                if b["spec"] == spec_id)


def latest_prose(state, addr):
    text = None
    for p in state["prose"]:
        if p["address"] == addr:
            text = p["text"]
    return text


def fill(state, spec_id, text):
    addr = _address_of(state, spec_id)
    state["prose"].append({"address": addr, "kind": "fill", "text": text})
    state["trail"].append({"event": "fill", "spec": spec_id,
                           "words": words(text)})


def mechanical(state, text, target):
    con = _constraints(state)
    recs = []
    w = words(text)
    lo = round(con["word_tol"][0] * target)
    hi = round(con["word_tol"][1] * target)
    recs.append({"check": "words.in_range", "ok": lo <= w <= hi,
                 "detail": "%d words, band %d-%d" % (w, lo, hi)})
    hit = [b for b in con["banned"] if b in text]
    recs.append({"check": "banned.absent", "ok": not hit,
                 "detail": "clean" if not hit else "banned string present"})
    refs = re.findall(r"\[src:([a-z0-9]+)\]", text)
    ids = {s["id"] for s in state["sources"]}
    dangling = [r for r in refs if r not in ids]
    recs.append({"check": "refs.resolve", "ok": not dangling,
                 "detail": "%d pointer(s), %d dangling" % (len(refs), len(dangling))})
    return recs


EXIST_PATTERNS = ("does not exist", "no such", "there is no",
                  "there are no", "nothing on the market", "cannot be",
                  "does not pay", "never pays")


def claim_tokens(state, cid):
    """Claim text tokens plus any author-declared aliases. Aliases live
    in the graph (nodes may carry "aliases": [text]) so every synonym the
    mapper accepts is itself on the record, not guessed by the machine."""
    n = node(state, cid)
    toks = tokens(n["text"])
    for a in n.get("aliases", []):
        toks |= tokens(a)
    return toks


def _claim_overlap(state, cid, stoks):
    """Score sentence tokens against a claim and its author-declared aliases.
    Evaluates the base claim undiluted, the union with all alias tokens
    (supporting single-word synonyms without double-counting), and each
    substantive alternate phrasing (>= max(2, len(base)//2) tokens)."""
    n = node(state, cid)
    base = tokens(n["text"])
    if not base:
        return 0.0
    best = len(base & stoks) / len(base)
    aliases = n.get("aliases") or []
    if not aliases:
        return best
    min_phrase = max(2, len(base) // 2)
    union = set(base)
    for a in aliases:
        at = tokens(a)
        if not at:
            continue
        union |= at
        if len(at) >= min_phrase:
            best = max(best, len(at & stoks) / len(at))
    best = max(best, len(union & stoks) / len(union))
    return best


def _is_checkable(s):
    low = s.lower()
    return (any(ch.isdigit() for ch in s) or '"' in s or "\u201c" in s
            or bool(tokens(s) & ASSERT_STEMS)
            or any(p in low for p in EXIST_PATTERNS))


def extract(text):
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip())
             if s.strip()]
    return [s for s in sents if _is_checkable(s)]


def analyze(state, text, claim_ids):
    """Layers 2-4 in one pass. Maps every sentence against the spec's
    claims: single-claim match at the threshold, then fused-pair match
    (one sentence expressing two claims: overlaps summing >= 1.0 with
    each >= 0.35). Checkable sentences that map nowhere are unmapped;
    claims no sentence maps to are uncovered."""
    thr = _constraints(state)["map_threshold"]
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip())
             if s.strip()]
    checkable = [i for i, s in enumerate(sents) if _is_checkable(s)]
    mapping = {cid: [] for cid in claim_ids}
    unmapped = []
    for i, s in enumerate(sents):
        stoks = tokens(s)
        ov = {cid: _claim_overlap(state, cid, stoks) for cid in claim_ids}
        hits = [cid for cid in claim_ids if ov[cid] >= thr]
        if hits:
            # fusion complement: a sentence that fully maps one claim can
            # also express a second one; credit it at >= 0.45 overlap
            best_ov = max(ov[c] for c in hits)
            hits += [cid for cid in claim_ids
                     if cid not in hits and ov[cid] >= 0.45
                     and ov[cid] + best_ov >= 1.0]
        if not hits:
            ranked = sorted(claim_ids, key=lambda c: -ov[c])
            for a_i in range(len(ranked)):
                for b_i in range(a_i + 1, len(ranked)):
                    a_c, b_c = ranked[a_i], ranked[b_i]
                    if (ov[a_c] + ov[b_c] >= 1.0
                            and min(ov[a_c], ov[b_c]) >= 0.35):
                        hits = [a_c, b_c]
                        break
                if hits:
                    break
        if hits:
            for cid in hits:
                mapping[cid].append(i)
        elif i in checkable:
            unmapped.append(s)
    return {"sentences": sents, "checkable": checkable,
            "mapping": mapping, "unmapped": unmapped}


def map_claims(state, found, claim_ids):
    """Back-compat wrapper: the unmapped sentences from analyze()."""
    return analyze(state, " ".join(found), claim_ids)["unmapped"] \
        if found else []


def _numerals(s):
    cleaned = re.sub(r"\[src:[a-z0-9]+\]", "", s)
    return {t.lstrip("$").rstrip(".,").replace(",", "")
            for t in re.findall(r"\$?\d[\d,\.]*", cleaned)}


def _norm_quote(q):
    q = (q.replace("\u201c", '"').replace("\u201d", '"')
          .replace("\u2018", "'").replace("\u2019", "'"))
    return " ".join(q.lower().split())


def custody_checks(state, an, claim_ids):
    """Layer 5. Numbers in the prose must appear in the mapped claim's
    text, its recorded source quotes, or (for computed claims) its
    derivation formula and input claims; quoted strings in the prose
    must substring-match a recorded source quote."""
    nids = {n["id"] for n in state["nodes"]}
    targets = {}
    all_quotes = []

    def _collect(cid, seen):
        if cid in seen or cid not in nids:
            return set()
        seen.add(cid)
        n = node(state, cid)
        t = _numerals(n["text"])
        for e in ground_edges(state, cid):
            if e.get("quote"):
                t |= _numerals(e["quote"])
                all_quotes.append(_norm_quote(e["quote"]))
        if is_computed(state, cid):
            deriv = n.get("derivation") or {}
            if isinstance(deriv.get("formula"), str):
                t |= _numerals(deriv["formula"])
            has_expr, val, err = computed_eval(state, cid)
            if has_expr and err is None and isinstance(val, (int, float)) and not isinstance(val, bool):
                t |= _numerals(str(val))
            for inp in computed_inputs(state, cid):
                t |= _collect(inp, seen)
        return t

    for cid in claim_ids:
        targets[cid] = _collect(cid, set())
    num_bad, quote_bad = [], []
    for i, s in enumerate(an["sentences"]):
        nums = _numerals(s)
        if nums:
            mapped = [cid for cid in claim_ids if i in an["mapping"][cid]]
            allowed = set().union(*(targets[c] for c in mapped)) \
                if mapped else set()
            missing = nums - allowed
            if missing:
                num_bad.append("%s (untraceable: %s)"
                               % (s, ", ".join(sorted(missing))))
        quoted = (re.findall(r'"([^"]{4,})"', s)
                  + re.findall(r'\u201c([^\u201d]{4,})\u201d', s))
        for q in quoted:
            qn = _norm_quote(q)
            if not any(qn in aq for aq in all_quotes):
                quote_bad.append(q)
    return num_bad, quote_bad


def verdict(state):
    for t in state["trail"]:
        if t.get("event") == "verdict" and t.get("verdict") == "REFUTED":
            return "REFUTED(%s: %s)" % (t["claim"], t["cause"])
    if state["specs"] and all(sp["id"] in state["done"]
                              for sp in state["specs"]):
        return "SUPPORTED"
    return "UNDECIDED"


def validate(state):
    """[{check, ok, detail}] over a hand-built state file."""
    checks = []

    def add(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    for key in ("nodes", "edges", "sources", "grades", "holes", "linchpin",
                "leaves", "specs", "bindings", "prose", "trail", "done"):
        if key not in state:
            state[key] = []
    nids = [n.get("id") for n in state["nodes"]]
    sids = [s.get("id") for s in state["sources"]]
    add("root.exists", bool(nids), "nodes[0] is the hypothesis")
    add("claim_ids.unique", len(nids) == len(set(nids)), "")
    add("source_ids.unique", len(sids) == len(set(sids)), "")
    bad = []
    for e in state["edges"]:
        k = e.get("kind")
        if k in ("need", "attack"):
            if e.get("src") not in nids or e.get("dst") not in nids:
                bad.append("%s edge %s->%s dangles" % (k, e.get("src"), e.get("dst")))
        elif k == "ground":
            if e.get("claim") not in nids or e.get("source") not in sids:
                bad.append("ground edge %s<-%s dangles" % (e.get("claim"), e.get("source")))
            if not (e.get("locator") or "").strip():
                bad.append("ground edge on %s has no locator" % e.get("claim"))
        else:
            bad.append("edge kind %r invalid" % k)
    add("edges.wellformed", not bad, "; ".join(bad[:5]))
    cycles = _graph_cycles(state, kinds=("need", "attack", "derive"))
    add("edges.acyclic", not cycles,
        "; ".join("->".join(c) for c in cycles[:3]))
    bad = []
    for n in state["nodes"]:
        if n.get("kind") != "computed":
            continue
        cid = n.get("id")
        deriv = n.get("derivation")
        if not isinstance(deriv, dict):
            bad.append("computed claim %s missing derivation object" % cid)
            continue
        ins = deriv.get("inputs")
        if not isinstance(ins, list) or not ins:
            bad.append("computed claim %s needs non-empty inputs" % cid)
        else:
            for inp in ins:
                if inp not in nids:
                    bad.append("computed claim %s input %s unknown" % (cid, inp))
                elif inp == cid:
                    bad.append("computed claim %s references itself" % cid)
        if not isinstance(deriv.get("formula"), str) or not deriv["formula"].strip():
            bad.append("computed claim %s needs non-empty formula" % cid)
        has_expr, _, err = computed_eval(state, cid)
        if has_expr and err is not None:
            bad.append("computed claim %s invalid expr: %s" % (cid, err))
    add("computed.wellformed", not bad, "; ".join(bad[:5]))
    bad = []
    for g in state["grades"]:
        if g.get("source") not in sids:
            bad.append("grade on unknown source %s" % g.get("source"))
        if g.get("grade") not in ("LIVE", "DEAD", "SAYS_OTHERWISE", "WALLED"):
            bad.append("grade %r invalid" % g.get("grade"))
        if g.get("grade") == "SAYS_OTHERWISE" and g.get("claim") not in nids:
            bad.append("SAYS_OTHERWISE must name a claim")
        elif g.get("claim") is not None and g.get("claim") not in nids:
            bad.append("grade on unknown claim %s" % g.get("claim"))
    add("grades.wellformed", not bad, "; ".join(bad[:5]))
    bad = []
    for t in state["trail"]:
        if "judgments" in t:
            j = t["judgments"]
            if isinstance(j, bool) or not isinstance(j, int) or j < 0:
                bad.append("trail %s invalid judgments=%r" % (t.get("event"), j))
    add("trail.judgments", not bad, "; ".join(bad[:5]))
    add("linchpin.exists",
        all(c in nids for c in state["linchpin"]),
        state["linchpin"][-1] if state["linchpin"] else "none marked")
    add("root.disagreeable", len(state["nodes"]) == 0 or
        ("\n" not in state["nodes"][0]["text"]
         and len(state["nodes"][0]["text"]) <= 300),
        "one sentence, under 300 chars")
    return checks


# =====================================================================
# CACHE & VERIFY  (archive raw sources + verify quotes in cached bytes)
# =====================================================================

_WALLED_SIGNATURES = (
    "access denied",
    "request blocked",
    "403 forbidden",
    "verify you are human",
    "enable javascript and cookies",
    "just a moment...",
    "bot protection",
    "attention required! | cloudflare",
)


def _norm_cache_text(raw):
    s = re.sub(r"<!--.*?-->", " ", str(raw or ""), flags=re.S)
    s = re.sub(r"<(script|style|noscript)\b[^>]*>.*?</\1>", " ", s, flags=re.I | re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = (s.replace("\u2018", "'").replace("\u2019", "'")
         .replace("\u201c", '"').replace("\u201d", '"')
         .replace("\u2013", "-").replace("\u2014", "-")
         .replace("\u00a0", " "))
    return re.sub(r"\s+", " ", s).strip().lower()


def _match_quote_in_text(quote, corpus_norm):
    q = _norm_cache_text(quote)
    if not q:
        return "NO_QUOTE", None
    if q in corpus_norm:
        return "EXACT", None
    # Quotes joined across adjacent list items or elided sections via '; ' or '...'
    parts = [p.strip(" ,;:") for p in re.split(r"\s*(?:;|\.\.\.|\u2026)\s*", q) if p.strip(" ,;:")]
    if len(parts) >= 2 and all(len(p) >= 3 for p in parts):
        pos = 0
        for p in parts:
            idx = corpus_norm.find(p, pos)
            if idx < 0:
                return "DRIFTED", p
            pos = idx + len(p)
        return "SEGMENTED", None
    return "DRIFTED", q[:90]


def _looks_walled(status, text_norm):
    if status in (401, 403, 429, 451):
        return True
    if len(text_norm) < 4000:
        for sig in _WALLED_SIGNATURES:
            if sig in text_norm:
                return True
    return False


def _slugify_ref(text, max_len=36):
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (s[:max_len].rstrip("-")) or "source"


def _decompress_http_bytes(raw_bytes, content_encoding=""):
    enc = (content_encoding or "").lower()
    if "gzip" in enc or raw_bytes[:2] == b"\x1f\x8b":
        import gzip
        try:
            return gzip.decompress(raw_bytes)
        except OSError:
            return raw_bytes
    if "deflate" in enc:
        import zlib
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw_bytes, wbits)
            except zlib.error:
                pass
    return raw_bytes


def _decode_bytes(raw_bytes, charset=None):
    for enc in ([charset] if charset else []) + ["utf-8"]:
        try:
            return raw_bytes.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass
    return raw_bytes.decode("utf-8", errors="replace")


def _is_binary_artifact(path, raw_bytes, content_type=""):
    ctype = (content_type or "").lower()
    if ctype == "application/pdf" or path.suffix.lower() == ".pdf":
        return True
    if raw_bytes.startswith(b"%PDF-"):
        return True
    return bool(ctype and not (ctype.startswith("text/") or "html" in ctype or "xml" in ctype or "json" in ctype))


def _discover_cache_files(cache_dir):
    """Find cached source artifacts by index.json or <sid>-* / <sid>.* prefix."""
    cdir = Path(cache_dir)
    if not cdir.exists() or not cdir.is_dir():
        return {}
    idx_meta = {}
    idx_path = cdir / "index.json"
    if idx_path.exists():
        try:
            data = json.loads(idx_path.read_text(encoding="utf-8"))
            for item in data.get("sources", []):
                if item.get("id"):
                    idx_meta[item["id"]] = item
        except (OSError, json.JSONDecodeError):
            pass

    found = {}
    for p in sorted(cdir.iterdir()):
        if not p.is_file() or p.name == "index.json":
            continue
        m = re.match(r"^([a-z]+\d+)(?:[-.].*)?$", p.name, re.I)
        if not m:
            continue
        sid = m.group(1)
        rec = found.setdefault(sid, {"files": [], "primary": None, "dom": None})
        rec["files"].append(p)
        if p.name.endswith(".dom.txt"):
            rec["dom"] = p
        elif rec["primary"] is None or p.suffix.lower() in (".html", ".htm", ".pdf"):
            rec["primary"] = p

    out = {}
    for sid, rec in found.items():
        primary = rec["primary"] or rec["files"][0]
        raw_bytes = primary.read_bytes()
        meta = idx_meta.get(sid, {})
        binary = bool(meta.get("binary")) or _is_binary_artifact(primary, raw_bytes, meta.get("content_type", ""))
        norm_text = "" if binary else _norm_cache_text(_decode_bytes(raw_bytes, meta.get("charset")))
        dom_text = ""
        if rec["dom"] and rec["dom"].exists():
            dom_text = _norm_cache_text(rec["dom"].read_text(encoding="utf-8", errors="replace"))
        status = meta.get("status")
        out[sid] = {
            "file": primary.name,
            "path": str(primary),
            "dom_file": rec["dom"].name if rec["dom"] else None,
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "bytes": len(raw_bytes),
            "status": status,
            "binary": binary,
            "walled": False if binary else (bool(meta.get("walled")) or _looks_walled(status, norm_text)),
            "norm_text": norm_text,
            "dom_norm_text": dom_text,
        }
    return out


def _fetch_dom_playwright(url, timeout_ms=25000):
    """Optional headless-DOM fallback for JS-rendered pages (FIXES-0.0.2 #8)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(1200)
            return page.evaluate("() => (document.body && document.body.innerText) || ''")
        except Exception:
            return None
        finally:
            browser.close()


def fetch_sources(state, cache_dir, refresh=False, use_dom=False, timeout=20):
    """Archive every source URL in state into cache_dir with SHA-256 receipts,
    gzip/deflate + charset handling, binary/PDF awareness, HTTP block detection
    (WALLED), and optional Playwright headless-DOM fallback for JS shells."""
    import urllib.error
    import urllib.request

    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    existing = _discover_cache_files(cdir)
    index_rows = {}
    idx_path = cdir / "index.json"
    if idx_path.exists():
        try:
            for item in json.loads(idx_path.read_text(encoding="utf-8")).get("sources", []):
                if item.get("id"):
                    index_rows[item["id"]] = item
        except (OSError, json.JSONDecodeError):
            pass

    fetched, skipped, walled, errors = [], [], [], []
    ua = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

    for s in state["sources"]:
        sid = s["id"]
        url = s.get("url")
        if not url:
            skipped.append({"source": sid, "reason": "no url"})
            continue
        if not refresh and sid in existing:
            ex = existing[sid]
            prev = index_rows.get(sid, {})
            index_rows[sid] = {
                "id": sid, "url": url, "file": ex["file"],
                "dom_file": ex["dom_file"], "sha256": ex["sha256"],
                "bytes": ex["bytes"], "status": ex["status"],
                "binary": ex["binary"], "walled": ex["walled"],
                "fetched_at": prev.get("fetched_at", date.today().isoformat()),
            }
            skipped.append({"source": sid, "file": ex["file"], "reason": "cached"})
            continue

        status, raw_bytes, headers, final_url = None, b"", None, url
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": ua,
                "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                headers = resp.headers
                final_url = resp.geturl() or url
                raw_bytes = resp.read()
        except urllib.error.HTTPError as err:
            status = err.code
            headers = err.headers
            try:
                raw_bytes = err.read()
            except Exception:
                raw_bytes = str(err).encode("utf-8", errors="replace")
        except Exception as exc:
            errors.append({"source": sid, "url": url, "error": str(exc)})
            continue

        cenc = headers.get("Content-Encoding", "") if headers else ""
        ctype = headers.get_content_type() if headers else ""
        charset = headers.get_content_charset() if headers else None
        raw_bytes = _decompress_http_bytes(raw_bytes, cenc)

        slug = _slugify_ref(s.get("ref", sid))
        is_pdf = (ctype or "").lower() == "application/pdf" or raw_bytes.startswith(b"%PDF-")
        ext = ".pdf" if is_pdf else ".html"
        fname = "%s-%s%s" % (sid, slug, ext)
        fpath = cdir / fname
        fpath.write_bytes(raw_bytes)

        binary = _is_binary_artifact(fpath, raw_bytes, ctype)
        raw_text = "" if binary else _decode_bytes(raw_bytes, charset)
        norm_text = "" if binary else _norm_cache_text(raw_text)
        is_walled = False if binary else _looks_walled(status, norm_text)

        dom_file = None
        needs_dom = (not binary) and (use_dom or (
            status == 200 and not is_walled
            and len(norm_text) < 250 and "<script" in raw_text.lower()
        ))
        if needs_dom:
            dom_txt = _fetch_dom_playwright(final_url)
            if dom_txt and dom_txt.strip():
                dom_name = "%s-%s.dom.txt" % (sid, slug)
                (cdir / dom_name).write_text(dom_txt, encoding="utf-8")
                dom_file = dom_name

        sha = hashlib.sha256(raw_bytes).hexdigest()
        rec = {
            "id": sid, "url": url, "file": fname, "dom_file": dom_file,
            "status": status, "content_type": ctype or None, "charset": charset,
            "binary": binary, "sha256": sha, "bytes": len(raw_bytes),
            "walled": is_walled, "fetched_at": date.today().isoformat(),
        }
        if final_url != url:
            rec["final_url"] = final_url
        index_rows[sid] = rec
        if is_walled:
            walled.append({"source": sid, "status": status, "file": fname,
                           "suggested_grade": "WALLED"})
        fetched.append(rec)

    ordered = [index_rows[s["id"]] for s in state["sources"] if s["id"] in index_rows]
    idx_path.write_text(
        json.dumps({"version": VERSION, "sources": ordered}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return {
        "cache_dir": str(cdir),
        "fetched": fetched,
        "skipped": skipped,
        "walled": walled,
        "errors": errors,
    }


def verify_cache(state, cache_dir):
    """Mechanically verify every recorded quote in state against the cached
    source bytes in cache_dir (HTML + optional headless-DOM text dump)."""
    cached = _discover_cache_files(cache_dir)
    checks = []
    counts = {"exact": 0, "segmented": 0, "drifted": 0,
              "missing_cache": 0, "walled_cache": 0, "binary_cache": 0,
              "no_quote": 0}

    def check_item(kind, claim, sid, quote):
        c = cached.get(sid)
        if not c:
            counts["missing_cache"] += 1
            checks.append({"kind": kind, "claim": claim, "source": sid,
                           "status": "MISSING_CACHE", "ok": False})
            return
        if not (quote or "").strip():
            counts["no_quote"] += 1
            checks.append({"kind": kind, "claim": claim, "source": sid,
                           "status": "NO_QUOTE", "ok": True,
                           "file": c["file"], "sha256": c["sha256"][:12]})
            return
        if c["walled"]:
            counts["walled_cache"] += 1
            checks.append({"kind": kind, "claim": claim, "source": sid,
                           "status": "WALLED_CACHE", "ok": False,
                           "file": c["file"], "sha256": c["sha256"][:12]})
            return
        if c["binary"] and not c["dom_norm_text"]:
            counts["binary_cache"] += 1
            checks.append({"kind": kind, "claim": claim, "source": sid,
                           "status": "BINARY_CACHE", "ok": True,
                           "file": c["file"], "sha256": c["sha256"][:12]})
            return
        status, miss = _match_quote_in_text(quote, c["norm_text"])
        via = c["file"]
        if status == "DRIFTED" and c["dom_norm_text"]:
            dom_st, dom_miss = _match_quote_in_text(quote, c["dom_norm_text"])
            if dom_st in ("EXACT", "SEGMENTED"):
                status, miss, via = dom_st, dom_miss, c["dom_file"]
        key = status.lower()
        counts[key] = counts.get(key, 0) + 1
        rec = {
            "kind": kind, "claim": claim, "source": sid, "status": status,
            "ok": status in ("EXACT", "SEGMENTED"),
            "file": via, "sha256": c["sha256"][:12],
        }
        if miss:
            rec["missing_segment"] = miss
        checks.append(rec)

    for e in state["edges"]:
        if e.get("kind") == "ground":
            check_item("ground", e["claim"], e["source"], e.get("quote", ""))
    for g in state["grades"]:
        if g.get("grade") == "SAYS_OTHERWISE" and g.get("quote"):
            check_item("grade", g.get("claim", "*"), g["source"], g["quote"])

    sources_summary = {
        sid: {
            "file": c["file"],
            "dom_file": c["dom_file"],
            "sha256": c["sha256"][:12],
            "bytes": c["bytes"],
            "binary": c["binary"],
            "walled": c["walled"],
        }
        for sid, c in cached.items()
    }
    return {
        "ok": counts["drifted"] == 0 and counts["walled_cache"] == 0,
        "strict_ok": (counts["drifted"] == 0 and counts["walled_cache"] == 0
                      and counts["missing_cache"] == 0 and counts["binary_cache"] == 0),
        "cache_dir": str(cache_dir),
        "counts": counts,
        "sources": sources_summary,
        "checks": checks,
    }


# =====================================================================
# RENDER  (state -> one self-contained scannable page + copy-all text)
# =====================================================================

_LIGHT_VARS = """
:root {
  --ink:#0f172a; --ink2:#475569; --paper:#f8fafc; --card:#ffffff;
  --surface:#f1f5f9; --line:#e2e8f0; --muted:#64748b;
  --accent:#2563eb; --accent-soft:#eff6ff; --accent-line:#bfdbfe;
  --ok:#059669; --ok-soft:#ecfdf5; --ok-line:#a7f3d0;
  --bad:#dc2626; --bad-soft:#fef2f2; --bad-line:#fecaca;
  --mid:#d97706; --mid-soft:#fffbeb; --mid-line:#fde68a;
  --drv:#7c3aed; --drv-soft:#f5f3ff; --drv-line:#ddd6fe;
  --shadow:0 1px 3px rgba(15,23,42,.06), 0 4px 14px rgba(15,23,42,.04);
  --sans:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
  --mono:'JetBrains Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
"""

_SVG_CSS = """
svg .card-bg { fill:var(--card); stroke:var(--line); stroke-width:1.4; }
svg .card-bar { fill:var(--line); }
svg .card-div { stroke:var(--line); stroke-width:1; opacity:.75; }
svg .ico-bg { fill:var(--muted); transition:fill .25s ease; }
svg .ico-fg { fill:none; stroke:#fff; stroke-width:2.2; stroke-linecap:round; stroke-linejoin:round; }
svg .ico-fill { fill:#fff; }
svg .card-rcpt { transition:opacity .35s ease; }
svg .card-rcpt-tx { font-family:var(--sans); font-size:10.5px; font-weight:650;
  fill:var(--muted); }
svg .card-rcpt-tx.rf-ok { fill:var(--ok); }
svg .card-rcpt-tx.rf-bad { fill:var(--bad); font-weight:750; }
svg .card-rcpt-tx.rf-drv { fill:var(--drv); }
svg .card-rcpt-tx.rf-mid { fill:var(--mid); }
svg .n-live .card-bg { stroke:var(--ok-line); stroke-width:1.6; }
svg .n-live .card-bar { fill:var(--ok); }
svg .n-live .ico-bg { fill:var(--ok); }
svg .n-root .card-bg { stroke:var(--accent); stroke-width:1.8; fill:var(--accent-soft); }
svg .n-root .card-bar { fill:var(--accent); }
svg .n-root .ico-bg { fill:var(--accent); }
svg .n-root.n-eval .card-bg { stroke:var(--ok); fill:var(--ok-soft); }
svg .n-root.n-eval .card-bar { fill:var(--ok); }
svg .n-root.n-eval .ico-bg { fill:var(--ok); }
svg .n-attack .card-bg { stroke:var(--mid-line); fill:var(--mid-soft); stroke-width:1.6; }
svg .n-attack .card-bar { fill:var(--mid); }
svg .n-attack .ico-bg { fill:var(--mid); }
svg .n-computed .card-bg { stroke:var(--drv); fill:var(--drv-soft); stroke-width:1.8; }
svg .n-computed .card-bar { fill:var(--drv); }
svg .n-computed .ico-bg { fill:var(--drv); }
svg .n-linch .card-bg { stroke-width:2; }
svg .n-hole .card-bg { stroke:var(--bad); stroke-dasharray:5 3; fill:var(--bad-soft); stroke-width:1.8; }
svg .n-hole .card-bar { fill:var(--bad); }
svg .n-hole .ico-bg { fill:var(--bad); }
svg .n-dead .card-bg { stroke:var(--bad); stroke-width:2.3; fill:var(--bad-soft); }
svg .n-dead .card-bar { fill:var(--bad); }
svg .n-dead .ico-bg { fill:var(--bad); }
svg .ctext { fill:var(--ink); font-family:var(--sans); font-size:12.4px; font-weight:600; }
svg .n-root .ctext { font-weight:750; }
svg .nid { fill:var(--muted); font-family:var(--mono); font-weight:700; font-size:10.5px; }
svg .pill-bg { fill:var(--surface); }
svg .pill-tx { font-family:var(--sans); font-size:9.5px; font-weight:750;
  letter-spacing:.03em; fill:var(--muted); }
svg .pill-linch .pill-bg { fill:var(--ok); }
svg .pill-linch .pill-tx { fill:#fff; }
svg .pill-attack .pill-bg { fill:var(--mid-soft); stroke:var(--mid-line); stroke-width:1; }
svg .pill-attack .pill-tx { fill:var(--mid); }
svg .pill-computed .pill-bg { fill:var(--drv-soft); stroke:var(--drv-line); stroke-width:1; }
svg .pill-computed .pill-tx { fill:var(--drv); }
svg .pill-dead .pill-bg, svg .pill-hole .pill-bg { fill:var(--bad); }
svg .pill-dead .pill-tx, svg .pill-hole .pill-tx { fill:#fff; }
svg .pill-ok .pill-bg { fill:var(--ok); }
svg .pill-ok .pill-tx { fill:#fff; }
svg.svg-compact .nid { font-size:11.5px; }
svg.svg-compact .ctext { font-size:14px; font-weight:650; }
svg.svg-compact .n-root .ctext { font-size:15.5px; font-weight:750; }
svg.svg-compact .pill-tx { font-size:10.5px; }
svg.svg-compact .card-rcpt-tx { font-size:11.5px; }
svg.svg-compact .shelf-lbl { font-size:10.5px; }
svg.svg-compact .schip .sid { font-size:11px; }
svg.svg-compact .schip .sgr { font-size:10px; }
svg.svg-compact .schip .sref { font-size:12.2px; font-weight:650; }
svg .e-need { fill:none; stroke:#94a3b8; stroke-width:2; stroke-linecap:round;
  marker-end:url(#cg-arr-need); }
svg .e-attack { fill:none; stroke:var(--mid); stroke-width:2;
  stroke-dasharray:6 4; stroke-linecap:round; marker-end:url(#cg-arr-attack); }
svg .e-derive { fill:none; stroke:var(--drv); stroke-width:2.2;
  stroke-dasharray:5 3; opacity:.92; stroke-linecap:round; marker-end:url(#cg-arr-derive); }
svg .e-ground { fill:none; stroke-width:1.3; stroke-dasharray:2 4;
  opacity:.18; stroke-linecap:round; }
svg.has-hover .e-ground:not(.dim) { opacity:.85; stroke-width:1.8; }
svg .g-live { stroke:var(--ok); }
svg .g-so { stroke:var(--bad); opacity:.88; stroke-width:2; }
svg .g-mid { stroke:var(--muted); }
svg .e-dead { stroke:var(--bad); stroke-width:2.8; opacity:1;
  marker-end:url(#cg-arr-dead); }
svg .tier-tag-bg { fill:var(--surface); }
svg .tier-tag-tx { font-family:var(--mono); font-size:9.5px; font-weight:750;
  letter-spacing:.07em; fill:var(--muted); }
svg .tier-tag-drv .tier-tag-bg { fill:var(--drv-soft); }
svg .tier-tag-drv .tier-tag-tx { fill:var(--drv); }
svg .tier-tag-mid .tier-tag-bg { fill:var(--mid-soft); }
svg .tier-tag-mid .tier-tag-tx { fill:var(--mid); }
svg:has(.n-dead) .node:not(.n-dead):not(.now) .ctext,
svg:has(.n-dead) .node:not(.n-dead):not(.now) .nid,
svg:has(.n-dead) .node:not(.n-dead):not(.now) .card-rcpt,
svg:has(.n-dead) .node:not(.n-dead):not(.now) .card-bar,
svg:has(.n-dead) .node:not(.n-dead):not(.now) .ico-g { opacity:.42; }
svg:has(.n-dead) .node:not(.n-dead):not(.now) .card-bg { stroke-opacity:.4; }
svg:has(.e-dead) .e-need:not(.e-dead) { opacity:.3; }
svg.has-hover .node:not(.dim) .ctext,
svg.has-hover .node:not(.dim) .nid,
svg.has-hover .node:not(.dim) .card-rcpt,
svg.has-hover .node:not(.dim) .card-bar,
svg.has-hover .node:not(.dim) .ico-g,
svg.has-hover .e-need:not(.dim) { opacity:1; }
svg.has-hover .node:not(.dim) .card-bg { stroke-opacity:1; }
.replaying .node:not(.n-live):not(.n-hole):not(.n-dead):not(.n-eval) .card-rcpt { opacity:0; }
svg .shelf-line { stroke:var(--line); stroke-width:1.2; stroke-dasharray:4 4; }
svg .shelf-lbl { fill:var(--muted); font-family:var(--mono); font-size:9.5px;
  font-weight:700; letter-spacing:.12em; }
svg .schip .scard { fill:var(--card); stroke:var(--line); stroke-width:1.2; }
svg .schip.live .scard { fill:var(--ok-soft); stroke:var(--ok-line); }
svg .schip.walled .scard { fill:var(--mid-soft); stroke:var(--mid-line); }
svg .schip.so .scard { fill:var(--bad-soft); stroke:var(--bad); stroke-width:1.6; }
svg .schip .ico-bg { fill:var(--muted); }
svg .schip.live .ico-bg { fill:var(--ok); }
svg .schip.walled .ico-bg { fill:var(--mid); }
svg .schip.so .ico-bg { fill:var(--bad); }
svg .schip .sid { fill:var(--muted); font-family:var(--mono); font-size:10px; font-weight:700; }
svg .schip .sgr { fill:var(--muted); font-family:var(--mono); font-size:8.5px;
  font-weight:700; letter-spacing:.04em; }
svg .schip.live .sgr { fill:var(--ok); }
svg .schip.walled .sgr { fill:var(--mid); }
svg .schip.so .sgr { fill:var(--bad); }
svg .schip .sref { fill:var(--ink); font-family:var(--sans); font-size:11px; font-weight:600; }
"""

_CSS = _LIGHT_VARS + """
@media (prefers-color-scheme: dark) {
  :root {
    --ink:#f1f5f9; --ink2:#cbd5e1; --paper:#0b1120; --card:#111827;
    --surface:#1e293b; --line:#334155; --muted:#94a3b8;
    --accent:#3b82f6; --accent-soft:rgba(59,130,246,.16); --accent-line:rgba(59,130,246,.4);
    --ok:#10b981; --ok-soft:rgba(16,185,129,.15); --ok-line:rgba(16,185,129,.4);
    --bad:#ef4444; --bad-soft:rgba(239,68,68,.16); --bad-line:rgba(239,68,68,.45);
    --mid:#f59e0b; --mid-soft:rgba(245,158,11,.15); --mid-line:rgba(245,158,11,.4);
    --drv:#8b5cf6; --drv-soft:rgba(139,92,246,.16); --drv-line:rgba(139,92,246,.45);
    --shadow:0 2px 6px rgba(0,0,0,.35), 0 8px 24px rgba(0,0,0,.28);
  }
}
* { box-sizing:border-box; }
html { scroll-behavior:smooth; }
body { margin:0; background:var(--paper); color:var(--ink);
  font:15.5px/1.62 var(--sans); -webkit-font-smoothing:antialiased; }
header.top { position:sticky; top:0; display:flex; align-items:center;
  flex-wrap:wrap; gap:8px 14px; padding:10px 22px;
  background:color-mix(in srgb, var(--card) 94%, transparent);
  backdrop-filter:blur(10px); border-bottom:1px solid var(--line); z-index:10; }
.brand { font-family:var(--mono); font-weight:800; letter-spacing:.12em;
  font-size:12px; color:var(--ink); flex-shrink:0; }
nav.toc { display:flex; gap:14px; flex-wrap:wrap; font:600 11px var(--mono); }
nav.toc a { color:var(--muted); text-decoration:none;
  text-transform:uppercase; letter-spacing:.07em; padding:2px 0; }
nav.toc a:hover { color:var(--accent); }
.chip { display:inline-flex; align-items:center; gap:5px;
  font:700 11.5px var(--sans); padding:4px 11px; border-radius:999px;
  color:#fff; letter-spacing:.02em; line-height:1.1; }
.chip svg { flex-shrink:0; }
.chip.SUPPORTED { background:var(--ok); }
.chip.REFUTED { background:var(--bad); }
.chip.UNDECIDED { background:var(--mid); }
#copybtn { margin-left:auto; font:600 12.5px var(--sans); padding:5px 13px;
  border:1px solid var(--line); background:var(--card); color:var(--ink2);
  border-radius:8px; cursor:pointer; transition:border-color .15s, color .15s; flex-shrink:0; }
#copybtn:hover { border-color:var(--accent); color:var(--accent); }
main { max-width:74ch; margin:0 auto; padding:26px 20px 84px; }
h1 { font-size:26px; line-height:1.25; letter-spacing:-.02em;
  margin:0; font-weight:750; color:var(--ink); }
h2 { font-size:11.5px; font-family:var(--mono); font-weight:700;
  letter-spacing:.1em; text-transform:uppercase; color:var(--muted);
  margin:36px 0 14px; display:flex; align-items:center; gap:8px; }
h3 { font-size:12px; font-family:var(--mono); color:var(--muted);
  letter-spacing:.05em; margin:0 0 8px; }
.meta { color:var(--muted); font-size:12.5px; font-family:var(--mono); margin:4px 0; }

/* Unified Hero Verdict Card */
.verdict-card { background:var(--card); border:1px solid var(--line);
  border-radius:18px; padding:22px 24px 20px; box-shadow:var(--shadow); }
.verdict-card.SUPPORTED {
  background:linear-gradient(180deg, var(--ok-soft) 0%, var(--card) 56%);
  border-color:var(--ok-line); }
.verdict-card.REFUTED {
  background:linear-gradient(180deg, var(--bad-soft) 0%, var(--card) 56%);
  border-color:var(--bad-line); }
.verdict-card.UNDECIDED {
  background:linear-gradient(180deg, var(--mid-soft) 0%, var(--card) 56%);
  border-color:var(--mid-line); }
.v-head { display:flex; align-items:center; gap:14px; margin-bottom:14px; }
.v-emblem { width:44px; height:44px; border-radius:14px; flex-shrink:0;
  display:inline-flex; align-items:center; justify-content:center; color:#fff; }
.v-emblem.SUPPORTED { background:var(--ok); box-shadow:0 6px 16px rgba(5,150,105,.22); }
.v-emblem.REFUTED { background:var(--bad); box-shadow:0 6px 16px rgba(220,38,38,.22); }
.v-emblem.UNDECIDED { background:var(--mid); box-shadow:0 6px 16px rgba(217,119,6,.22); }
.verdict-line { font:800 18px/1.2 var(--sans); letter-spacing:.02em; margin:0;
  overflow-wrap:anywhere; }
.verdict-card.SUPPORTED .verdict-line { color:var(--ok); }
.verdict-card.REFUTED .verdict-line { color:var(--bad); }
.verdict-card.UNDECIDED .verdict-line { color:var(--mid); }
.v-why { margin:3px 0 0; font-size:13.5px; color:var(--ink2); font-weight:500; }
.hero-claim { margin:0 0 16px; }
.hero-bar { display:flex; align-items:center; justify-content:space-between;
  flex-wrap:wrap; gap:10px; }
.hero-pills { display:flex; flex-wrap:wrap; gap:7px; align-items:center; }
.hpill { display:inline-flex; align-items:center; gap:5px;
  font:650 12px var(--sans); padding:4px 10px; border-radius:999px;
  background:var(--surface); color:var(--ink2); line-height:1.1; }
.hpill.ok { background:var(--ok-soft); color:var(--ok); }
.hpill.bad { background:var(--bad-soft); color:var(--bad); }
.hpill.mid { background:var(--mid-soft); color:var(--mid); }
.hpill.drv { background:var(--drv-soft); color:var(--drv); }
.verdict-card .rwatch-link { display:inline-flex; align-items:center; gap:6px;
  font:650 12.5px var(--sans); text-decoration:none; color:#fff;
  padding:7px 14px; border-radius:999px; background:var(--accent); flex-shrink:0; }
.verdict-card .rwatch-link:hover { filter:brightness(.93); }
.ledger { background:var(--bad-soft); border:1px solid var(--bad-line);
  border-radius:12px; padding:11px 14px; margin:14px 0 14px; font-size:13.5px; color:var(--ink); }
.ledger strong { color:var(--bad); }

/* Collapsible Audit Metrics Drawer */
details.audit-drawer { margin:12px 0 0; }
details.audit-drawer > summary { list-style:none; cursor:pointer;
  display:flex; align-items:center; justify-content:space-between;
  padding:9px 14px; background:var(--card); border:1px solid var(--line);
  border-radius:12px; font:600 12.5px var(--sans); color:var(--muted); }
details.audit-drawer > summary::-webkit-details-marker { display:none; }
.stats { display:grid; grid-template-columns:repeat(3, minmax(0, 1fr));
  gap:8px; margin:10px 0 0; }
.stat { background:var(--card); border:1px solid var(--line);
  border-radius:10px; padding:9px 12px; }
.stat b { display:block; font:700 13.5px var(--mono); color:var(--ink); }
.stat span { display:block; margin-top:2px; font:600 10px var(--mono);
  color:var(--muted); text-transform:uppercase; letter-spacing:.06em; }

/* Directional Vertical Proof Flow */
.flow-arrow { display:flex; align-items:center; gap:8px; margin:18px 0 10px 6px;
  font:700 11px var(--mono); letter-spacing:.07em; text-transform:uppercase;
  color:var(--muted); }
.flow-arrow.bad { color:var(--bad); }
.flow-arrow.mid { color:var(--mid); }
.flow-stack { display:flex; flex-direction:column; gap:10px; }
.fcard { background:var(--card); border-radius:14px;
  box-shadow:0 1px 3px rgba(15,23,42,.05), 0 0 0 1px var(--line);
  transition:box-shadow .15s; overflow:hidden; }
.fcard.f-drv { background:color-mix(in srgb, var(--drv-soft) 55%, var(--card));
  box-shadow:0 1px 4px rgba(124,58,237,.08), 0 0 0 1.5px var(--drv-line); }
.fcard.f-mid { background:color-mix(in srgb, var(--mid-soft) 60%, var(--card));
  box-shadow:0 1px 4px rgba(217,119,6,.08), 0 0 0 1.5px var(--mid-line); }
.fcard.f-bad { background:color-mix(in srgb, var(--bad-soft) 70%, var(--card));
  box-shadow:0 2px 10px rgba(220,38,38,.1), 0 0 0 2px var(--bad); }
.fcard > details > summary { list-style:none; cursor:pointer;
  display:flex; align-items:flex-start; gap:12px; padding:13px 15px; }
.fcard > details > summary::-webkit-details-marker { display:none; }
.fcard-static { display:flex; align-items:flex-start; gap:12px; padding:13px 15px; }
.c-ico { width:28px; height:28px; border-radius:999px; flex-shrink:0;
  display:inline-flex; align-items:center; justify-content:center;
  color:#fff; margin-top:1px; }
.c-ico.ok { background:var(--ok); }
.c-ico.bad { background:var(--bad); }
.c-ico.drv { background:var(--drv); }
.c-ico.mid { background:var(--mid); }
.c-ico.blue { background:var(--accent); }
.c-ico.open { background:#94a3b8; }
.c-main { flex:1; min-width:0; }
.c-title { font-size:15px; font-weight:650; line-height:1.34; color:var(--ink); }
.c-sub { margin-top:5px; display:flex; align-items:center; justify-content:space-between;
  gap:8px; font-size:12.5px; font-weight:550; color:var(--muted); }
.c-src { display:inline-flex; align-items:center; gap:5px; min-width:0;
  overflow-wrap:anywhere; }
.c-src.ok { color:var(--ok); }
.c-src.bad { color:var(--bad); font-weight:650; }
.c-src.drv { color:var(--drv); font-weight:650; }
.c-src.mid { color:var(--mid); font-weight:650; }
.chev { flex-shrink:0; color:var(--muted); transition:transform .18s ease; }
details[open] > summary .chev { transform:rotate(180deg); }
.fcard-body { padding:0 15px 14px 55px; border-top:1px dashed var(--line);
  padding-top:10px; font-size:13px; color:var(--ink2); }
.fcard-body .badge-row { margin:4px 0 0; }
.fcard-sub { margin:10px 0 0 18px; padding-left:14px;
  border-left:2px solid var(--line); display:flex; flex-direction:column; gap:10px; }
details.muted-group { margin:12px 0 0; }
details.muted-group > summary { list-style:none; cursor:pointer;
  background:var(--card); border:1px solid var(--line); border-radius:12px;
  padding:11px 14px; display:flex; align-items:center; justify-content:space-between;
  font-size:13px; font-weight:600; color:var(--muted); }
details.muted-group > summary::-webkit-details-marker { display:none; }
details.muted-group .flow-stack { margin-top:10px; }

/* Passages (The Work) */
article.passage { position:relative; background:var(--card);
  border:1px solid var(--line); border-left:4px solid var(--accent);
  border-radius:14px; padding:16px 18px; margin:12px 0; box-shadow:var(--shadow); }
article.passage p { margin:8px 0; color:var(--ink); }
.pcopy { position:absolute; top:14px; right:14px; font:600 11px var(--sans);
  padding:4px 10px; border:1px solid var(--line); background:var(--paper);
  color:var(--muted); border-radius:7px; cursor:pointer; }
.pcopy:hover { color:var(--accent); border-color:var(--accent); }
article.passage.objection { border-left-color:var(--mid); }
article.passage.linchpin { border-left-color:var(--ok); }
details.rcpt-drawer { margin:10px 0 0; }
details.rcpt-drawer > summary { list-style:none; cursor:pointer;
  font:600 11.5px var(--mono); color:var(--muted); display:inline-flex;
  align-items:center; gap:5px; }
details.rcpt-drawer > summary::-webkit-details-marker { display:none; }
.receipts { margin-top:8px; padding-top:8px; border-top:1px dashed var(--line);
  font:11.5px/1.75 var(--mono); color:var(--muted); overflow-wrap:anywhere; }
.receipts b { color:var(--ink); font-weight:600; }
.receipts a { color:inherit; text-decoration:none; border-bottom:1px dotted var(--muted); }
.receipts a:hover { color:var(--accent); border-color:var(--accent); }

/* Badges & Legacy Tree Anchor Compatibility */
.badge-row { display:flex; flex-wrap:wrap; gap:6px; margin:6px 0 0; }
.cid { font-family:var(--mono); font-size:11px; font-weight:700;
  color:var(--muted); margin-right:5px; }
.badge { display:inline-flex; align-items:center; gap:4px;
  font:650 11px var(--sans); padding:3px 9px; border-radius:999px;
  border:1px solid var(--line); background:var(--card); color:var(--ink2);
  white-space:normal; overflow-wrap:anywhere; max-width:100%; line-height:1.3; }
a.badge { text-decoration:none; }
a.badge:hover { filter:brightness(.96); }
.badge.live { color:var(--ok); border-color:var(--ok-line); background:var(--ok-soft); }
.badge.dead { color:var(--muted); background:var(--surface); }
.badge.so, .badge.hole { color:var(--bad); border-color:var(--bad-line); background:var(--bad-soft); }
.badge.walled { color:var(--mid); border-color:var(--mid-line); background:var(--mid-soft); }
.badge.computed { color:var(--drv); border-color:var(--drv-line); background:var(--drv-soft); }
.badge.linch { color:var(--ok); border-color:var(--ok-line); background:var(--ok-soft); font-weight:700; }
.badge.attack { color:var(--mid); border-color:var(--mid-line); background:var(--mid-soft); font-weight:700; }
.gdate { font:11.5px var(--mono); color:var(--muted); display:block; margin-top:3px; }
tr:target td, .fcard:target { box-shadow:0 0 0 2px var(--accent); }
:target { scroll-margin-top:68px; }

/* Map & Replay */
.mapwrap { overflow-x:auto; -webkit-overflow-scrolling:touch;
  margin:10px 0 8px; position:relative; left:50%; transform:translateX(-50%);
  width:min(96vw, 1180px); background:var(--card); border:1px solid var(--line);
  border-radius:16px; padding:14px 10px 10px; box-shadow:var(--shadow); }
.mapwrap svg { display:block; margin:0 auto; height:auto; font-family:var(--sans); }
.map-legend { display:flex; flex-wrap:wrap; gap:8px 14px; margin:8px 0 18px;
  padding:8px 12px; background:var(--surface); border-radius:10px;
  font:600 11.5px var(--sans); color:var(--muted); justify-content:center; }
.map-legend span { display:inline-flex; align-items:center; gap:5px; }
.map-legend .desk-only { color:var(--muted); font-weight:500; }
.lg-dot { width:10px; height:10px; border-radius:999px; display:inline-block; }
""" + _SVG_CSS + """
.mapwrap a[data-id] { transition:opacity .25s ease; }
.mapwrap a[data-id]:hover .card-bg,
.mapwrap a[data-id]:hover .scard { stroke-width:2.2; }
.mapwrap .dim { opacity:.12; }
.mapwrap g[id^="mn-"], .mapwrap g[id^="mc-"] { transform-box:fill-box;
  transform-origin:center; transition:opacity .45s ease,
  transform .45s cubic-bezier(.22,.9,.35,1); }
.mapwrap path { transition:opacity .45s ease; }
g.fut { opacity:0; transform:translateY(8px); }
path.fut { opacity:0; }
.noanim, .noanim * { transition:none; animation:none; }
@keyframes cg-pulse { 0%, 100% { transform:scale(1); }
  50% { transform:scale(1.03); } }
g.now { animation:cg-pulse .75s ease-in-out 2; }
.replaybar { display:flex; gap:8px; align-items:center; flex-wrap:wrap;
  font:12px var(--sans); margin:4px 0 10px; }
.replaybar button, .replaybar select { font:600 12px var(--sans);
  padding:6px 13px; border:1px solid var(--line); background:var(--card);
  color:var(--ink); border-radius:8px; cursor:pointer; }
.replaybar button:hover { border-color:var(--accent); color:var(--accent); }
.replaybar .ractive, #rscrub { display:none; }
.replaying .replaybar .ractive { display:inline-flex; gap:6px; align-items:center; }
.replaying #rscrub { display:inline-block; flex:1; min-width:120px; accent-color:var(--accent); }
#rstep { color:var(--muted); font-size:11.5px; font-family:var(--mono); }
.capbar { display:none; position:relative; overflow:hidden;
  background:var(--card); border:1px solid var(--line);
  border-left:4px solid var(--accent); border-radius:12px;
  padding:11px 15px 14px; min-height:68px; font:14px/1.42 var(--sans);
  color:var(--ink); margin:0 0 12px; box-shadow:var(--shadow);
  transition:opacity .2s ease, transform .2s ease; }
.capbar.cap-bad { border-left-color:var(--bad); }
.capbar.cap-ok { border-left-color:var(--ok); }
.capbar.cap-drv { border-left-color:var(--drv); }
.capbar.cap-mid { border-left-color:var(--mid); }
.replaying .capbar { display:block; }
.capbar.capfade { opacity:0; transform:translateY(4px); }
.cap-head { display:flex; align-items:center; justify-content:space-between;
  gap:8px; margin-bottom:4px; }
.capbar .ek { display:inline-block; font:700 10.5px var(--mono);
  letter-spacing:.06em; color:var(--accent); background:var(--accent-soft);
  padding:2px 9px; border-radius:999px; }
.capbar.cap-bad .ek { color:var(--bad); background:var(--bad-soft); }
.capbar.cap-ok .ek { color:var(--ok); background:var(--ok-soft); }
.capbar.cap-drv .ek { color:var(--drv); background:var(--drv-soft); }
.capbar.cap-mid .ek { color:var(--mid); background:var(--mid-soft); }
.capbar .ecnt { font:600 11px var(--mono); color:var(--muted); }
.capbar .ecap { color:var(--ink); font-weight:600; overflow-wrap:anywhere; }
.capbar .cprog { position:absolute; left:0; bottom:0; height:3px;
  background:var(--accent); transition:width .25s ease; }
.capbar.cap-bad .cprog { background:var(--bad); }
.capbar.cap-ok .cprog { background:var(--ok); }
.capbar.cap-drv .cprog { background:var(--drv); }
.capbar.cap-mid .cprog { background:var(--mid); }
#rlog { display:none; font:11.5px/1.9 var(--mono); color:var(--muted);
  max-height:170px; overflow-y:auto; border-top:1px solid var(--line);
  padding-top:8px; margin-top:12px; }
.replaying #rlog { display:block; }
#rlog b { color:var(--accent); display:inline-block; min-width:96px; }

/* Sources Cards / Table */
table.sources { border-collapse:collapse; width:100%; font-size:14px;
  background:var(--card); border:1px solid var(--line); border-radius:14px;
  overflow:hidden; box-shadow:var(--shadow); }
table.sources th, table.sources td { text-align:left; padding:12px 14px;
  border-bottom:1px solid var(--line); vertical-align:top; }
table.sources tbody tr:last-child td { border-bottom:none; }
table.sources th { font:700 10.5px var(--mono); letter-spacing:.08em;
  text-transform:uppercase; color:var(--muted); background:var(--surface); }
td.mono, .mono { font-family:var(--mono); font-size:12px; font-weight:600; }
.src-head { display:flex; align-items:center; gap:10px; }
.src-title { font-weight:650; color:var(--ink); text-decoration:none; }
a.src-title:hover { color:var(--accent); text-decoration:underline; }
details.src-drawer { margin:6px 0 0; }
details.src-drawer > summary { list-style:none; cursor:pointer;
  font:600 12px var(--sans); color:var(--muted); display:inline-flex;
  align-items:center; gap:5px; }
details.src-drawer > summary::-webkit-details-marker { display:none; }
.src-att { margin-top:8px; font-size:13px; color:var(--ink2); line-height:1.5; }
blockquote { margin:6px 0 0; padding:6px 12px; border-left:3px solid var(--line);
  color:var(--ink2); font-size:13px; font-style:italic; background:var(--surface);
  border-radius:0 8px 8px 0; }
details#sec-trail { margin:28px 0; }
details#sec-trail > summary { cursor:pointer; font:600 12.5px var(--mono); color:var(--muted); }
.trailbox { background:var(--card); border:1px solid var(--line);
  border-radius:12px; padding:12px 16px; font:11.5px/1.9 var(--mono);
  overflow-x:auto; margin-top:10px; box-shadow:var(--shadow); }
.tline { white-space:nowrap; }
.tev { display:inline-block; min-width:104px; color:var(--accent); font-weight:700; }
footer { margin-top:48px; color:var(--muted); font-size:12.5px;
  border-top:1px solid var(--line); padding-top:14px; }
#copytext, .ptext { position:absolute; left:-9999px; top:0; }
a { color:var(--accent); }

@media (max-width: 680px) {
  body { font-size:15px; line-height:1.55; }
  header.top { flex-wrap:nowrap; padding:9px 14px; gap:8px; }
  .brand { font-size:11px; letter-spacing:.1em; }
  nav.toc, .map-legend .desk-only { display:none; }
  .chip { font-size:10.5px; padding:4px 9px; max-width:46vw;
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  #copybtn { padding:5px 10px; font-size:12px; white-space:nowrap; }
  main { padding:14px 14px 64px; }
  h1 { font-size:20px; line-height:1.26; }
  h2 { margin:28px 0 10px; }
  .verdict-card { padding:18px 16px 16px; border-radius:16px; }
  .v-emblem { width:40px; height:40px; border-radius:12px; }
  .verdict-line { font-size:17px; }
  .stats { grid-template-columns:repeat(2, minmax(0, 1fr)); }
  article.passage { padding:14px 15px; }
  .mapwrap { position:static; left:auto; transform:none; width:100%;
    padding:10px 6px 8px; border-radius:14px; }
  .mapwrap svg { width:100%; min-width:0; }
  .fcard-sub { margin-left:10px; padding-left:10px; }
  .fcard-body { padding-left:15px; }
  table.sources, table.sources thead, table.sources tbody,
  table.sources tr, table.sources td { display:block; width:100%; }
  table.sources { background:transparent; border:none; box-shadow:none; overflow:visible; }
  table.sources thead { display:none; }
  table.sources tbody tr { background:var(--card); border:1px solid var(--line);
    border-radius:14px; padding:13px 14px; margin-bottom:10px; box-shadow:var(--shadow); }
  table.sources tbody tr.row-walled { background:var(--mid-soft); border-color:var(--mid-line); }
  table.sources tbody td { border-bottom:none; padding:2px 0; overflow-wrap:anywhere; }
  table.sources tbody td.col-id { display:none; }
  table.sources tbody td.col-att { margin-top:6px; padding-top:6px;
    border-top:1px dashed var(--line); }
}
@media print {
  header.top { position:static; backdrop-filter:none; }
  #copybtn, .pcopy, nav.toc { display:none; }
  :root { --ink:#0f172a; --paper:#fff; --card:#fff; --surface:#f8fafc;
    --line:#cbd5e1; --muted:#475569; --shadow:none; }
  article.passage, .trailbox, .stat, .ledger, .verdict-card, .mapwrap, .fcard {
    break-inside:avoid; }
}
"""

# Treasure Tavern ("The Dithered" Studio Bible v1.0):
# 90% deep indigo/ironwood ambient shadows, 10% electric cyan rune + amber lantern emissions
_TAVERN_VARS = """
:root {
  --ink:#f0e6d2; --ink2:#b9c2d6; --paper:#0b0d17; --card:#131726;
  --surface:#1b2033; --line:#2a314a; --muted:#7f8ba8;
  --accent:#f59e0b; --accent-soft:rgba(245,158,11,.13); --accent-line:rgba(245,158,11,.45);
  --ok:#22d3ee; --ok-soft:rgba(34,211,238,.12); --ok-line:rgba(34,211,238,.45);
  --bad:#ef4444; --bad-soft:rgba(239,68,68,.15); --bad-line:rgba(239,68,68,.55);
  --mid:#fbbf24; --mid-soft:rgba(251,191,36,.13); --mid-line:rgba(251,191,36,.46);
  --drv:#a78bfa; --drv-soft:rgba(167,139,250,.14); --drv-line:rgba(167,139,250,.48);
  --shadow:0 2px 10px rgba(0,0,0,.45), 0 0 0 1px rgba(148,163,184,.08);
  --sans:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
  --mono:'JetBrains Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
"""

_TAVERN_CSS = _TAVERN_VARS + """
@media (prefers-color-scheme: dark) {
  :root {
    --ink:#f0e6d2; --ink2:#b9c2d6; --paper:#0b0d17; --card:#131726;
    --surface:#1b2033; --line:#2a314a; --muted:#7f8ba8;
    --accent:#f59e0b; --accent-soft:rgba(245,158,11,.13); --accent-line:rgba(245,158,11,.45);
    --ok:#22d3ee; --ok-soft:rgba(34,211,238,.12); --ok-line:rgba(34,211,238,.45);
    --bad:#ef4444; --bad-soft:rgba(239,68,68,.15); --bad-line:rgba(239,68,68,.55);
    --mid:#fbbf24; --mid-soft:rgba(251,191,36,.13); --mid-line:rgba(251,191,36,.46);
    --drv:#a78bfa; --drv-soft:rgba(167,139,250,.14); --drv-line:rgba(167,139,250,.48);
  }
}
body.theme-tavern { background:var(--paper); color:var(--ink); }
body.theme-tavern .brand { color:var(--accent); letter-spacing:.14em; }
body.theme-tavern .chip.SUPPORTED,
body.theme-tavern .chip.UNDECIDED,
body.theme-tavern .v-emblem.SUPPORTED,
body.theme-tavern .v-emblem.UNDECIDED,
body.theme-tavern .c-ico.ok,
body.theme-tavern .c-ico.mid,
body.theme-tavern .c-ico.drv,
body.theme-tavern .verdict-card .rwatch-link { color:#0b0d17; }
body.theme-tavern .v-emblem.SUPPORTED { box-shadow:0 0 18px rgba(34,211,238,.32); }
body.theme-tavern .v-emblem.REFUTED { box-shadow:0 0 18px rgba(239,68,68,.35); }
body.theme-tavern .verdict-card.SUPPORTED {
  background:linear-gradient(180deg, rgba(34,211,238,.13) 0%, #131726 60%);
  box-shadow:0 0 0 1px var(--ok-line), 0 8px 28px rgba(0,0,0,.45); }
body.theme-tavern .verdict-card.REFUTED {
  background:linear-gradient(180deg, rgba(239,68,68,.16) 0%, #131726 60%);
  box-shadow:0 0 0 1px var(--bad-line), 0 8px 28px rgba(0,0,0,.45); }
body.theme-tavern .fcard { background:#131726; box-shadow:0 0 0 1px var(--line); }
body.theme-tavern .fcard.f-drv { background:#18162b; box-shadow:0 0 0 1.5px var(--drv-line); }
body.theme-tavern .fcard.f-mid { background:#1d1a1c; box-shadow:0 0 0 1.5px var(--mid-line); }
body.theme-tavern .fcard.f-bad { background:#21141c; box-shadow:0 0 0 1.8px var(--bad); }
body.theme-tavern .mapwrap { background:#0f1220; border-color:var(--line); }
body.theme-tavern svg .ico-fg { stroke:#0b0d17; }
body.theme-tavern svg .ico-fill { fill:#0b0d17; }
body.theme-tavern svg .n-dead .ico-fg,
body.theme-tavern svg .n-hole .ico-fg,
body.theme-tavern svg .schip.so .ico-fg { stroke:#ffffff; }
body.theme-tavern svg .pill-ok .pill-tx,
body.theme-tavern svg .pill-linch .pill-tx { fill:#0b0d17; }
body.theme-tavern svg .e-need:not(.e-dead) { stroke:#64748b; }
"""

# Surviving the Singularity (Material Independence Edition: Technical Brutalist):
# Zero border-radius, hard amber/blue offset shadows, #020617 void slate, #f59e0b amber,
# #10b981 emerald verified, #3b82f6 tactical blue computed, #ef4444 crimson broken.
_STS_VARS = """
:root {
  --ink:#f1f5f9; --ink2:#dde4ef; --paper:#020617; --card:#0f172a;
  --surface:#1e293b; --line:rgba(241,245,249,.16); --muted:#94a3b8;
  --accent:#f59e0b; --accent-soft:rgba(245,158,11,.14); --accent-line:#f59e0b;
  --ok:#10b981; --ok-soft:rgba(16,185,129,.14); --ok-line:#10b981;
  --bad:#ef4444; --bad-soft:rgba(239,68,68,.16); --bad-line:#ef4444;
  --mid:#fbbf24; --mid-soft:rgba(251,191,36,.14); --mid-line:#f59e0b;
  --drv:#3b82f6; --drv-soft:rgba(59,130,246,.16); --drv-line:#3b82f6;
  --shadow:4px 4px 0 rgba(241,245,249,.12);
  --sans:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
  --mono:'JetBrains Mono','Courier New',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
"""

_STS_CSS = _STS_VARS + """
@media (prefers-color-scheme: dark) {
  :root {
    --ink:#f1f5f9; --ink2:#dde4ef; --paper:#020617; --card:#0f172a;
    --surface:#1e293b; --line:rgba(241,245,249,.16); --muted:#94a3b8;
    --accent:#f59e0b; --accent-soft:rgba(245,158,11,.14); --accent-line:#f59e0b;
    --ok:#10b981; --ok-soft:rgba(16,185,129,.14); --ok-line:#10b981;
    --bad:#ef4444; --bad-soft:rgba(239,68,68,.16); --bad-line:#ef4444;
    --mid:#fbbf24; --mid-soft:rgba(251,191,36,.14); --mid-line:#f59e0b;
    --drv:#3b82f6; --drv-soft:rgba(59,130,246,.16); --drv-line:#3b82f6;
  }
}
body.theme-sts { background:var(--paper); color:var(--ink); }
body.theme-sts .brand { color:var(--accent); font-family:var(--mono); letter-spacing:.12em; }
body.theme-sts header.top { background:rgba(2,6,23,.94); border-bottom:1px solid rgba(241,245,249,.18); }
body.theme-sts .verdict-card,
body.theme-sts .v-emblem,
body.theme-sts .chip,
body.theme-sts .fcard,
body.theme-sts .c-ico,
body.theme-sts .mapwrap,
body.theme-sts .rwatch-link,
body.theme-sts .card,
body.theme-sts .stat,
body.theme-sts .capbar,
body.theme-sts .rctrl,
body.theme-sts .rctrl button,
body.theme-sts header.top button,
body.theme-sts details,
body.theme-sts details summary,
body.theme-sts .badge,
body.theme-sts .tag,
body.theme-sts .pill,
body.theme-sts .meta-pill,
body.theme-sts .rplay-btn,
body.theme-sts .fmore,
body.theme-sts .squote { border-radius:0 !important; }
body.theme-sts .chip.SUPPORTED,
body.theme-sts .chip.UNDECIDED,
body.theme-sts .v-emblem.SUPPORTED,
body.theme-sts .v-emblem.UNDECIDED,
body.theme-sts .c-ico.ok,
body.theme-sts .c-ico.mid,
body.theme-sts .verdict-card .rwatch-link { color:#020617; }
body.theme-sts .v-emblem.REFUTED,
body.theme-sts .c-ico.bad,
body.theme-sts .c-ico.drv { color:#ffffff; }
body.theme-sts .verdict-card.SUPPORTED {
  background:linear-gradient(180deg, rgba(16,185,129,.12) 0%, #0f172a 58%);
  border:1.5px solid var(--ok);
  box-shadow:4px 4px 0 var(--ok); }
body.theme-sts .verdict-card.REFUTED {
  background:linear-gradient(180deg, rgba(239,68,68,.15) 0%, #0f172a 58%);
  border:1.5px solid var(--bad);
  box-shadow:4px 4px 0 var(--bad); }
body.theme-sts .verdict-card.UNDECIDED {
  background:linear-gradient(180deg, rgba(245,158,11,.13) 0%, #0f172a 58%);
  border:1.5px solid var(--accent);
  box-shadow:4px 4px 0 var(--accent); }
body.theme-sts .verdict-card .rwatch-link {
  background:var(--accent); border:1px solid var(--accent);
  box-shadow:3px 3px 0 rgba(241,245,249,.22); font-family:var(--mono); }
body.theme-sts .fcard {
  background:#0f172a; border:1px solid rgba(241,245,249,.16);
  box-shadow:3px 3px 0 rgba(241,245,249,.12); }
body.theme-sts .fcard.f-drv {
  background:#0d1a33; border:1.5px solid var(--drv);
  box-shadow:3px 3px 0 var(--drv); }
body.theme-sts .fcard.f-mid {
  background:#1c170b; border:1.5px solid var(--accent);
  box-shadow:3px 3px 0 var(--accent); }
body.theme-sts .fcard.f-bad {
  background:#200e14; border:1.5px solid var(--bad);
  box-shadow:3px 3px 0 var(--bad); }
body.theme-sts .mapwrap {
  background:#0a1020; border:1px solid rgba(241,245,249,.18);
  box-shadow:4px 4px 0 rgba(241,245,249,.1); }
body.theme-sts .capbar {
  background:#0f172a; border:1px solid rgba(241,245,249,.18);
  border-left:3px solid var(--accent); }
body.theme-sts svg .node rect,
body.theme-sts svg .schip rect,
body.theme-sts svg .pill rect { rx:0; ry:0; }
body.theme-sts svg .ico-fg { stroke:#020617; }
body.theme-sts svg .ico-fill { fill:#020617; }
body.theme-sts svg .n-drv .ico-fg,
body.theme-sts svg .n-dead .ico-fg,
body.theme-sts svg .n-hole .ico-fg,
body.theme-sts svg .schip.so .ico-fg { stroke:#ffffff; }
body.theme-sts svg .pill-ok .pill-tx,
body.theme-sts svg .pill-linch .pill-tx { fill:#020617; }
body.theme-sts svg .e-need:not(.e-dead) { stroke:#64748b; }
"""


def _resolve_theme(state, theme=None):
    t = (theme or (state.get("meta") or {}).get("theme") or "default").strip().lower()
    if t in ("tavern", "sts"):
        return t
    return "default"


def _theme_config(th):
    if th == "tavern":
        return {
            "css": _TAVERN_CSS,
            "bcls": " class='theme-tavern'",
            "brand": "TREASURE TAVERN",
            "replay_brand": "TREASURE TAVERN · LEDGER",
            "title_fmt": "Treasure Tavern Ledger: %s",
            "bg": "#0b0d17",
            "math_color": "purple",
            "svg_css": (
                _TAVERN_VARS + _SVG_CSS
                + "\nsvg .ico-fg { stroke:#0b0d17; } svg .ico-fill { fill:#0b0d17; }"
                + "\nsvg .n-dead .ico-fg, svg .n-hole .ico-fg, svg .schip.so .ico-fg { stroke:#fff; }"
                + "\nsvg .pill-ok .pill-tx, svg .pill-linch .pill-tx { fill:#0b0d17; }"
                + "\nsvg .e-need:not(.e-dead) { stroke:#64748b; }"
                + "\nsvg .maplegend { fill:var(--muted); font-family:var(--mono); font-size:10px; }\n"
            ),
        }
    if th == "sts":
        return {
            "css": _STS_CSS,
            "bcls": " class='theme-sts'",
            "brand": "STS · LEDGER",
            "replay_brand": "STS · CLAIM LEDGER",
            "title_fmt": "Surviving the Singularity Ledger: %s",
            "bg": "#020617",
            "math_color": "blue",
            "svg_css": (
                _STS_VARS + _SVG_CSS
                + "\nsvg .node rect, svg .schip rect, svg .pill rect { rx:0; ry:0; }"
                + "\nsvg .ico-fg { stroke:#020617; } svg .ico-fill { fill:#020617; }"
                + "\nsvg .n-drv .ico-fg, svg .n-dead .ico-fg, svg .n-hole .ico-fg, svg .schip.so .ico-fg { stroke:#fff; }"
                + "\nsvg .pill-ok .pill-tx, svg .pill-linch .pill-tx { fill:#020617; }"
                + "\nsvg .e-need:not(.e-dead) { stroke:#64748b; }"
                + "\nsvg .maplegend { fill:var(--muted); font-family:var(--mono); font-size:10px; }\n"
            ),
        }
    return {
        "css": "",
        "bcls": "",
        "brand": "CLAIMGROUND",
        "replay_brand": "CLAIMGROUND REPLAY",
        "title_fmt": "claimground: %s",
        "bg": "#f8fafc",
        "math_color": "purple",
        "svg_css": _MAP_LIGHT_CSS,
    }

_JS = """
async function copyText(ta, btn, label) {
  try { await navigator.clipboard.writeText(ta.value); }
  catch (e) { ta.select(); document.execCommand('copy'); }
  btn.textContent = 'copied';
  setTimeout(() => { btn.textContent = label; }, 1400);
}
const cb = document.getElementById('copybtn');
if (cb) cb.addEventListener('click', () =>
  copyText(document.getElementById('copytext'), cb, cb.dataset.label || 'copy text'));
document.querySelectorAll('.pcopy').forEach(btn =>
  btn.addEventListener('click', () =>
    copyText(document.getElementById(btn.dataset.target), btn, 'copy')));

// hover layer: light a claim's full chain of custody, dim the rest
const map = document.querySelector('.mapwrap svg');
if (map) {
  const par = {}, kids = {};
  const edges = Array.from(map.querySelectorAll('path[data-kind]'));
  const grounds = edges.filter(e => e.dataset.kind === 'ground');
  edges.forEach(e => {
    if (e.dataset.kind === 'ground') return;
    (par[e.dataset.to] = par[e.dataset.to] || []).push(e.dataset.from);
    (kids[e.dataset.from] = kids[e.dataset.from] || []).push(e.dataset.to);
  });
  const items = Array.from(map.querySelectorAll('a[data-id]'));
  function walk(id, rel, s) {
    if (s.has(id)) return;
    s.add(id);
    (rel[id] || []).forEach(n => walk(n, rel, s));
  }
  function litSet(id, isChip) {
    const s = new Set();
    if (isChip) {
      s.add(id);
      grounds.forEach(g => {
        if (g.dataset.to === id) walk(g.dataset.from, par, s);
      });
    } else {
      const up = new Set(), down = new Set();
      walk(id, par, up);
      walk(id, kids, down);
      up.forEach(x => s.add(x));
      down.forEach(x => s.add(x));
    }
    grounds.forEach(g => { if (s.has(g.dataset.from)) s.add(g.dataset.to); });
    return s;
  }
  function apply(s) {
    map.classList.add('has-hover');
    items.forEach(el => el.classList.toggle('dim', !s.has(el.dataset.id)));
    edges.forEach(e => e.classList.toggle('dim',
      !(s.has(e.dataset.from) && s.has(e.dataset.to))));
  }
  function clear() {
    map.classList.remove('has-hover');
    items.forEach(el => el.classList.remove('dim'));
    edges.forEach(e => e.classList.remove('dim'));
  }
  items.forEach(el => {
    el.addEventListener('mouseenter', () => {
      if (window.__cgReplay) return;
      apply(litSet(el.dataset.id, el.classList.contains('mapchip')));
    });
    el.addEventListener('mouseleave', clear);
  });
}

// ---- replay engine: the map builds itself, narrated from the trail ----
const rroot = document.getElementById('replayroot');
if (typeof TIMELINE !== 'undefined' && map && rroot) {
  const T = TIMELINE;
  const rels = Array.from(map.querySelectorAll(
    '[id^="mn-"],[id^="mc-"],[id^="me-"],[id^="mg-"],[id^="md-"]'));
  const RSTRIP = ['live','walled','so','dead','n-live','n-hole','n-dead',
                  'e-dead','n-linch','n-eval'];
  const capbar = document.getElementById('capbar');
  const rlog = document.getElementById('rlog');
  const rscrub = document.getElementById('rscrub');
  const rstep = document.getElementById('rstep');
  const rplay = document.getElementById('rplay');
  const rpause = document.getElementById('rpause');
  let ri = -1, rt = null;
  const escd = s => { const d = document.createElement('div');
    d.textContent = s; return d.innerHTML; };
  function capTone(st) {
    if (st.k === 'BROKEN' || st.k === 'HOLE' || st.k === 'GATE'
        || (st.k === 'GROUND' && st.cap.includes('SAYS_OTHERWISE'))
        || (st.k === 'VERDICT' && st.cap.startsWith('REFUTED'))) return 'cap-bad';
    if (st.k === 'CLOSE' || st.k === 'ACCEPT' || st.k === 'COMPOSE'
        || (st.k === 'GROUND' && st.cap.includes('LIVE'))
        || (st.k === 'VERDICT' && st.cap.startsWith('SUPPORTED'))) return 'cap-ok';
    if (st.k === 'COMPUTE') return 'cap-drv';
    if (st.k === 'ATTACK' || st.k === 'VERDICT'
        || (st.k === 'GROUND' && st.cap.includes('WALLED'))) return 'cap-mid';
    return '';
  }
  function drawCap(st) {
    const pct = T.length ? Math.round(((ri + 1) / T.length) * 100) : 100;
    capbar.className = 'capbar ' + capTone(st);
    capbar.innerHTML =
      '<div class="cap-head"><span class="ek">' + escd(st.k) + '</span>' +
      '<span class="ecnt">' + (ri + 1) + ' / ' + T.length + '</span></div>' +
      '<div class="ecap">' + escd(st.cap) + '</div>' +
      '<div class="cprog" style="width:' + pct + '%"></div>';
  }
  function hud(st, instant) {
    rscrub.value = ri;
    rstep.textContent = (ri + 1) + ' / ' + T.length;
    if (instant) { drawCap(st); return; }
    capbar.classList.add('capfade');
    setTimeout(() => { drawCap(st); }, 120);
  }
  function paint(st) {
    st.show.forEach(id => { const el = document.getElementById(id);
      if (el) el.classList.remove('fut'); });
    st.cls.forEach(([id, c]) => { const el = document.getElementById(id);
      if (el) { el.classList.remove('fut'); el.classList.add(c); } });
    rlog.innerHTML += '<div><b>' + st.k + '</b>' + escd(st.cap) + '</div>';
  }
  function focusNow(st) {
    rels.forEach(el => el.classList.remove('now'));
    st.focus.forEach(id => { const el = document.getElementById(id);
      if (el) el.classList.add('now'); });
  }
  function forward() {
    if (ri >= T.length - 1) return false;
    ri++;
    paint(T[ri]); focusNow(T[ri]); hud(T[ri], false);
    rlog.scrollTo({ top: rlog.scrollHeight, behavior: 'smooth' });
    return true;
  }
  function bulkTo(n) {   // instant jump; suppress the transition storm
    map.classList.add('noanim');
    rels.forEach(el => { el.classList.add('fut');
      el.classList.remove('now');
      RSTRIP.forEach(c => el.classList.remove(c)); });
    rlog.innerHTML = '';
    ri = -1;
    for (let s = 0; s <= n; s++) { ri = s; paint(T[s]); }
    if (n >= 0) { focusNow(T[n]); hud(T[n], true); }
    map.getBoundingClientRect();
    map.classList.remove('noanim');
    rlog.scrollTop = rlog.scrollHeight;
  }
  function dwell(st) {
    const sp = +document.getElementById('rspeed').value;
    return sp + Math.min(2400, st.cap.length * 14) * (sp / 900);
  }
  function loop() {
    if (!forward()) { stopPlay(); return; }
    rt = setTimeout(loop, dwell(T[ri]));
  }
  function startPlay() { stopPlay(); rpause.textContent = 'pause';
    rt = setTimeout(loop, 250); }
  function stopPlay() { if (rt) clearTimeout(rt); rt = null;
    rpause.textContent = 'play'; }
  window.__cgReplay = false;
  function enter() { window.__cgReplay = true;
    rroot.classList.add('replaying');
    rplay.textContent = 'exit replay';
    bulkTo(-1); startPlay(); }
  function exit() { stopPlay(); window.__cgReplay = false;
    rroot.classList.remove('replaying');
    rplay.textContent = 'replay the run';
    bulkTo(T.length - 1);
    rels.forEach(el => el.classList.remove('now')); }
  rplay.addEventListener('click',
    () => window.__cgReplay ? exit() : enter());
  rpause.addEventListener('click', () => rt ? stopPlay() : startPlay());
  document.getElementById('rprev').addEventListener('click',
    () => { stopPlay(); if (ri > 0) bulkTo(ri - 1); });
  document.getElementById('rnext').addEventListener('click',
    () => { stopPlay(); forward(); });
  rscrub.addEventListener('input',
    () => { stopPlay(); bulkTo(+rscrub.value); });
  const rw = document.getElementById('rwatch');
  if (rw) rw.addEventListener('click',
    () => { if (!window.__cgReplay) enter(); });
  const hstep = location.hash.match(/step=(\\d+|end)/);
  const hframe = location.hash.includes('frame');
  if (hframe) rroot.classList.add('framemode');
  if (typeof CG_AUTOPLAY !== 'undefined'
      || location.hash.includes('replay') || hstep) {
    window.__cgReplay = true;
    rroot.classList.add('replaying');
    rplay.textContent = 'exit replay';
    if (hstep) bulkTo(hstep[1] === 'end' ? T.length - 1
                      : Math.min(+hstep[1], T.length - 1));
    else { bulkTo(-1); startPlay(); }
  }
}
"""


def _esc(s):
    return html.escape(str(s), quote=True)


_BADGE_CLS = {"LIVE": "live", "DEAD": "dead", "SAYS_OTHERWISE": "so",
              "WALLED": "walled"}


def _grade_badges(state, cid):
    # each grounding badge links to its source row; quote rides as a tooltip
    out = []
    if is_computed(state, cid):
        n = node(state, cid)
        deriv = n.get("derivation") or {}
        inputs = computed_inputs(state, cid)
        formula = deriv.get("formula", "")
        has_expr, val, err = computed_eval(state, cid)
        if has_expr and (err is not None or val is False):
            cls = "so"
            res_tag = " [ERR: %s]" % err if err is not None else " [FALSE]"
        else:
            cls = "live" if _live_grounded(state, cid) else "computed"
            res_tag = (" [%s]" % val) if has_expr else ""
        short_f = formula if len(formula) <= 52 else formula[:49] + "..."
        tip = formula + ((" | expr: " + deriv["expr"]) if deriv.get("expr") else "")
        out.append('<span class="badge %s" title="%s">COMPUTED: %s%s</span>'
                   % (cls, _esc(tip), _esc(short_f), _esc(res_tag)))
        for inp in inputs:
            out.append('<a class="badge computed" href="#claim-%s">from %s</a>'
                       % (_esc(inp), _esc(inp)))
    for e in ground_edges(state, cid):
        g = latest_grade(state, e["source"], cid) or "ungraded"
        cls = _BADGE_CLS.get(g, "dead")
        tip = (' title="%s"' % _esc(e["quote"])) if e.get("quote") else ""
        out.append('<a class="badge %s" href="#src-%s"%s>%s @ %s: %s</a>'
                   % (cls, _esc(e["source"]), tip, _esc(e["source"]),
                      _esc(e["locator"]), _esc(g)))
    for h in state["holes"]:
        if h["claim"] == cid:
            why = h["why"] if len(h["why"]) <= 60 else h["why"][:57] + "..."
            out.append('<span class="badge hole" title="%s">HOLE: %s</span>'
                       % (_esc(h["why"]), _esc(why)))
    src = _contradicted(state, cid)
    if src:
        out.append('<a class="badge so" href="#src-%s">%s says otherwise</a>'
                   % (_esc(src), _esc(src)))
    return "".join(out)


def _ico(name, size=14):
    """Crisp inline vector icon (works offline, in print, and across OS fonts)."""
    paths = {
        "check": '<path d="M3.2 8.4L6.4 11.6L12.8 4.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>',
        "x": '<path d="M4.2 4.2L11.8 11.8M11.8 4.2L4.2 11.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>',
        "eq": '<path d="M3.5 6H12.5M3.5 10H12.5" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>',
        "bolt": '<path d="M9.2 1.8L3.6 9H8L6.8 14.2L12.4 7H8L9.2 1.8Z" fill="currentColor"/>',
        "lock": '<rect x="3.5" y="7" width="9" height="6.8" rx="1.8" stroke="currentColor" stroke-width="1.9"/><path d="M5.5 7V5.2a2.5 2.5 0 015 0V7" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/>',
        "play": '<path d="M4.5 3L13 8L4.5 13V3Z" fill="currentColor"/>',
        "chev": '<path d="M4.5 6.2L8 9.8L11.5 6.2" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
        "arrow": '<path d="M8 1.5V13.5M4 9.5L8 14L12 9.5" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>',
        "open": '<circle cx="8" cy="8" r="4.5" stroke="currentColor" stroke-width="2.1"/>',
    }
    p = paths.get(name, paths["open"])
    return ('<svg width="%d" height="%d" viewBox="0 0 16 16" fill="none" '
            'aria-hidden="true">%s</svg>' % (size, size, p))


def _svg_ico(cx, cy, r, kind):
    """Crisp circular vector emblem inside an SVG card or source chip."""
    s = r / 11.0
    tx = cx - 8.0 * s
    ty = cy - 8.0 * s
    if kind == "check":
        glyph = '<path class="ico-fg" d="M3.4 8.4L6.6 11.5L12.7 4.9"/>'
    elif kind == "x":
        glyph = '<path class="ico-fg" d="M4.4 4.4L11.6 11.6M11.6 4.4L4.4 11.6"/>'
    elif kind == "eq":
        glyph = '<path class="ico-fg" d="M3.8 6H12.2M3.8 10H12.2"/>'
    elif kind == "bolt":
        glyph = '<path class="ico-fill" d="M9.1 2L3.8 9H7.9L6.9 14L12.2 7H8.1L9.1 2Z"/>'
    elif kind == "lock":
        glyph = ('<rect class="ico-fg" x="4" y="7.2" width="8" height="6" rx="1.5"/>'
                 '<path class="ico-fg" d="M5.8 7.2V5.5a2.2 2.2 0 014.4 0v1.7"/>')
    else:
        glyph = '<circle class="ico-fg" cx="8" cy="8" r="3.6"/>'
    return ('<g class="ico-g">'
            '<circle class="ico-bg" cx="%.1f" cy="%.1f" r="%.1f"/>'
            '<g transform="translate(%.1f %.1f) scale(%.3f)">%s</g></g>'
            % (cx, cy, r, tx, ty, s, glyph))


def _claim_visual_meta(state, cid, is_attack=False, vcheck_map=None):
    """Return (tone, icon_name, short_sub_html, card_cls) for a claim card."""
    vcheck_map = vcheck_map or {}
    holed = {h["claim"] for h in state["holes"]}
    src_map = {s["id"]: s.get("ref", "") for s in state["sources"]}

    if cid in holed:
        why = next((h["why"] for h in state["holes"] if h["claim"] == cid), "ungroundable")
        return "bad", "x", '<span class="c-src bad">Hole: %s</span>' % _esc(_clip_line(why, 58)), "f-bad"

    contra = _contradicted(state, cid)
    if contra:
        sref = _short_source_ref(src_map.get(contra, contra), max_chars=28)
        return "bad", "x", '<span class="c-src bad">%s contradicts this</span>' % _esc(sref), "f-bad"

    if is_computed(state, cid):
        has_expr, val, err = computed_eval(state, cid)
        lp = state["linchpin"][-1] if state["linchpin"] else None
        key_lbl = "Key math" if cid == lp else "Computed"
        if has_expr and (err is not None or val is False):
            tag = "error" if err is not None else "False"
            return "bad", "x", '<span class="c-src bad">%s · %s</span>' % (key_lbl, _esc(tag)), "f-bad"
        if has_expr:
            return "drv", "eq", '<span class="c-src drv">%s · %s</span>' % (key_lbl, _esc(val)), "f-drv"
        return "drv", "eq", '<span class="c-src drv">%s · from %s</span>' % (key_lbl, _esc(", ".join(computed_inputs(state, cid)))), "f-drv"

    ges = ground_edges(state, cid)
    if is_attack:
        att_src = ""
        if ges:
            s0 = ges[0]["source"]
            att_src = " · " + _short_source_ref(src_map.get(s0, s0), max_chars=24)
        # check if attack is answered (target still grounded)
        targets = [e["src"] for e in state["edges"] if e["kind"] == "attack" and e["dst"] == cid]
        fg_a = fully_grounded(state, cid)
        answered = fg_a and all(fully_grounded(state, t) for t in targets)
        if fg_a and not answered:
            return "bad", "bolt", '<span class="c-src bad">Unanswered%s</span>' % _esc(att_src), "f-bad"
        if answered:
            return "mid", "bolt", '<span class="c-src ok">Handled%s</span>' % _esc(att_src), "f-mid"
        return "mid", "bolt", '<span class="c-src mid">Not yet grounded%s</span>' % _esc(att_src), "f-mid"

    if ges:
        live = [e for e in ges if latest_grade(state, e["source"], cid) == "LIVE"]
        if live:
            e0 = live[0]
            sref = _short_source_ref(src_map.get(e0["source"], e0["source"]), max_chars=28)
            vc = vcheck_map.get((e0["source"], cid))
            extra = " · bytes verified" if (vc and vc.get("ok")) else ""
            if len(live) > 1:
                extra = " (+%d more)" % (len(live) - 1) + extra
            return "ok", "check", '<span class="c-src ok">%s%s</span>' % (_esc(sref), extra), ""
        walled = [e for e in ges if latest_grade(state, e["source"], cid) == "WALLED"]
        if walled:
            sref = _short_source_ref(src_map.get(walled[0]["source"], walled[0]["source"]), max_chars=28)
            return "mid", "lock", '<span class="c-src mid">%s · walled</span>' % _esc(sref), "f-mid"
        e0 = ges[0]
        g0 = latest_grade(state, e0["source"], cid) or "ungraded"
        sref = _short_source_ref(src_map.get(e0["source"], e0["source"]), max_chars=28)
        return "open", "open", '<span class="c-src">%s · %s</span>' % (_esc(sref), _esc(g0.lower())), ""

    kids = need_children(state, cid)
    if kids:
        res = try_close(state)
        if res[0] == "CLOSED":
            return "ok", "check", '<span class="c-src ok">%d premises verified</span>' % len(kids), ""
        if res[0] == "BROKEN":
            return "bad", "x", '<span class="c-src bad">Broken at %s</span>' % _esc(res[1]), "f-bad"
        return "open", "open", '<span class="c-src">Needs %d premise%s</span>' % (len(kids), "" if len(kids) == 1 else "s"), ""
    return "open", "open", '<span class="c-src">Ungrounded</span>', ""


def _flow_card_html(state, cid, is_attack=False, _seen=None, vcheck_map=None):
    seen = set() if _seen is None else _seen
    if cid in seen:
        return ('<div class="fcard"><div class="fcard-static">'
                '<span class="cid">%s</span> (cycle)</div></div>' % _esc(cid))
    branch = seen | {cid}
    n = node(state, cid)
    tone, ico_name, sub_html, fcls = _claim_visual_meta(
        state, cid, is_attack=is_attack, vcheck_map=vcheck_map)

    lp = state["linchpin"][-1] if state["linchpin"] else None
    badges = ""
    if is_attack:
        badges += '<span class="badge attack">COUNTER</span>'
    if cid == lp:
        badges += '<span class="badge linch">LINCHPIN</span>'
    badges += _grade_badges(state, cid)

    quotes_html = []
    for e in ground_edges(state, cid):
        if e.get("quote"):
            quotes_html.append('<blockquote>"%s"</blockquote>' % _esc(e["quote"]))
    detail_inner = ('<div class="meta">claim %s</div>' % _esc(cid)
                    + ('<div class="badge-row">%s</div>' % badges if badges else "")
                    + "".join(quotes_html))

    kids_need = need_children(state, cid)
    kids_att = attackers_of(state, cid)
    sub_cards = []
    for k in kids_need:
        sub_cards.append(_flow_card_html(state, k, False, branch, vcheck_map))
    for a in kids_att:
        sub_cards.append(_flow_card_html(state, a, True, branch, vcheck_map))
    nested = ('<div class="fcard-sub">%s</div>' % "".join(sub_cards)) if sub_cards else ""

    return (
        '<div class="fcard %s" id="claim-%s">'
        '<details><summary>'
        '<span class="c-ico %s">%s</span>'
        '<div class="c-main"><div class="c-title">%s</div>'
        '<div class="c-sub">%s<span class="chev">%s</span></div></div>'
        '</summary>'
        '<div class="fcard-body">%s</div></details>%s</div>'
        % (fcls, _esc(cid), tone, _ico(ico_name, 14), _esc(n["text"]),
           sub_html, _ico("chev", 14), detail_inner, nested))


def _proof_flow_html(state, close_res, vcheck_map=None):
    """Glanceable vertical directional proof flow (root is the hero above)."""
    if not state["nodes"]:
        return ""
    root_id = state["nodes"][0]["id"]
    kids = need_children(state, root_id)
    attacks = attackers_of(state, root_id)

    # On BROKEN runs, spotlight the failure path first and fold passing premises
    if close_res[0] == "BROKEN":
        dead_cid = close_res[1]
        need_par = {e["dst"]: e["src"] for e in state["edges"] if e["kind"] == "need"}
        dead_chain = {dead_cid}
        cur = dead_cid
        while cur in need_par and need_par[cur] not in dead_chain:
            dead_chain.add(need_par[cur])
            cur = need_par[cur]

        bad_cards, ok_cards = [], []
        for k in kids:
            card = _flow_card_html(state, k, False, {root_id}, vcheck_map)
            if k in dead_chain:
                bad_cards.append(card)
            else:
                ok_cards.append(card)
        for a in attacks:
            card = _flow_card_html(state, a, True, {root_id}, vcheck_map)
            if a in dead_chain:
                bad_cards.append(card)
            else:
                ok_cards.append(card)
        if not bad_cards and dead_cid != root_id and node(state, dead_cid):
            bad_cards.append(_flow_card_html(state, dead_cid, False, {root_id}, vcheck_map))

        out = ['<div class="flow-arrow bad">%s<span>Broke here</span></div>'
               % _ico("arrow", 15)]
        out.append('<div class="flow-stack">%s</div>' % "".join(bad_cards))
        if ok_cards:
            out.append(
                '<details class="muted-group"><summary>'
                '<span>%d other premise%s checked</span>'
                '<span class="chev">%s</span></summary>'
                '<div class="flow-stack">%s</div></details>'
                % (len(ok_cards), "" if len(ok_cards) == 1 else "s",
                   _ico("chev", 14), "".join(ok_cards)))
        return "".join(out)

    # SUPPORTED or UNDECIDED: clean vertical flow with directional arrows
    out = []
    if kids:
        lbl = "Why it holds" if close_res[0] == "CLOSED" else "Premises"
        out.append('<div class="flow-arrow">%s<span>%s</span></div>'
                   % (_ico("arrow", 15), lbl))
        out.append('<div class="flow-stack">%s</div>'
                   % "".join(_flow_card_html(state, k, False, {root_id}, vcheck_map)
                             for k in kids))
    if attacks:
        out.append('<div class="flow-arrow mid">%s<span>Counter checked</span></div>'
                   % _ico("arrow", 15))
        out.append('<div class="flow-stack">%s</div>'
                   % "".join(_flow_card_html(state, a, True, {root_id}, vcheck_map)
                             for a in attacks))
    return "".join(out)


def _tree_text(state, cid, indent=0, is_attack=False, _seen=None):
    seen = set() if _seen is None else _seen
    if cid in seen:
        return ["%s- %s (cycle)" % ("  " * indent, cid)]
    branch = seen | {cid}
    lp = state["linchpin"][-1] if state["linchpin"] else None
    marks = []
    if is_attack:
        marks.append("ATTACK")
    if cid == lp:
        marks.append("LINCHPIN")
    if is_computed(state, cid):
        deriv = node(state, cid).get("derivation") or {}
        has_expr, val, err = computed_eval(state, cid)
        ev = (" [ERR: %s]" % err if err is not None else " [%s]" % val) if has_expr else ""
        marks.append("COMPUTED(%s): %s%s"
                     % (", ".join(computed_inputs(state, cid)),
                        deriv.get("formula", ""), ev))
    for e in ground_edges(state, cid):
        marks.append("%s @ %s: %s" % (e["source"], e["locator"],
                                      latest_grade(state, e["source"], cid) or "ungraded"))
    for h in state["holes"]:
        if h["claim"] == cid:
            marks.append("HOLE: %s" % h["why"])
    line = "%s- %s %s%s" % ("  " * indent, cid, node(state, cid)["text"],
                            ("  [" + "; ".join(marks) + "]") if marks else "")
    lines = [line]
    for k in need_children(state, cid):
        lines += _tree_text(state, k, indent + 1, False, branch)
    for a in attackers_of(state, cid):
        lines += _tree_text(state, a, indent + 1, True, branch)
    return lines


def _ground_edge_id(counts, cid, sid):
    key = (cid, sid)
    counts[key] = counts.get(key, 0) + 1
    return ("mg-%s-%s" % (cid, sid) if counts[key] == 1
            else "mg-%s-%s-%d" % (cid, sid, counts[key]))


def _wrap_lines(text, max_chars=31, max_lines=3):
    """Wrap text cleanly into at most max_lines lines without overflowing."""
    words_list = text.split()
    lines = []
    cur = ""
    while words_list and len(lines) < max_lines:
        w = words_list[0]
        if not cur:
            if len(w) > max_chars:
                lines.append(w[:max_chars - 1] + "\u2026")
                words_list.pop(0)
            else:
                cur = words_list.pop(0)
        elif len(cur) + 1 + len(w) <= max_chars:
            cur += " " + words_list.pop(0)
        else:
            if len(lines) == max_lines - 1:
                rem = cur + " " + " ".join(words_list)
                lines.append(rem[:max_chars - 1].rstrip(" ,;:-.") + "\u2026")
                return lines
            lines.append(cur)
            cur = ""
    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif words_list and lines:
        last = lines[-1]
        if not last.endswith("\u2026"):
            lines[-1] = last[:max_chars - 1].rstrip(" ,;:-.") + "\u2026"
    return lines


def _short_source_ref(ref, max_chars=23):
    s = re.sub(r"\s*\([^)]*\)", "", str(ref or "")).strip()
    if len(s) > max_chars:
        for sep in (" \u2014 ", " - ", ": ", ", "):
            if sep in s and len(s.split(sep, 1)[0]) >= 6:
                s = s.split(sep, 1)[0].strip()
                break
    if len(s) > max_chars:
        s = s[:max_chars - 1].rstrip(" ,;:-.") + "\u2026"
    return s


def _clip_line(text, max_chars):
    s = str(text or "").strip()
    if len(s) <= max_chars:
        return s
    return s[:max_chars - 1].rstrip(" ,;:-.") + "\u2026"


def _card_receipt(state, cid, dead_path, res, max_chars=34):
    """Short inline receipt footer for an SVG claim card so every box
    explains its proof or failure status without tracing source wires."""
    for h in state["holes"]:
        if h["claim"] == cid:
            return "rf-bad", _clip_line("Hole: " + h["why"], max_chars)
    contra = _contradicted(state, cid)
    if contra:
        return "rf-bad", _clip_line("%s says otherwise" % contra, max_chars)
    if is_computed(state, cid):
        inputs = computed_inputs(state, cid)
        ins = ", ".join(inputs)
        has_expr, val, err = computed_eval(state, cid)
        if has_expr and (err is not None or val is False):
            tag = "ERR" if err is not None else "FALSE"
            return "rf-bad", _clip_line("%s -> %s" % (ins, tag), max_chars)
        if has_expr:
            cls = "rf-ok" if _live_grounded(state, cid) else "rf-drv"
            return cls, _clip_line("%s -> %s" % (ins, val), max_chars)
        cls = "rf-ok" if _live_grounded(state, cid) else "rf-drv"
        return cls, _clip_line("from " + ins, max_chars)
    ges = ground_edges(state, cid)
    if ges:
        src_map = {s["id"]: s.get("ref", "") for s in state["sources"]}
        live_sids, walled_sids, other_sids = [], [], []
        for e in ges:
            sid = e["source"]
            g = latest_grade(state, sid, cid) or "UNGR"
            if g == "LIVE" and sid not in live_sids:
                live_sids.append(sid)
            elif g == "WALLED" and sid not in walled_sids:
                walled_sids.append(sid)
            elif sid not in other_sids:
                other_sids.append((sid, g))
        if live_sids:
            if len(live_sids) == 1:
                sid = live_sids[0]
                ref = _short_source_ref(src_map.get(sid, ""), max_chars=max(12, max_chars - 2))
                lbl = ref or (sid + " LIVE")
            else:
                lbl = ", ".join(live_sids) + " · LIVE"
            return "rf-ok", _clip_line(lbl, max_chars)
        if walled_sids:
            return "rf-mid", _clip_line("%s · WALLED" % ", ".join(walled_sids), max_chars)
        sid, g = other_sids[0]
        return "rf-muted", _clip_line("%s · %s" % (sid, g), max_chars)
    kids = need_children(state, cid)
    if res[0] == "BROKEN" and cid in dead_path:
        return "rf-bad", _clip_line("Broken at %s (%s)" % (res[1], res[2]), max_chars)
    if kids:
        if res[0] == "CLOSED":
            return "rf-ok", _clip_line("%d/%d premises hold" % (len(kids), len(kids)), max_chars)
        return "rf-muted", _clip_line("Needs %d premise%s" % (len(kids), "" if len(kids) == 1 else "s"), max_chars)
    return "rf-muted", "Ungrounded"


def _balanced_rows(items, max_per_row):
    if not items:
        return []
    n_rows = (len(items) + max_per_row - 1) // max_per_row
    q, r = divmod(len(items), n_rows)
    rows, idx = [], 0
    for i in range(n_rows):
        sz = q + (1 if i < r else 0)
        rows.append(items[idx:idx + sz])
        idx += sz
    return rows


def _svg_parts(state, links=True, compact=False):
    """Shared SVG body builder for the argument map with directional arrowheads,
    crisp vector status emblems, and clean non-crossing tiers for computed
    and counter claims."""
    if not state["nodes"]:
        return 0, 0, ""
    nids = {n["id"] for n in state["nodes"]}
    root = state["nodes"][0]["id"]
    attack_pairs = {(e["src"], e["dst"]) for e in state["edges"]
                    if e["kind"] == "attack"}
    attack_nodes = {d for _, d in attack_pairs}

    layer, order, queue = {root: 0}, [root], [root]
    kids_of = {}
    while queue:
        c = queue.pop(0)
        kids = need_children(state, c) + attackers_of(state, c)
        kids_of[c] = kids
        for k in kids + [inp for inp in computed_inputs(state, c) if inp in nids]:
            if k not in layer:
                layer[k] = layer[c] + 1
                order.append(k)
                queue.append(k)

    # Push computed claims strictly below their inputs so math arrows flow downward
    for _ in range(len(order)):
        changed = False
        for c in order:
            if is_computed(state, c):
                ins = [inp for inp in computed_inputs(state, c) if inp in layer]
                if ins:
                    want = max(layer[inp] for inp in ins) + 1
                    if layer[c] < want:
                        layer[c] = want
                        changed = True
        if not changed:
            break

    # In compact mobile mode, place root-attached counters cleanly on the last tier
    # along with any premises that support the counter beneath it
    if compact and attack_nodes:
        att_sub = set()
        for a in order:
            if a in attack_nodes and (root, a) in attack_pairs:
                stk = [a]
                while stk:
                    u = stk.pop()
                    if u in att_sub:
                        continue
                    att_sub.add(u)
                    for ch in need_children(state, u):
                        if ch in layer:
                            stk.append(ch)
        non_att_max = max((layer[c] for c in order if c not in att_sub), default=0)
        for a in order:
            if a in attack_nodes and (root, a) in attack_pairs:
                shift = max(0, (non_att_max + 1) - layer[a])
                if shift:
                    q2 = [a]
                    seen2 = set()
                    while q2:
                        u = q2.pop(0)
                        if u in seen2:
                            continue
                        seen2.add(u)
                        layer[u] += shift
                        for ch in need_children(state, u):
                            if ch in layer:
                                q2.append(ch)

    depth = max(layer.values()) + 1
    layers = [[c for c in order if layer[c] == i] for i in range(depth)]
    layers = [l for l in layers if l]

    if compact:
        NW, NH, GX, GY, ROW_GAP = 248, 112, 16, 42, 18
        SW, SH, SGX, SGY = 248, 46, 16, 10
        PAD_X, PAD_TOP = 16, 14
        max_claim_cols, max_src_cols = 2, 2
    else:
        NW, NH, GX, GY, ROW_GAP = 256, 104, 20, 50, 18
        SW, SH, SGX, SGY = 186, 46, 14, 10
        PAD_X, PAD_TOP = 24, 18
        max_claim_cols, max_src_cols = 4, 5

    layer_rows = [_balanced_rows(l, max_claim_cols) for l in layers]
    src_rows = _balanced_rows(state["sources"], max_src_cols)

    max_claim_w = max((len(r) * NW + max(len(r) - 1, 0) * GX
                       for rows in layer_rows for r in rows), default=NW)
    max_src_w = max((len(r) * SW + max(len(r) - 1, 0) * SGX
                     for r in src_rows), default=0)
    min_w = (2 * NW + GX) if compact else 540
    width = max(max_claim_w, max_src_w, min_w) + 2 * PAD_X

    pos, size = {}, {}
    tier_bounds = []
    cur_y = PAD_TOP
    for li, rows in enumerate(layer_rows):
        t_top = cur_y
        for ri, row in enumerate(rows):
            if len(row) == 1:
                cw = (width - 2 * PAD_X) if compact else min(width - 2 * PAD_X, 440)
                tlen = len(node(state, row[0])["text"])
                if li == 0:
                    ch = 116 if (compact and tlen > 75) else 98
                else:
                    ch = 104 if (compact and tlen > 75) else 94
            else:
                cw, ch = NW, NH
            row_w = len(row) * cw + max(len(row) - 1, 0) * GX
            x0 = (width - row_w) / 2.0
            for j, c in enumerate(row):
                pos[c] = (x0 + j * (cw + GX), cur_y)
                size[c] = (cw, ch)
            cur_y += ch + (ROW_GAP if ri < len(rows) - 1 else 0)
        tier_bounds.append((t_top, cur_y, layers[li]))
        if li < len(layer_rows) - 1:
            cur_y += GY

    # Sources shelf separated cleanly below claims
    spos = {}
    shelf_y = cur_y + (28 if compact else 36)
    if src_rows:
        sy = shelf_y + (22 if compact else 20)
        for ri, srow in enumerate(src_rows):
            row_w = len(srow) * SW + max(len(srow) - 1, 0) * SGX
            x0 = (width - row_w) / 2.0
            for j, s in enumerate(srow):
                spos[s["id"]] = (x0 + j * (SW + SGX), sy)
            sy += SH + (SGY if ri < len(src_rows) - 1 else 0)
        height = sy + 14
    else:
        height = cur_y + 18

    res = try_close(state)
    dead_path, dead_edges = set(), set()
    if res[0] == "BROKEN":
        need_par = {e["dst"]: e["src"] for e in state["edges"]
                    if e["kind"] == "need"}
        cur = res[1]
        dead_path.add(cur)
        while cur in need_par and need_par[cur] not in dead_path:
            dead_edges.add((need_par[cur], cur))
            dead_path.add(need_par[cur])
            cur = need_par[cur]

    defs = (
        '<defs>'
        '<filter id="cg-sh" x="-8%" y="-10%" width="116%" height="126%">'
        '<feDropShadow dx="0" dy="2" stdDeviation="3" '
        'flood-color="#0f172a" flood-opacity="0.08"/>'
        '</filter>'
        '<marker id="cg-arr-need" viewBox="0 0 10 10" refX="8.5" refY="5" '
        'markerWidth="6" markerHeight="6" orient="auto">'
        '<path d="M1 1.5L9 5L1 8.5z" fill="var(--muted)"/></marker>'
        '<marker id="cg-arr-derive" viewBox="0 0 10 10" refX="8.5" refY="5" '
        'markerWidth="6.5" markerHeight="6.5" orient="auto">'
        '<path d="M1 1.5L9 5L1 8.5z" fill="var(--drv)"/></marker>'
        '<marker id="cg-arr-attack" viewBox="0 0 10 10" refX="8.5" refY="5" '
        'markerWidth="6" markerHeight="6" orient="auto">'
        '<path d="M1 1.5L9 5L1 8.5z" fill="var(--mid)"/></marker>'
        '<marker id="cg-arr-dead" viewBox="0 0 10 10" refX="8.5" refY="5" '
        'markerWidth="6.5" markerHeight="6.5" orient="auto">'
        '<path d="M1 1.5L9 5L1 8.5z" fill="var(--bad)"/></marker>'
        '</defs>'
    )
    edge_parts = []
    mid_x = width / 2.0

    # Need & attack edges with real directional arrowheads
    for c, kids in kids_of.items():
        cw, ch = size[c]
        for k in kids:
            kw, kh = size[k]
            # Skip direct root->computed need line if computed already receives visible derive arrows from premises
            if compact and is_computed(state, k) and any(inp in pos for inp in computed_inputs(state, k)):
                # Still emit path (subtle) so replay/hover IDs remain intact
                x1, y1 = pos[c][0] + cw / 2.0, pos[c][1] + ch
                x2, y2 = pos[k][0] + kw / 2.0, pos[k][1] - 4
                cls = "e-need e-dead" if (c, k) in dead_edges else "e-need"
                d = ("M%.0f %.0f C %.0f %.0f, %.0f %.0f, %.0f %.0f "
                     "L %.0f %.0f C %.0f %.0f, %.0f %.0f, %.0f %.0f"
                     % (x1, y1, x1, y1 + 16, mid_x, y1 + 12, mid_x, y1 + 26,
                        mid_x, y2 - 20, mid_x, y2 - 8, x2, y2 - 14, x2, y2))
                edge_parts.append(
                    '<path id="me-%s-%s" d="%s" class="%s" style="opacity:%s" '
                    'data-kind="need" data-from="%s" data-to="%s">'
                    '<title>%s needs %s</title></path>'
                    % (_esc(c), _esc(k), d, cls,
                       "1" if (c, k) in dead_edges else ".22",
                       _esc(c), _esc(k), _esc(c), _esc(k)))
                continue

            x1, y1 = pos[c][0] + cw / 2.0, pos[c][1] + ch
            x2, y2 = pos[k][0] + kw / 2.0, pos[k][1] - 4
            atk = (c, k) in attack_pairs
            cls = "e-attack" if atk else "e-need"
            if (c, k) in dead_edges:
                cls += " e-dead"
            rel = "is attacked by" if atk else "needs"
            if compact and (y2 - y1) > GY + 24:
                d = ("M%.0f %.0f C %.0f %.0f, %.0f %.0f, %.0f %.0f "
                     "L %.0f %.0f C %.0f %.0f, %.0f %.0f, %.0f %.0f"
                     % (x1, y1, x1, y1 + 18, mid_x, y1 + 10, mid_x, y1 + 26,
                        mid_x, y2 - 18, mid_x, y2 - 6, x2, y2 - 14, x2, y2))
            else:
                dy = max(18.0, (y2 - y1) * 0.48)
                d = "M%.0f %.0f C %.0f %.0f, %.0f %.0f, %.0f %.0f" % (
                    x1, y1, x1, y1 + dy, x2, y2 - dy, x2, y2)
            edge_parts.append(
                '<path id="me-%s-%s" d="%s" class="%s" data-kind="%s" '
                'data-from="%s" data-to="%s">'
                '<title>%s %s %s</title></path>'
                % (_esc(c), _esc(k), d, cls,
                   "attack" if atk else "need", _esc(c), _esc(k),
                   _esc(c), rel, _esc(k)))

    # Computed derivation edges: arrow points FROM input INTO computed node!
    for c in order:
        if not is_computed(state, c):
            continue
        deriv = node(state, c).get("derivation") or {}
        formula = deriv.get("formula", "")
        valid_ins = [inp for inp in computed_inputs(state, c) if inp in pos]
        cw, ch = size[c]
        n_ins = len(valid_ins)
        for idx, inp in enumerate(valid_ins):
            iw, ih = size[inp]
            ix = pos[inp][0] + iw / 2.0
            iy_bot = pos[inp][1] + ih
            # Spread landing points cleanly across top of computed card
            spread = min(cw * 0.45, 70.0)
            off = ((idx - (n_ins - 1) / 2.0) * (spread / max(n_ins - 1, 1))) if n_ins > 1 else 0.0
            cx_top = pos[c][0] + cw / 2.0 + off
            cy_top = pos[c][1] - 4
            if pos[c][1] > pos[inp][1]:
                dy = max(18.0, (cy_top - iy_bot) * 0.5)
                d = "M%.0f %.0f C %.0f %.0f, %.0f %.0f, %.0f %.0f" % (
                    ix, iy_bot, ix, iy_bot + dy, cx_top, cy_top - dy, cx_top, cy_top)
            elif pos[c][1] == pos[inp][1]:
                mx = (ix + cx_top) / 2.0
                arch = 24 + idx * 14
                d = "M%.0f %.0f Q %.0f %.0f, %.0f %.0f" % (
                    ix, iy_bot, mx, iy_bot + arch, cx_top, pos[c][1] + ch + 3)
            else:
                dy = max(18.0, (pos[inp][1] - (pos[c][1] + ch)) * 0.5)
                d = "M%.0f %.0f C %.0f %.0f, %.0f %.0f, %.0f %.0f" % (
                    ix, pos[inp][1], ix, pos[inp][1] - dy,
                    cx_top, pos[c][1] + ch + dy, cx_top, pos[c][1] + ch + 4)
            tip = "%s computed from %s: %s" % (c, inp, formula)
            edge_parts.append(
                '<path id="md-%s-%s" d="%s" class="e-derive" '
                'data-kind="derive" data-from="%s" data-to="%s">'
                '<title>%s</title></path>'
                % (_esc(c), _esc(inp), d, _esc(c), _esc(inp), _esc(tip)))

    # Compact directional tier tags between tiers (NEEDS / = MATH / COUNTER)
    if compact and len(tier_bounds) > 1:
        for i in range(len(tier_bounds) - 1):
            _, y_end, _ = tier_bounds[i]
            y_next, _, next_nodes = tier_bounds[i + 1]
            mid_y = (y_end + y_next) / 2.0
            if all(is_computed(state, x) for x in next_nodes):
                tcls, tlbl, tw = "tier-tag-drv", "= MATH", 64
            elif all(x in attack_nodes for x in next_nodes):
                tcls, tlbl, tw = "tier-tag-mid", "COUNTER", 72
            else:
                tcls, tlbl, tw = "", "NEEDS", 58
            edge_parts.append(
                '<g class="tier-tag %s">'
                '<rect class="tier-tag-bg" x="%.0f" y="%.0f" width="%d" height="17" rx="8.5"/>'
                '<text class="tier-tag-tx" x="%.0f" y="%.0f" text-anchor="middle">%s</text>'
                '</g>' % (tcls, mid_x - tw / 2.0, mid_y - 9, tw, mid_x, mid_y + 3, tlbl))

    # Ground edges to source shelf
    gcounts = {}
    for e in state["edges"]:
        if e["kind"] != "ground":
            continue
        if e["claim"] not in pos or e["source"] not in spos:
            continue
        cw, ch = size[e["claim"]]
        x1, y1 = pos[e["claim"]][0] + cw / 2.0, pos[e["claim"]][1] + ch
        sx, sy = spos[e["source"]]
        x2, y2 = sx + SW / 2.0, sy
        g = latest_grade(state, e["source"], e["claim"])
        gcls = ("g-live" if g == "LIVE" else
                "g-so" if g == "SAYS_OTHERWISE" else "g-mid")
        tip = "%s grounds %s @ %s [%s]" % (e["source"], e["claim"],
                                           e["locator"], g or "ungraded")
        if e.get("quote"):
            tip += ' :: "%s"' % e["quote"]
        gid = _ground_edge_id(gcounts, e["claim"], e["source"])
        dy = max(22.0, (y2 - y1) * 0.45)
        edge_parts.append(
            '<path id="%s" d="M%.0f %.0f C %.0f %.0f, '
            '%.0f %.0f, %.0f %.0f" class="e-ground %s" '
            'data-kind="ground" data-from="%s" data-to="%s">'
            '<title>%s</title></path>'
            % (_esc(gid), x1, y1, x1, y1 + dy, x2, y2 - dy, x2, y2,
               gcls, _esc(e["claim"]), _esc(e["source"]), _esc(tip)))

    # Sources shelf divider
    shelf_parts = []
    if src_rows:
        shelf_parts.append(
            '<line x1="%d" y1="%.0f" x2="%d" y2="%.0f" class="shelf-line"/>'
            '<text x="%d" y="%.0f" class="shelf-lbl">SOURCES</text>'
            % (PAD_X, shelf_y, width - PAD_X, shelf_y, PAD_X, shelf_y + 13))

    # Foreground claim cards with crisp circular vector emblems
    node_parts = []
    holed = {h["claim"] for h in state["holes"]}
    lp = state["linchpin"][-1] if state["linchpin"] else None
    for c in order:
        x, y = pos[c]
        cw, ch = size[c]
        cls = "node"
        if c == root:
            cls += " n-root"
            if res[0] == "CLOSED":
                cls += " n-eval"
        if c in attack_nodes:
            cls += " n-attack"
        if is_computed(state, c):
            cls += " n-computed"
        if c == lp:
            cls += " n-linch"
        if c in holed:
            cls += " n-hole"
        elif _live_grounded(state, c):
            cls += " n-live"
        if c in dead_path:
            cls += " n-dead"

        # Choose circular emblem icon
        if c in holed or c in dead_path or _contradicted(state, c):
            em_kind = "x"
        elif is_computed(state, c):
            has_expr, val, err = computed_eval(state, c)
            em_kind = "x" if (has_expr and (err is not None or val is False)) else "eq"
        elif c in attack_nodes:
            em_kind = "bolt"
        elif _live_grounded(state, c) or (c == root and res[0] == "CLOSED"):
            em_kind = "check"
        else:
            em_kind = "open"

        # Concise status pill (at most 1-2 short pills, never cluttered)
        pill_specs = []
        if c in dead_path and c not in holed:
            pill_specs.append(("BROKEN", "pill-dead"))
        elif c in holed:
            pill_specs.append(("HOLE", "pill-hole"))
        elif c == root and res[0] == "CLOSED":
            pill_specs.append(("HOLDS", "pill-ok"))
        elif is_computed(state, c):
            has_expr, val, err = computed_eval(state, c)
            if has_expr and val is True:
                pill_specs.append(("TRUE", "pill-ok"))
            elif has_expr and (err is not None or val is False):
                pill_specs.append(("FALSE", "pill-dead"))
            else:
                pill_specs.append(("MATH", "pill-computed"))
        elif c in attack_nodes:
            pill_specs.append(("COUNTER", "pill-attack"))
        elif c == lp:
            pill_specs.append(("KEY", "pill-linch"))

        pills_svg = []
        rx_cursor = x + cw - 12
        pill_h = 19 if compact else 17
        pill_cw = 7.2 if compact else 6.4
        for label, pcls in pill_specs:
            pw = max(44, int(len(label) * pill_cw + 14))
            px = rx_cursor - pw
            pills_svg.append(
                '<g class="%s">'
                '<rect class="pill-bg" x="%.0f" y="%.0f" width="%d" height="%d" rx="9.5"/>'
                '<text class="pill-tx" x="%.0f" y="%.0f" text-anchor="middle">%s</text>'
                '</g>'
                % (pcls, px, y + 9, pw, pill_h, px + pw / 2.0,
                   y + (22 if compact else 21), _esc(label)))
            rx_cursor = px - 6

        text = node(state, c)["text"]
        ico_r = 10.5 if compact else 9.0
        ico_x = x + 22
        ico_y = y + (21 if compact else 19)
        id_x = ico_x + ico_r + 7

        # Carefully calibrated character limits so bold text NEVER clips card edges
        is_wide = cw >= 360
        if compact and c == root:
            max_chars = int((cw - 34) / 9.2)
            max_lines = 3 if ch > 104 else 2
            ty0, tstep = y + 48, 19
            div_y = y + (ch - 26)
            rcpt_y = y + (ch - 10)
            rcpt_chars = int((cw - 32) / 7.2)
        elif compact:
            max_chars = int((cw - 32) / (8.4 if is_wide else 8.6))
            max_lines = 2 if is_wide else 3
            ty0, tstep = (y + 48, 18) if is_wide else (y + 44, 15.5)
            div_y, rcpt_y = y + (ch - 26), y + (ch - 10)
            rcpt_chars = int((cw - 30) / 7.2)
        else:
            char_w = 8.4 if c == root else 7.6
            max_chars = int((cw - 32) / char_w)
            max_lines = 2 if is_wide else 3
            ty0, tstep = y + 42, 16
            div_y, rcpt_y = y + (ch - 24), y + (ch - 9)
            rcpt_chars = int((cw - 28) / 6.8)

        lines = _wrap_lines(text, max_chars=max_chars, max_lines=max_lines)
        text_svg = "".join(
            '<text class="ctext" x="%.0f" y="%.0f">%s</text>'
            % (x + 15, ty0 + idx * tstep, _esc(ln))
            for idx, ln in enumerate(lines))

        rcls, rtxt = _card_receipt(state, c, dead_path, res, max_chars=rcpt_chars)
        rcpt_svg = (
            '<g class="card-rcpt">'
            '<line class="card-div" x1="%.0f" y1="%.0f" x2="%.0f" y2="%.0f"/>'
            '<text class="card-rcpt-tx %s" x="%.0f" y="%.0f">%s</text>'
            '</g>'
            % (x + 14, div_y, x + cw - 14, div_y, rcls, x + 15, rcpt_y, _esc(rtxt)))

        body = (
            '<g id="mn-%s" class="%s"><title>%s</title>'
            '<rect class="card-bg" x="%.0f" y="%.0f" width="%d" height="%d" rx="12" filter="url(#cg-sh)"/>'
            '<rect class="card-bar" x="%.0f" y="%.0f" width="4.5" height="%d" rx="2.2"/>'
            '%s'
            '<text class="nid" x="%.0f" y="%.0f">%s</text>'
            '%s%s%s</g>'
            % (_esc(c), cls, _esc(text), x, y, cw, ch,
               x + 1, y + 10, ch - 20,
               _svg_ico(ico_x, ico_y, ico_r, em_kind),
               id_x, ico_y + 4, _esc(c),
               "".join(pills_svg), text_svg, rcpt_svg))
        if links:
            node_parts.append(
                '<a href="#claim-%s" class="mapnode" data-id="%s">%s</a>'
                % (_esc(c), _esc(c), body))
        else:
            node_parts.append(body)

    # Foreground source cards with crisp circular status icons
    grade_short = {"live": "LIVE", "walled": "WALLED",
                   "says_otherwise": "CONTRA", "dead": "DEAD"}
    grade_ico = {"live": "check", "walled": "lock",
                 "says_otherwise": "x", "dead": "open"}
    ref_chars = 24 if compact else 20
    for s in state["sources"]:
        sx, sy = spos[s["id"]]
        g = (latest_grade(state, s["id"]) or "ungraded").lower()
        gcls = {"live": "live", "walled": "walled",
                "says_otherwise": "so"}.get(g, "dead")
        glabel = grade_short.get(g, "UNGR")
        s_ico = grade_ico.get(g, "open")
        short_ref = _short_source_ref(s.get("ref", ""), max_chars=ref_chars)
        body = (
            '<g id="mc-%s" class="schip %s"><title>%s [%s]</title>'
            '<rect class="scard" x="%.0f" y="%.0f" width="%d" height="%d" rx="11"/>'
            '%s'
            '<text class="sref" x="%.0f" y="%.0f">%s</text>'
            '<text class="sid" x="%.0f" y="%.0f">%s</text>'
            '<text class="sgr" x="%.0f" y="%.0f" text-anchor="end">%s</text></g>'
            % (_esc(s["id"]), gcls, _esc(s["ref"]), g.upper(),
               sx, sy, SW, SH,
               _svg_ico(sx + 20, sy + SH / 2.0, 9.0 if compact else 8.0, s_ico),
               sx + 36, sy + (20 if compact else 19), _esc(short_ref),
               sx + 36, sy + (36 if compact else 35), _esc(s["id"]),
               sx + SW - 12, sy + (36 if compact else 35), _esc(glabel)))
        if links:
            node_parts.append(
                '<a href="#src-%s" class="mapchip" data-id="%s">%s</a>'
                % (_esc(s["id"]), _esc(s["id"]), body))
        else:
            node_parts.append(body)

    svg_body = (defs
                + '<g class="cg-shelf">%s</g>' % "".join(shelf_parts)
                + '<g class="cg-edges">%s</g>' % "".join(edge_parts)
                + '<g class="cg-nodes">%s</g>' % "".join(node_parts))
    return width, height, svg_body


def _svg_map(state):
    """The in-report argument map: shared parts + clean symbol legend."""
    width, height, body = _svg_parts(state, links=True, compact=False)
    if not body:
        return ""
    has_comp = any(n.get("kind") == "computed" for n in state["nodes"])
    drv_leg = '<span><span class="lg-dot" style="background:var(--drv)"></span>math</span>' if has_comp else ""
    legend = ('<div class="map-legend">'
              '<span><span class="lg-dot" style="background:var(--ok)"></span>verified</span>'
              '<span><span class="lg-dot" style="background:var(--bad)"></span>broken</span>'
              '%s'
              '<span><span class="lg-dot" style="background:var(--mid)"></span>counter / walled</span>'
              '<span class="desk-only">Hover any card to trace its chain</span></div>'
              % drv_leg)
    return ('<div class="mapwrap"><svg viewBox="0 0 %d %d" '
            'style="width:100%%;max-width:%dpx" role="img" aria-label="argument map">'
            '%s</svg></div>%s'
            % (width, height, width, body, legend))


# Standalone export palette reuses the exact same light variables + SVG rules
_MAP_LIGHT_CSS = (
    _LIGHT_VARS
    + _SVG_CSS
    + "\n.maplegend { fill:var(--muted); font-family:var(--mono); font-size:11px; }\n"
)


def _replay_steps(state, compact=False):
    """Timeline of the run for the animated replay: the pipeline's
    canonical order (intake, register, decompose, ground, close, compose)
    enriched with the trail's own notes where they exist. Pass compact=True
    for high-signal mobile beats (grouped registration, combined attach+grade
    per source, summarized phase-2 compose) so every frame moves the map."""
    steps = []

    def S(kind, cap, show=(), cls=(), focus=()):
        steps.append({"k": kind, "cap": cap, "show": list(show),
                      "cls": [list(x) for x in cls], "focus": list(focus)})

    if not state["nodes"]:
        S("VERDICT", verdict(state))
        return steps
    root = state["nodes"][0]
    gmap = {"LIVE": "live", "WALLED": "walled",
            "SAYS_OTHERWISE": "so", "DEAD": "dead"}

    S("INTAKE",
      ('Hypothesis: "%s"' % _clip_line(root["text"], 110) if compact else
       'One falsifiable sentence: "%s". A reader can disagree; the run may now begin.' % root["text"]),
      show=["mn-" + root["id"]], focus=["mn-" + root["id"]])

    if not compact:
        for s in state["sources"]:
            S("REGISTER", "%s: %s. Guess at what it might bear on: %s. Nothing trusted yet."
              % (s["id"], s["ref"], s.get("bears_on", "")),
              show=["mc-" + s["id"]], focus=["mc-" + s["id"]])

    queue, seen = [root["id"]], {root["id"]}
    while queue:
        c = queue.pop(0)
        for k in need_children(state, c):
            if k in seen:
                continue
            seen.add(k)
            queue.append(k)
            ktext = node(state, k)["text"]
            S("DECOMPOSE",
              ('%s needs %s: "%s"' % (c, k, _clip_line(ktext, 90)) if compact else
               'What must be true for %s to hold? %s: "%s"' % (c, k, ktext)),
              show=["me-%s-%s" % (c, k), "mn-" + k], focus=["mn-" + k])
        for a in attackers_of(state, c):
            if a in seen:
                continue
            seen.add(a)
            queue.append(a)
            atext = node(state, a)["text"]
            S("ATTACK",
              ('Objection %s vs %s: "%s"' % (a, c, _clip_line(atext, 86)) if compact else
               'Strongest case %s is false? %s: "%s". Attacks get grounded with the same rigor.'
               % (c, a, atext)),
              show=["me-%s-%s" % (c, a), "mn-" + a], focus=["mn-" + a])

    if state["linchpin"]:
        lp = state["linchpin"][-1]
        S("LINCHPIN",
          ("%s marked LINCHPIN (load-bearing premise)." % lp if compact else
           "%s is the leaf the whole claim leans on hardest. It gets the strictest sourcing in the run." % lp),
          cls=[["mn-" + lp, "n-linch"]], focus=["mn-" + lp])

    if compact:
        if state["sources"]:
            s_shows = ["mc-" + s["id"] for s in state["sources"]]
            S("REGISTER", "Registered %d candidate source%s (ungraded)."
              % (len(s_shows), "" if len(s_shows) == 1 else "s"),
              show=s_shows, focus=s_shows)
        by_src, gcounts = {}, {}
        for e in state["edges"]:
            if e["kind"] == "ground":
                gid = _ground_edge_id(gcounts, e["claim"], e["source"])
                by_src.setdefault(e["source"], []).append((e["claim"], gid))
        for s in state["sources"]:
            sid = s["id"]
            attached = by_src.get(sid, [])
            rec = latest_grade_rec(state, sid)
            g = rec.get("grade", "ungraded") if rec else None
            if not attached and not g:
                continue
            show = [gid for _, gid in attached]
            cls = [["mc-" + sid, gmap.get(g, "dead")]] if g else []
            live_c, contra_c, all_c = [], [], []
            for cid, _ in attached:
                if cid not in all_c:
                    all_c.append(cid)
                cg = latest_grade(state, sid, cid)
                if cg == "LIVE" and cid not in live_c:
                    live_c.append(cid)
                    cls.append(["mn-" + cid, "n-live"])
                elif cg == "SAYS_OTHERWISE" and cid not in contra_c:
                    contra_c.append(cid)
            ref_s = _short_source_ref(s.get("ref", ""), max_chars=36)
            if contra_c:
                cap = "%s (%s): SAYS_OTHERWISE on %s" % (sid, ref_s, ", ".join(contra_c))
            elif live_c:
                cap = "%s (%s): LIVE -> grounds %s" % (sid, ref_s, ", ".join(live_c))
            elif g == "WALLED":
                cap = "%s (%s): WALLED (blocked; grounds nothing)" % (sid, ref_s)
            elif all_c:
                cap = "%s (%s): %s on %s" % (sid, ref_s, g or "ungraded", ", ".join(all_c))
            else:
                cap = "%s (%s): graded %s" % (sid, ref_s, g)
            S("GROUND", cap, show=show, cls=cls,
              focus=["mc-" + sid] + ["mn-" + cid for cid in all_c])
    else:
        wa = [dict(t) for t in state["trail"] if t.get("event") == "work_across"]
        graded, sources_of, gcounts = set(), {}, {}
        for e in state["edges"]:
            if e["kind"] != "ground":
                continue
            cid, sid = e["claim"], e["source"]
            sources_of.setdefault(sid, []).append(cid)
            cap = "%s <- %s @ %s" % (cid, sid, e["locator"])
            if e.get("quote"):
                cap += '  ::  "%s"' % e["quote"]
            cls = [["mn-" + cid, "n-live"]] if (sid in graded and latest_grade(state, sid, cid) == "LIVE") else []
            S("ATTACH", cap, show=[_ground_edge_id(gcounts, cid, sid)], cls=cls,
              focus=["mn-" + cid, "mc-" + sid])
            if sid not in graded:
                graded.add(sid)
                rec = latest_grade_rec(state, sid)
                g = rec.get("grade", "ungraded")
                cap = "FETCH and read %s at the locator. Grade: %s%s." % (
                    sid, g, (", " + rec["date"]) if rec.get("date") else "")
                if rec.get("note"):
                    cap += " " + rec["note"]
                cls = [["mc-" + sid, gmap.get(g, "dead")]]
                cls += [["mn-" + x, "n-live"] for x in sources_of[sid]
                        if latest_grade(state, sid, x) == "LIVE"]
                S("GRADE", cap, cls=cls, focus=["mc-" + sid])
            for t in wa:
                if t.get("source") == sid and not t.get("_used"):
                    t["_used"] = True
                    S("WORK-ACROSS", "%s is tested against everything it could touch. %s"
                      % (sid, t.get("note", "")), focus=["mc-" + sid])
        for s in state["sources"]:
            if s["id"] not in graded and latest_grade_rec(state, s["id"]):
                rec = latest_grade_rec(state, s["id"])
                g = rec.get("grade", "ungraded")
                S("GRADE", "GRADE %s: %s. %s" % (s["id"], g, rec.get("note", "")),
                  cls=[["mc-" + s["id"], gmap.get(g, "dead")]], focus=["mc-" + s["id"]])

    for h in state["holes"]:
        S("HOLE",
          ("%s declared HOLE: %s" % (h["claim"], _clip_line(h["why"], 82)) if compact else
           "%s cannot be grounded, and that is declared, not papered over: %s"
           % (h["claim"], h["why"])),
          cls=[["mn-" + h["claim"], "n-hole"]], focus=["mn-" + h["claim"]])

    for n in state["nodes"]:
        if n.get("kind") != "computed":
            continue
        cid = n["id"]
        deriv = n.get("derivation") or {}
        inputs = computed_inputs(state, cid)
        has_expr, val, err = computed_eval(state, cid)
        ev = (" -> ERROR: %s" % err if err is not None else " -> %s" % val) if has_expr else ""
        cap = ("%s (%s): %s%s" % (cid, ", ".join(inputs), _clip_line(deriv.get("formula", ""), 60), ev)
               if compact else
               "%s derived from %s: %s%s" % (cid, ", ".join(inputs), deriv.get("formula", ""), ev))
        cls = [["mn-" + cid, "n-eval"]] + ([["mn-" + cid, "n-live"]] if _live_grounded(state, cid) else [])
        S("COMPUTE", cap, show=["md-%s-%s" % (cid, inp) for inp in inputs], cls=cls,
          focus=["mn-" + cid] + ["mn-" + inp for inp in inputs])

    res = try_close(state)
    if res[0] == "CLOSED":
        S("CLOSE",
          ("CLOSED: all premises grounded, objections answered, linchpin holds." if compact else
           "try_close walks the six-step rule: nothing floating, no hole on the need-chain, "
           "no source says otherwise, no attack standing, linchpin held. CLOSED. "
           "The verdict is settled before any prose exists."),
          cls=[["mn-" + root["id"], "n-eval"]], focus=["mn-" + root["id"]])
    elif res[0] == "BROKEN":
        need_par = {e["dst"]: e["src"] for e in state["edges"] if e["kind"] == "need"}
        seen_dead, cur = {res[1]}, res[1]
        cls = [["mn-" + res[1], "n-dead"]]
        while cur in need_par and need_par[cur] not in seen_dead:
            cls += [["me-%s-%s" % (need_par[cur], cur), "e-dead"],
                    ["mn-" + need_par[cur], "n-dead"]]
            seen_dead.add(need_par[cur])
            cur = need_par[cur]
        S("BROKEN",
          ("BROKEN at %s (%s). Stopped before any prose." % (res[1], res[2]) if compact else
           "try_close: BROKEN(%s, %s). The run ends here, before any prose. "
           "A dead claim costs research, never a manuscript." % (res[1], res[2])),
          cls=cls, focus=["mn-" + res[1]])

    if compact:
        done_specs = [t for t in state["trail"] if t.get("event") == "spec_done"]
        if done_specs:
            tot_sent = sum(int(t.get("extracted", 0)) for t in done_specs
                           if str(t.get("extracted", "")).isdigit())
            S("COMPOSE", "%d passage%s drafted & passed all 5 check layers (%d sentences traced)."
              % (len(done_specs), "" if len(done_specs) == 1 else "s", tot_sent))
    else:
        for t in state["trail"]:
            ev = t.get("event")
            if ev == "materialize":
                S("PLAN", "Passage %s planned and bound to %s. Objections and "
                  "the linchpin always get their own passage." % (t["spec"], t["address"]))
            elif ev == "fill":
                S("FILL", "Prose written into %s (%s words). The writer writes; "
                  "the graph waits." % (t["spec"], t.get("words", "?")))
            elif ev == "check_failed":
                S("GATE", "%s rejected: %s"
                  % (t.get("spec", "?"), t.get("note", "named failures; redo")))
            elif ev == "spec_done":
                S("ACCEPT", "%s passes every layer of the check "
                  "(%s checkable sentence(s) all traced to the graph)."
                  % (t["spec"], t.get("extracted", "?")))

    v = verdict(state)
    if v.startswith("SUPPORTED"):
        n_kids = len(need_children(state, root["id"]))
        vcap = "%s · %d/%d premises live-grounded, linchpin holds." % (v, n_kids, n_kids)
    elif v.startswith("REFUTED"):
        vcap = "%s · Graph broke in phase 1 before any prose." % v
    else:
        vcap = "%s · Burden of proof is not yet settled." % v
    S("VERDICT", vcap)
    return steps


_REPLAY_EXTRA_CSS = """
.rmain { max-width:1240px; margin:0 auto; padding:18px 22px 48px; }
.rhead { display:flex; align-items:center; justify-content:space-between;
  gap:10px; flex-wrap:wrap; margin-bottom:6px; }
.rtitle { font-size:20px; font-weight:750; line-height:1.3;
  letter-spacing:-.015em; margin:4px 0 12px; color:var(--ink); }
.rmain .mapwrap { position:static; left:auto; transform:none; width:100%;
  margin:10px 0 0; }
.rmain.compact { padding:14px 16px 24px; }
.rmain.compact .rhead { margin-bottom:8px; }
.rmain.compact .rhead .brand { font-size:12px; letter-spacing:.12em; }
.rmain.compact .rhead .chip { font-size:11.5px; padding:3px 11px; max-width:none; }
.rmain.compact .rtitle { display:none; }
.rmain.compact .capbar { font-size:14.5px; line-height:1.42; padding:11px 14px 14px;
  min-height:76px; }
.rmain.compact .capbar .ek { font-size:11px; }
.rmain.compact .capbar .ecnt { font-size:11.5px; }
.rmain.compact .mapwrap { padding:10px 6px 8px; }
.rmain.compact .mapwrap svg { min-width:0; width:100%; }
.framemode .replaybar, .framemode #rlog { display:none; }
body:has(.framemode) .rmain { padding:14px 16px 16px; }
.framemode .capbar { min-height:80px; }
.rmain.compact .framemode .capbar { min-height:78px; }
.framemode .mapwrap { box-shadow:none; }
"""


def _replay_controls(n_steps):
    return ("<div class='replaybar'>"
            "<button id='rplay'>replay the run</button>"
            "<span class='ractive'><button id='rpause'>pause</button>"
            "<button id='rprev'>&lt;</button>"
            "<button id='rnext'>&gt;</button>"
            "<select id='rspeed'><option value='1400'>slow</option>"
            "<option value='900' selected>normal</option>"
            "<option value='450'>fast</option></select></span>"
            "<input type='range' id='rscrub' min='0' max='%d' value='0'>"
            "<span id='rstep' class='ractive'></span></div>"
            % max(n_steps - 1, 0))


def to_replay(state, compact=False, theme=None):
    """Self-contained animated replay of the run: the argument map builds
    itself step by step, narrated from the pipeline order and the trail's
    own notes, on the same engine the report page embeds. Autoplays;
    #step=N / #step=end deep-link; #step=N&frame hides controls (used by
    the gif exporter). Pass compact=True for a 540px mobile-readable
    portrait layout, or theme='tavern' for Treasure Tavern chiaroscuro."""
    th = _resolve_theme(state, theme)
    width, height, body = _svg_parts(state, links=False, compact=compact)
    root = state["nodes"][0] if state["nodes"] else {"text": "(empty)"}
    v = verdict(state)
    vclass = v.split("(")[0]
    steps = _replay_steps(state, compact=compact)
    timeline = json.dumps(steps, ensure_ascii=False).replace("</", "<\\/")
    rmax = (width + 32) if compact else max(width + 64, 640)
    mcls = "rmain compact" if compact else "rmain"
    scls = " class='svg-compact'" if compact else ""
    v_ico = {"SUPPORTED": "check", "REFUTED": "x"}.get(vclass, "open")
    tc = _theme_config(th)
    extra_css = tc["css"]
    bcls = tc["bcls"]
    brand = tc["replay_brand"]
    return "\n".join([
        "<!-- claimground replay v%s -->" % VERSION,
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>claimground replay: %s</title>" % _esc(root["text"][:60]),
        "<style>%s%s%s</style></head><body%s>" % (_CSS, _REPLAY_EXTRA_CSS, extra_css, bcls),
        "<div class='%s' style='max-width:%dpx'>" % (mcls, rmax),
        "<div class='rhead'><span class='brand'>%s</span>" % brand
        + "<span class='chip %s'>%s<span>%s</span></span></div>" % (vclass, _ico(v_ico, 12), _esc(v)),
        "<div class='rtitle'>%s</div>" % _esc(root["text"]),
        "<div id='replayroot'>",
        _replay_controls(len(steps)),
        "<div class='capbar' id='capbar'></div>",
        "<div class='mapwrap'><svg%s viewBox='0 0 %d %d' style='width:100%%;max-width:%dpx'>"
        "%s</svg></div>" % (scls, width, height, width, body),
        "<div id='rlog'></div>",
        "</div></div>",
        "<script>const TIMELINE = %s;\nconst CG_AUTOPLAY = 1;\n%s</script>"
        % (timeline, _JS),
        "</body></html>"])


def _find_chrome():
    import shutil
    env = os.environ.get("CLAIMGROUND_CHROME")
    if env and Path(env).exists():
        return env
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    for path in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Chromium.app/Contents/MacOS/Chromium",
                 "/usr/bin/google-chrome", "/usr/bin/chromium",
                 "/usr/bin/chromium-browser"):
        if Path(path).exists():
            return path
    return None


def _capture_frames_playwright(page_path, n_steps, win_w, win_h, tmp):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    paths = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": win_w, "height": win_h})
            page.goto(page_path.as_uri() + "#step=0&frame", wait_until="load")
            page.wait_for_timeout(120)
            # Measure tight max height across all steps so frames never clip or waste space
            max_h = page.evaluate("""(n) => {
                const sc = document.getElementById('rscrub');
                const cap = document.getElementById('capbar');
                let maxCap = 0;
                for (let i = 0; i < n; i++) {
                    sc.value = String(i);
                    sc.dispatchEvent(new Event('input'));
                    maxCap = Math.max(maxCap, cap.getBoundingClientRect().height);
                }
                cap.style.minHeight = Math.ceil(maxCap) + 'px';
                sc.value = '0';
                sc.dispatchEvent(new Event('input'));
                const rm = document.querySelector('.rmain');
                return Math.ceil(rm.getBoundingClientRect().bottom + 12);
            }""", n_steps)
            tight_h = max(320, int(max_h))
            if tight_h != win_h:
                page.set_viewport_size({"width": win_w, "height": tight_h})
                page.wait_for_timeout(80)
            for i in range(n_steps):
                if i > 0:
                    page.evaluate("""(idx) => {
                        const sc = document.getElementById('rscrub');
                        sc.value = String(idx);
                        sc.dispatchEvent(new Event('input'));
                    }""", i)
                    page.wait_for_timeout(120)
                dst = tmp / ("s%03d.png" % i)
                page.screenshot(path=str(dst))
                paths.append(dst)
        finally:
            browser.close()
    return paths


def _capture_frames_chrome(chrome, page_path, n_steps, win_w, win_h, tmp):
    import subprocess
    base_flags = [chrome, "--headless=new", "--disable-extensions",
                  "--disable-gpu"]
    use_no_sandbox = (os.environ.get("CLAIMGROUND_CHROME_NO_SANDBOX") == "1"
                      or (hasattr(os, "geteuid") and os.geteuid() == 0))
    paths = []
    for i in range(n_steps):
        dst = tmp / ("s%03d.png" % i)
        flags = base_flags + (["--no-sandbox"] if use_no_sandbox else [])
        args = flags + [
            "--window-size=%d,%d" % (win_w, win_h),
            "--screenshot=" + str(dst),
            "--virtual-time-budget=1500",
            "file://%s#step=%d&frame" % (page_path, i),
        ]
        res = subprocess.run(args, capture_output=True, text=True)
        if ((res.returncode != 0 or not dst.exists())
                and not use_no_sandbox and sys.platform.startswith("linux")):
            use_no_sandbox = True
            args = base_flags + ["--no-sandbox"] + args[len(flags):]
            res = subprocess.run(args, capture_output=True, text=True)
        if res.returncode != 0 or not dst.exists():
            err = (res.stderr or "").strip().splitlines()[-1:] or ["unknown error"]
            return {"error": "Chrome screenshot failed at step %d: %s" % (i, err[0])}
        paths.append(dst)
    return paths


def export_gif(state, out_gif, width_cap=1600, compact=False, theme=None):
    """Assemble an animated GIF of the replay: one frame per step,
    rendered at the map's natural pixel size (readability guard: frames
    are never scaled down; if a graph ever exceeds the cap, this warns
    instead of silently shrinking the type). Pass compact=True for a
    540px mobile-readable portrait GIF. Uses Playwright (single browser
    session) when installed, otherwise Chrome/Chromium CLI, and encodes
    via ffmpeg or Pillow (shared global palette, variable dwell)."""
    import shutil
    import subprocess
    import tempfile
    ffmpeg = shutil.which("ffmpeg")
    pil_image = None
    if not ffmpeg:
        try:
            from PIL import Image as pil_image
        except ImportError:
            return {"error": "neither ffmpeg nor Pillow (PIL) is available to assemble GIF"}
    th = _resolve_theme(state, theme)
    width, height, _ = _svg_parts(state, links=False, compact=compact)
    win_w = (width + 32) if compact else max(width + 64, 640)
    warning = None
    if win_w > width_cap:
        warning = ("map natural width %dpx exceeds cap %dpx; frames will "
                   "crop, not shrink." % (win_w, width_cap))
        win_w = width_cap
    win_h = max(height + (190 if compact else 230), 360)
    steps = _replay_steps(state, compact=compact)
    tmp = Path(tempfile.mkdtemp(prefix="cg-gif-"))
    try:
        page = tmp / "replay.html"
        page.write_text(to_replay(state, compact=compact, theme=th), encoding="utf-8")
        step_paths = _capture_frames_playwright(page, len(steps), win_w, win_h, tmp)
        capture_mode = "playwright"
        if step_paths is None:
            chrome = _find_chrome()
            if not chrome:
                return {"error": "Chrome/Chromium or Playwright not found (set CLAIMGROUND_CHROME or install google-chrome/playwright)"}
            step_paths = _capture_frames_chrome(chrome, page, len(steps), win_w, win_h, tmp)
            if isinstance(step_paths, dict) and "error" in step_paths:
                return step_paths
            capture_mode = "chrome"

        if ffmpeg:
            n = 0
            for i, src_p in enumerate(step_paths):
                holds = 4 if i == len(steps) - 1 else (2 if i == 0 else 1)
                for _h in range(holds):
                    shutil.copy2(src_p, tmp / ("f%03d.png" % n))
                    n += 1
            res = subprocess.run(
                [ffmpeg, "-y", "-framerate", "1.25", "-i", str(tmp / "f%03d.png"),
                 "-vf", "split[a][b];[a]palettegen=stats_mode=diff[p];"
                 "[b][p]paletteuse=dither=bayer:bayer_scale=4", out_gif],
                capture_output=True, text=True)
            if res.returncode != 0 or not Path(out_gif).exists():
                err = (res.stderr or "").strip().splitlines()[-1:] or ["unknown error"]
                return {"error": "ffmpeg failed: " + err[0]}
            encoder = "ffmpeg"
        else:
            raw_imgs = [pil_image.open(p).convert("RGB") for p in step_paths]
            try:
                # Build one shared 128-color palette from start, middle, and final
                # frames so LZW delta compression works cleanly with zero dither noise.
                img_w, img_h = raw_imgs[0].size
                sample_idxs = sorted({0, len(raw_imgs) // 2, len(raw_imgs) - 1})
                strip = pil_image.new("RGB", (img_w, img_h * len(sample_idxs)))
                for row, idx in enumerate(sample_idxs):
                    strip.paste(raw_imgs[idx], (0, row * img_h))
                pal_img = strip.quantize(colors=128, method=pil_image.Quantize.MEDIANCUT)
                q_imgs = [im.quantize(palette=pal_img, dither=pil_image.Dither.NONE)
                          for im in raw_imgs]
                durations = []
                for i, st in enumerate(steps):
                    if i == len(steps) - 1:
                        durations.append(3200)
                    elif i == 0:
                        durations.append(1600)
                    else:
                        durations.append(int(800 + min(1800, len(st["cap"]) * 12)))
                q_imgs[0].save(out_gif, save_all=True, append_images=q_imgs[1:],
                               duration=durations, loop=0, optimize=True)
                n = len(q_imgs)
                for im in q_imgs:
                    im.close()
                pal_img.close()
                strip.close()
            finally:
                for im in raw_imgs:
                    im.close()
            encoder = "pillow"
        size = Path(out_gif).stat().st_size if Path(out_gif).exists() else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    out = {"written": out_gif, "frames": n, "size_kb": round(size / 1024),
           "encoder": encoder, "capture": capture_mode,
           "layout": "mobile" if compact else "desktop", "theme": th}
    if warning:
        out["warning"] = warning
    return out


def map_svg_standalone(state, compact=False, theme=None):
    """Print-ready standalone map: light palette (or theme='tavern'|'sts'), no anchors,
    legend as an in-SVG text row. Drops into a document or slide as-is."""
    th = _resolve_theme(state, theme)
    tc = _theme_config(th)
    width, height, body = _svg_parts(state, links=False, compact=compact)
    if not body:
        return ""
    scls = ' class="svg-compact"' if compact else ''
    legend = ('<text x="12" y="%d" class="maplegend">arrows: needs / '
              '%s: math / amber: counter / red: broken / chips: sources</text>'
              % (height + 16, tc["math_color"]))
    css = tc["svg_css"]
    bg = tc["bg"]
    return ('<svg xmlns="http://www.w3.org/2000/svg"%s viewBox="0 0 %d %d" '
            'font-family="Inter,-apple-system,sans-serif">'
            '<style>%s</style><rect width="100%%" height="100%%" '
            'fill="%s"/>%s%s</svg>'
            % (scls, width, height + 30, css, bg, body, legend))


def to_argdown(state):
    """Export the graph as Argdown (export only, no round-trip).
    NUANCE, documented: Argdown's '+' means support; claimground's need
    edge means NECESSARY CONDITION. '-' matches attack exactly."""
    if not state["nodes"]:
        return ""
    root = state["nodes"][0]
    holed = {h["claim"] for h in state["holes"]}
    lp = state["linchpin"][-1] if state["linchpin"] else None
    lines = ["===",
             "title: %s" % json.dumps(root["text"][:80]),
             "subTitle: claimground v%s export, verdict %s"
             % (VERSION, verdict(state)),
             "===", "",
             "/* Export only. Argdown's '+' means support; claimground's",
             "   need edge means NECESSARY CONDITION. '-' = attack, exact",
             "   match. Source receipts ride in {braces} metadata. */", ""]

    def meta(cid):
        parts = []
        gs = ground_edges(state, cid)
        if gs:
            rs = ", ".join('"%s @ %s [%s]"'
                           % (e["source"], e["locator"],
                              latest_grade(state, e["source"], cid) or "ungraded")
                           for e in gs)
            parts.append("sources: [%s]" % rs)
        if is_computed(state, cid):
            deriv = node(state, cid).get("derivation") or {}
            ins = ", ".join('"%s"' % inp for inp in computed_inputs(state, cid))
            parts.append("computed: %s, inputs: [%s]"
                         % (json.dumps(deriv.get("formula", "")), ins))
        return (" {%s}" % ", ".join(parts)) if parts else ""

    def tags(cid):
        t = ""
        if cid == lp:
            t += " #linchpin"
        if is_computed(state, cid):
            t += " #computed"
        if cid in holed:
            t += " #hole"
        if cid in state["leaves"]:
            t += " #leaf"
        return t

    def emit(cid, depth, marker, seen):
        pad = "  " * depth
        if cid in seen:
            lines.append("%s%s[%s]: (cycle)" % (pad, marker, cid))
            return
        branch = seen | {cid}
        lines.append("%s%s[%s]: %s%s%s"
                     % (pad, marker, cid, node(state, cid)["text"],
                        tags(cid), meta(cid)))
        for k in need_children(state, cid):
            emit(k, depth + 1, "+ ", branch)
        for a in attackers_of(state, cid):
            emit(a, depth + 1, "- ", branch)

    emit(root["id"], 0, "", set())
    return "\n".join(lines) + "\n"


def render(state, out_path, cache_dir=None, theme=None):
    th = _resolve_theme(state, theme)
    v = verdict(state)
    vclass = v.split("(")[0]
    close_res = try_close(state)
    root = state["nodes"][0] if state["nodes"] else {"id": "?", "text": "(empty)"}
    meta = state.get("meta") or {}
    stamp = meta.get("date") or date.today().isoformat()
    title = meta.get("title") or root["text"]

    vcache = None
    if cache_dir and Path(cache_dir).exists():
        vcache = verify_cache(state, cache_dir)
    vcheck_map = {}
    if vcache:
        for ch in vcache["checks"]:
            if ch["kind"] == "ground":
                vcheck_map[(ch["source"], ch["claim"])] = ch

    rsteps = _replay_steps(state)

    # --- stats & concise hero summary ---
    leaves_all = [n["id"] for n in state["nodes"]
                  if not need_children(state, n["id"])]
    live_leaves = [c for c in leaves_all if _live_grounded(state, c)]
    gcounts = {}
    for s in state["sources"]:
        g = latest_grade(state, s["id"]) or "ungraded"
        gcounts[g] = gcounts.get(g, 0) + 1
    att_edges = [e for e in state["edges"] if e["kind"] == "attack"]
    obj_answered = sum(1 for e in att_edges
                       if fully_grounded(state, e["dst"])
                       and fully_grounded(state, e["src"]))
    lp = state["linchpin"][-1] if state["linchpin"] else None
    lp_status = ("held" if lp and _live_grounded(state, lp)
                 else "bare" if lp else "unset")
    jstats = judgment_stats(state)
    stats = [("%d/%d" % (len(live_leaves), len(leaves_all)), "leaves live"),
             (str(len(state["holes"])), "holes"),
             (" ".join("%d %s" % (n, g) for g, n in sorted(gcounts.items())),
              "sources"),
             ("%d/%d" % (obj_answered, len(att_edges)), "objections answered"),
             (lp_status, "linchpin"),
             ("%d (%.1f/leaf)" % (jstats["total"], jstats["per_leaf"]),
              "judgments")]
    stats_html = '<div class="stats">%s</div>' % "".join(
        "<div class='stat'><b>%s</b><span>%s</span></div>" % (_esc(val), _esc(lbl))
        for val, lbl in stats)
    stats_txt = "; ".join("%s %s" % (val, lbl) for val, lbl in stats)

    # Hero icon + compact 1-line summary + scannable pills
    v_ico = {"SUPPORTED": "check", "REFUTED": "x"}.get(vclass, "open")
    if vclass == "SUPPORTED":
        v_short = "%d/%d verified" % (len(live_leaves), len(leaves_all))
        if att_edges:
            v_short += " · %d counter%s handled" % (
                obj_answered, "" if obj_answered == 1 else "s")
    elif vclass == "REFUTED":
        v_short = "Stopped before writing · %s" % (
            close_res[2] if close_res[0] == "BROKEN" else "claim failed")
    else:
        n_float = len(close_res[1]) if close_res[0] == "OPEN" else 0
        v_short = ("%d open premise%s remaining" % (n_float, "" if n_float == 1 else "s")
                   if n_float else "Burden of proof not yet settled")

    hero_pills = []
    if vclass == "REFUTED":
        hero_pills.append('<span class="hpill bad">%s broken at %s</span>'
                          % (_ico("x", 12), _esc(close_res[1] if close_res[0] == "BROKEN" else "?")))
        if live_leaves:
            hero_pills.append('<span class="hpill ok">%s %d verified</span>'
                              % (_ico("check", 12), len(live_leaves)))
    else:
        if gcounts.get("WALLED", 0):
            hero_pills.append('<span class="hpill mid">%s %d walled</span>'
                              % (_ico("lock", 12), gcounts["WALLED"]))
        if vclass != "SUPPORTED" and len(state["holes"]):
            hero_pills.append('<span class="hpill bad">%s %d hole%s</span>'
                              % (_ico("x", 12), len(state["holes"]),
                                 "" if len(state["holes"]) == 1 else "s"))
        hero_pills.append('<span class="hpill">%d source%s · %s</span>'
                          % (len(state["sources"]),
                             "" if len(state["sources"]) == 1 else "s", _esc(stamp)))

    # --- passages ---
    passages_html, passages_txt, ptas = [], [], []
    for b in state["bindings"]:
        sp = next(s for s in state["specs"] if s["id"] == b["spec"])
        text = latest_prose(state, b["address"]) or ""
        status = ("accepted" if sp["id"] in state["done"] else "draft")
        cls = sp["label"].replace(" ", "-") if sp["label"] in ("objection", "linchpin") else ""
        paras = "".join("<p>%s</p>" % _esc(p)
                        for p in re.split(r"\n\s*\n", text) if p.strip())
        rec_html, rec_txt = [], []
        for cid in sp["claims"]:
            if is_computed(state, cid):
                deriv = node(state, cid).get("derivation") or {}
                inputs = computed_inputs(state, cid)
                in_links = ", ".join("<a href='#claim-%s'>%s</a>"
                                     % (_esc(i), _esc(i)) for i in inputs)
                has_expr, val, err = computed_eval(state, cid)
                ev = (" [ERR: %s]" % err if err is not None
                      else " [%s]" % val) if has_expr else ""
                rec_html.append("<b><a href='#claim-%s'>%s</a></b> &larr; "
                                "COMPUTED(%s): %s%s"
                                % (_esc(cid), _esc(cid), in_links,
                                   _esc(deriv.get("formula", "")), _esc(ev)))
                rec_txt.append("  %s <- COMPUTED(%s): %s%s"
                               % (cid, ", ".join(inputs),
                                  deriv.get("formula", ""), ev))
            for e in ground_edges(state, cid):
                grec = latest_grade_rec(state, e["source"], cid)
                stampd = (" " + grec["date"]) if grec.get("date") else ""
                rec_html.append("<b><a href='#claim-%s'>%s</a></b> &larr; "
                                "<a href='#src-%s'>%s</a> @ %s [%s%s]"
                                % (_esc(cid), _esc(cid), _esc(e["source"]),
                                   _esc(e["source"]), _esc(e["locator"]),
                                   _esc(grec.get("grade", "ungraded")), stampd))
                rec_txt.append("  %s <- %s @ %s [%s%s]"
                               % (cid, e["source"], e["locator"],
                                  grec.get("grade", "ungraded"), stampd))
            for h in state["holes"]:
                if h["claim"] == cid:
                    rec_html.append("<b><a href='#claim-%s'>%s</a></b> "
                                    "&larr; HOLE: %s"
                                    % (_esc(cid), _esc(cid), _esc(h["why"])))
                    rec_txt.append("  %s <- HOLE: %s" % (cid, h["why"]))
        receipts = (
            '<details class="rcpt-drawer"><summary>%s Receipts (%d)</summary>'
            '<div class="receipts">%s</div></details>'
            % (_ico("chev", 12), len(rec_html), "<br>".join(rec_html))
            if rec_html else "")
        head = "%s · %s" % (sp["label"], status)
        pta_id = "pt-%s" % sp["id"]
        ptas.append((pta_id, "\n".join(["[%s · %s]" % (sp["id"], head), text]
                                       + (["receipts:"] + rec_txt
                                          if rec_txt else []))))
        passages_html.append(
            '<article class="passage %s" id="passage-%s">'
            '<button class="pcopy" data-target="%s">copy</button>'
            '<h3>%s</h3>%s%s</article>'
            % (cls, _esc(sp["id"]), pta_id, _esc(head), paras, receipts))
        passages_txt += ["[%s · %s]" % (sp["id"], head), text]
        if rec_txt:
            passages_txt += ["receipts:"] + rec_txt
        passages_txt.append("")
    if not passages_html:
        note = "No prose written. The run ended in phase 1."
        passages_txt = [note, ""]

    # --- objections (for plain text export; shown visually in proof flow) ---
    obj_txt = []
    for e in state["edges"]:
        if e["kind"] != "attack":
            continue
        target, attacker = e["src"], e["dst"]
        fg_a = fully_grounded(state, attacker)
        fg_t = fully_grounded(state, target)
        status = ("STANDS, unanswered" if fg_a and not fg_t else
                  "grounded and answered" if fg_a else "not yet grounded")
        obj_txt.append("- %s %s [%s] (against %s)"
                       % (attacker, node(state, attacker)["text"], status, target))
    if not obj_txt:
        obj_txt = ["(none registered)"]

    # --- sources (clean icon-led cards on mobile, minimal table on desktop) ---
    src_ico_map = {"LIVE": ("ok", "check"), "WALLED": ("mid", "lock"),
                   "SAYS_OTHERWISE": ("bad", "x")}
    src_rows, src_txt = [], []
    for s in state["sources"]:
        g = latest_grade(state, s["id"]) or "ungraded"
        ref = ('<a class="src-title" href="%s">%s</a>' % (_esc(s["url"]), _esc(s["ref"]))
               if s.get("url") else '<span class="src-title">%s</span>' % _esc(s["ref"]))
        atts_html, atts_txt = [], []
        has_verified, has_drift = False, False
        for e in state["edges"]:
            if e.get("kind") == "ground" and e.get("source") == s["id"]:
                cg = latest_grade(state, s["id"], e["claim"]) or "ungraded"
                cbadge = (" <span class='badge %s'>%s</span>"
                          % (_BADGE_CLS.get(cg, "dead"), _esc(cg))
                          if cg != g else "")
                ctxt = (" [%s]" % cg) if cg != g else ""
                q = (' <blockquote>"%s"</blockquote>' % _esc(e["quote"])
                     if e.get("quote") else "")
                vbadge, vtxt = "", ""
                vc = vcheck_map.get((s["id"], e["claim"]))
                if vc and e.get("quote"):
                    if vc["ok"]:
                        has_verified = True
                        vbadge = " <span class='badge live' title='Quote verified in cached bytes (%s)'>bytes verified</span>" % _esc(vc.get("file", ""))
                        vtxt = " [bytes verified]"
                    elif vc["status"] == "DRIFTED":
                        has_drift = True
                        vbadge = " <span class='badge so' title='Segment not found verbatim in cached bytes'>quote drift</span>"
                        vtxt = " [quote drift]"
                atts_html.append("<a href='#claim-%s'>%s</a> @ %s%s%s%s"
                                 % (_esc(e["claim"]), _esc(e["claim"]),
                                    _esc(e["locator"]), cbadge, vbadge, q))
                atts_txt.append("%s @ %s%s%s%s"
                                % (e["claim"], e["locator"], ctxt, vtxt,
                                   (' :: "%s"' % e["quote"]) if e.get("quote") else ""))
        cls = _BADGE_CLS.get(g, "dead")
        st_tone, st_ico = src_ico_map.get(g, ("open", "open"))
        grec = latest_grade_rec(state, s["id"])
        cinfo = vcache["sources"].get(s["id"]) if vcache else None

        # Concise summary pills + tap-to-expand metadata/quotes
        gcell = "<span class='badge %s'>%s</span>" % (cls, _esc(g))
        if has_verified:
            gcell += " <span class='badge live'>bytes verified</span>"
        elif has_drift:
            gcell += " <span class='badge so'>quote drift</span>"
        meta_bits = []
        if grec.get("date"):
            meta_bits.append("graded %s" % grec["date"])
        if grec.get("note"):
            meta_bits.append(grec["note"])
        if cinfo:
            dom_tag = " + DOM" if cinfo.get("dom_file") else ""
            meta_bits.append("cached · sha256:%s%s" % (cinfo["sha256"], dom_tag))
        meta_html = "".join("<span class='gdate'>%s</span>" % _esc(m) for m in meta_bits)
        att_body = "<br>".join(atts_html) if atts_html else "not attached"
        if atts_html or meta_html:
            sum_lbl = ("%d quote%s &amp; receipt" % (len(atts_html), "" if len(atts_html) == 1 else "s")
                       if atts_html else "Archive details")
            att_cell = (
                '<details class="src-drawer"><summary>%s %s</summary>'
                '<div class="src-att">%s%s</div></details>'
                % (_ico("chev", 12), sum_lbl, att_body, meta_html))
        else:
            att_cell = "<span class='meta'>not attached</span>"
        row_cls = " class='row-walled'" if g == "WALLED" else ""
        src_rows.append(
            "<tr id='src-%s'%s><td class='mono col-id'>%s</td>"
            "<td><div class='src-head'><span class='c-ico %s'>%s</span>%s</div></td>"
            "<td>%s</td><td class='col-att'>%s</td></tr>"
            % (_esc(s["id"]), row_cls, _esc(s["id"]),
               st_tone, _ico(st_ico, 13), ref, gcell, att_cell))

        gtxt = g + ((", graded " + grec["date"]) if grec.get("date") else "")
        if grec.get("note"):
            gtxt += "; " + grec["note"]
        if cinfo:
            gtxt += "; cached sha256:" + cinfo["sha256"]
        src_txt.append("%s. %s [%s]%s" % (s["id"], s["ref"] +
                       ((" <" + s["url"] + ">") if s.get("url") else ""), gtxt,
                       ("\n    " + "\n    ".join(atts_txt)) if atts_txt else ""))

    # --- dead-claim ledger ---
    ledger_html = ledger_txt = ""
    if close_res[0] == "BROKEN":
        cid, cause = close_res[1], close_res[2]
        detail = []
        for g in state["grades"]:
            if g["grade"] == "SAYS_OTHERWISE" and g.get("claim") == cid:
                detail.append("source %s says otherwise%s"
                              % (g["source"],
                                 (': "%s"' % g["quote"]) if g.get("quote") else ""))
        for h in state["holes"]:
            if h["claim"] == cid:
                detail.append("declared hole: %s" % h["why"])
        if is_computed(state, cid):
            deriv = node(state, cid).get("derivation") or {}
            has_expr, val, err = computed_eval(state, cid)
            ev = (" -> error: %s" % err if err is not None
                  else " -> %s" % val) if has_expr else ""
            detail.append("computed from %s: %s%s"
                          % (", ".join(computed_inputs(state, cid)),
                             deriv.get("formula", ""), ev))
        ledger_html = ('<div class="ledger"><strong>Failed claim:</strong> '
                       '<a class="cid" href="#claim-%s">%s</a> %s'
                       '<br><strong>Cause:</strong> %s'
                       % (_esc(cid), _esc(cid),
                          _esc(node(state, cid)["text"]), _esc(cause)))
        ledger_html += "".join("<br>%s" % _esc(d) for d in detail) + "</div>"
        ledger_txt = ("DEAD CLAIM: %s %s\nCAUSE: %s\n%s"
                      % (cid, node(state, cid)["text"], cause, "\n".join(detail)))

    # --- trail ---
    trail_lines = ["  ".join("%s=%s" % kv for kv in t.items())
                   for t in state["trail"]]
    trail_html = "".join(
        "<div class='tline'><span class='tev'>%s</span>%s</div>"
        % (_esc(t.get("event", "?")),
           _esc("  ".join("%s=%s" % kv for kv in t.items()
                          if kv[0] != "event")))
        for t in state["trail"])

    # --- verdict sentence (plain text export) ---
    vmap = {"SUPPORTED": "The graph closed: every claim is grounded in a live "
                         "source at a named locator, the objections are grounded "
                         "and answered, and the linchpin holds.",
            "UNDECIDED": "The graph has not closed and has not broken. The burden "
                         "of proof is not yet carried either way.",
            "REFUTED": "The graph broke before any prose was written. Refutation "
                       "here costs research, never a manuscript."}
    vsent = vmap[vclass]
    if close_res[0] == "OPEN" and close_res[1]:
        vsent += " Still floating: %s." % ", ".join(close_res[1])

    flow_html = _proof_flow_html(state, close_res, vcheck_map=vcheck_map)
    tree_txt = "\n".join(_tree_text(state, root["id"])) if state["nodes"] else ""

    # --- plain text version (the copy target) ---
    txt = "\n".join([
        "CLAIMGROUND REPORT  (claimground v%s)" % VERSION,
        "Hypothesis: %s" % root["text"],
        "Verdict: %s" % v,
        "Date: %s" % stamp,
        "Status: %s" % stats_txt, "",
        "== VERDICT ==", vsent] +
        ([ledger_txt, ""] if ledger_txt else [""]) + [
        "== THE WORK =="] + passages_txt + [
        "== THE ARGUMENT ==", tree_txt, "",
        "== OBJECTIONS =="] + obj_txt + ["",
        "== SOURCES =="] + src_txt + ["",
        "== TRAIL =="] + trail_lines + ["",
        "Method: claim graph first, prose second. Every claim above traces "
        "to a source at a named locator or is flagged as a hole. "
        "github.com/ctavolazzi/claimground"])

    work_sec = (
        "<section id='sec-work'><h2>Verified prose</h2>%s</section>"
        % "".join(passages_html) if passages_html else "")

    tc = _theme_config(th)
    extra_css = tc["css"]
    bcls = tc["bcls"]
    brand = tc["brand"]
    page_title = tc["title_fmt"] % _esc(title[:70])
    page = "\n".join([
        "<!-- claimground report v%s -->" % VERSION,
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>%s</title>" % page_title,
        "<style>%s%s</style></head><body%s>" % (_CSS, extra_css, bcls),
        "<header class='top'><div class='brand'>%s</div>" % brand,
        "<div class='chip %s'>%s<span>%s</span></div>" % (vclass, _ico(v_ico, 12), _esc(v)),
        "<nav class='toc'><a href='#sec-verdict'>verdict</a>"
        "<a href='#sec-flow'>proof</a><a href='#sec-argument'>diagram</a>"
        + ("<a href='#sec-work'>prose</a>" if passages_html else "")
        + "<a href='#sec-sources'>sources</a><a href='#sec-trail'>trail</a></nav>",
        "<button id='copybtn' data-label='Copy'>Copy</button></header>",
        "<main>",
        "<section id='sec-verdict'>"
        "<div class='verdict-card %s' id='claim-%s'>"
        "<div class='v-head'>"
        "<div class='v-emblem %s'>%s</div>"
        "<div><p class='verdict-line'>%s</p><p class='v-why'>%s</p></div>"
        "</div>"
        "<h1 class='hero-claim'>%s</h1>"
        "<div class='hero-bar'><div class='hero-pills'>%s</div>"
        "<a class='rwatch-link' href='#sec-argument' id='rwatch'>%s Replay</a>"
        "</div></div></section>"
        % (vclass, _esc(root["id"]), vclass, _ico(v_ico, 22),
           _esc(v), _esc(v_short), _esc(root["text"]),
           "".join(hero_pills), _ico("play", 12)),
        "<section id='sec-flow'>%s</section>" % flow_html,
        "<section id='sec-argument'><h2>Diagram &amp; Replay</h2>"
        "<div id='replayroot'>%s<div class='capbar' id='capbar'></div>"
        "%s<div id='rlog'></div></div></section>"
        % (_replay_controls(len(rsteps)), _svg_map(state)),
        work_sec,
        "<section id='sec-sources'><h2>Sources</h2>"
        "<table class='sources'><thead><tr><th>id</th>"
        "<th>source</th><th>status</th><th>receipts</th></tr></thead>"
        "<tbody>%s</tbody></table></section>" % "".join(src_rows),
        "<details class='audit-drawer'><summary>"
        "<span>Audit metrics · %d judgments (%.1f/leaf)</span>"
        "<span class='chev'>%s</span></summary>%s</details>"
        % (jstats["total"], jstats["per_leaf"], _ico("chev", 14), stats_html),
        "<details id='sec-trail'><summary>Trail (%d events)</summary>"
        "<div class='trailbox'>%s</div></details>"
        % (len(trail_lines), trail_html),
        "<footer>claim graph first, prose second. Generated by "
        "<a href='https://github.com/ctavolazzi/claimground'>"
        "claimground</a> v%s.</footer>" % VERSION,
        "</main>",
        "<textarea id='copytext' readonly>%s</textarea>" % _esc(txt),
        "".join("<textarea class='ptext' id='%s' readonly>%s</textarea>"
                % (_esc(pid), _esc(pt)) for pid, pt in ptas),
        "<script>const TIMELINE = %s;</script>"
        % json.dumps(rsteps, ensure_ascii=False).replace("</", "<\\/"),
        "<script>%s</script>" % _JS,
        "</body></html>"])

    Path(out_path).write_text(page, encoding="utf-8")
    return out_path


# =====================================================================
# CLI
# =====================================================================

def _load(path):
    state = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("nodes", "edges", "sources", "grades", "holes", "linchpin",
                "leaves", "specs", "bindings", "prose", "trail", "done"):
        state.setdefault(key, [])
    return state


def _save(path, state):
    Path(path).write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n",
                          encoding="utf-8")


def _out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _pop_flag_val(args, flag, default=None):
    out, val, i = [], default, 0
    while i < len(args):
        if args[i] == flag and i + 1 < len(args):
            val = args[i + 1]
            i += 2
        else:
            out.append(args[i])
            i += 1
    return val, out


def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 1
    cmd, path = argv[1], argv[2]
    try:
        state = _load(path)
    except (OSError, json.JSONDecodeError) as exc:
        _out({"error": "failed to load %s: %s" % (path, exc)})
        return 1
    rest = argv[3:]

    if cmd == "validate":
        checks = validate(state)
        ok = all(c["ok"] for c in checks)
        _out({"ok": ok, "checks": checks})
        return 0 if ok else 1
    elif cmd == "fetch":
        cdir, rem = _pop_flag_val(rest, "--cache-dir", str(Path(path).parent / "cache"))
        res = fetch_sources(state, cdir, refresh="--refresh" in rem, use_dom="--dom" in rem)
        _out(res)
        return 1 if res["errors"] else 0
    elif cmd == "verify":
        cdir, rem = _pop_flag_val(rest, "--cache-dir", str(Path(path).parent / "cache"))
        strict = "--strict" in rem
        res = verify_cache(state, cdir)
        _out(res)
        return 0 if (res["strict_ok"] if strict else res["ok"]) else 1
    elif cmd == "close":
        res = try_close(state)
        if res[0] == "BROKEN" and "--record" in rest:
            already = any(t.get("event") == "verdict" for t in state["trail"])
            if not already:
                record_refuted(state, res[1], res[2])
                _save(path, state)
        _out({"state": res[0], "detail": list(res[1:])})
    elif cmd == "plan":
        if state["specs"]:
            _out({"error": "already planned"})
            return 1
        if try_close(state)[0] != "CLOSED":
            _out({"error": "graph is not CLOSED; phase 2 is unreachable"})
            return 1
        specs = plan_passages(state)
        if "--apply" in rest:
            materialize(state, specs)
            _save(path, state)
        _out({"applied": "--apply" in rest, "specs": specs})
    elif cmd == "fill":
        if len(rest) < 2:
            _out({"error": "usage: fill state.json <spec_id> <prose.txt>"})
            return 1
        spec_id, prose_file = rest[0], rest[1]
        if not any(b["spec"] == spec_id for b in state["bindings"]):
            _out({"error": "unknown spec: " + spec_id})
            return 1
        fill(state, spec_id, Path(prose_file).read_text(encoding="utf-8").strip())
        _save(path, state)
        _out({"filled": spec_id})
    elif cmd == "check":
        if not rest:
            _out({"error": "usage: check state.json <spec_id> [--accept]"})
            return 1
        spec_id = rest[0]
        sp = next((s for s in state["specs"] if s["id"] == spec_id), None)
        if sp is None:
            _out({"error": "unknown spec: " + spec_id})
            return 1
        text = latest_prose(state, _address_of(state, spec_id))
        recs = mechanical(state, text, sp["target"])
        for r in recs:
            r["layer"] = 1
        an = analyze(state, text, sp["claims"])
        recs.append({"layer": 2, "check": "extract.checkable", "ok": True,
                     "detail": "%d of %d sentence(s) assert something "
                     "checkable" % (len(an["checkable"]),
                                    len(an["sentences"]))})
        recs.append({"layer": 3, "check": "map.grounded",
                     "ok": not an["unmapped"],
                     "detail": ("every checkable sentence maps to the graph"
                                if not an["unmapped"] else
                                "%d checkable sentence(s) map to nothing"
                                % len(an["unmapped"]))})
        uncovered = [cid for cid in sp["claims"] if not an["mapping"][cid]]
        recs.append({"layer": 4, "check": "coverage.expressed",
                     "ok": not uncovered,
                     "detail": ("every claim in the spec is expressed"
                                if not uncovered else
                                "silently omitted: %s"
                                % ", ".join(uncovered))})
        num_bad, quote_bad = custody_checks(state, an, sp["claims"])
        recs.append({"layer": 5, "check": "custody.numbers",
                     "ok": not num_bad,
                     "detail": ("every numeral traces to a claim or its "
                                "source quote" if not num_bad else
                                "; ".join(num_bad))})
        recs.append({"layer": 5, "check": "custody.quotes",
                     "ok": not quote_bad,
                     "detail": ("no quoted string without a recorded "
                                "source quote" if not quote_bad else
                                "invented or drifted: %s"
                                % "; ".join(quote_bad))})
        ok = all(r["ok"] for r in recs)
        if ok and "--accept" in rest and spec_id not in state["done"]:
            state["done"].append(spec_id)
            state["trail"].append({"event": "spec_done", "spec": spec_id,
                                   "layers": 5, "checks": len(recs),
                                   "extracted": len(an["checkable"])})
            _save(path, state)
        _out({"ok": ok, "records": recs,
              "extracted": len(an["checkable"]),
              "unmapped": an["unmapped"], "uncovered": uncovered,
              "accepted": ok and "--accept" in rest})
        return 0 if ok else 1
    elif cmd == "verdict":
        _out({"verdict": verdict(state), "judgments": judgment_stats(state)})
    elif cmd == "render":
        cdir, rem = _pop_flag_val(rest, "--cache-dir", None)
        theme, rem = _pop_flag_val(rem, "--theme", None)
        if not rem:
            _out({"error": "usage: render state.json <out.html> [--cache-dir dir] [--theme tavern|sts]"})
            return 1
        auto_cache = Path(path).parent / "cache"
        use_cache = cdir or (str(auto_cache) if auto_cache.exists() else None)
        out = render(state, rem[0], cache_dir=use_cache, theme=theme)
        _out({"written": str(out), "verdict": verdict(state),
              "cache_verified": bool(use_cache), "theme": _resolve_theme(state, theme)})
    elif cmd == "argdown":
        if not rest:
            _out({"error": "usage: argdown state.json <out.argdown>"})
            return 1
        Path(rest[0]).write_text(to_argdown(state), encoding="utf-8")
        _out({"written": rest[0], "note": "export only; '+' means support "
              "in Argdown but necessary-condition in claimground"})
    elif cmd == "map":
        theme, rem = _pop_flag_val(rest, "--theme", None)
        compact = "--mobile" in rem
        pos = [a for a in rem if a != "--mobile"]
        if not pos:
            _out({"error": "usage: map state.json <out.svg> [--mobile] [--theme tavern|sts]"})
            return 1
        Path(pos[0]).write_text(map_svg_standalone(state, compact=compact, theme=theme), encoding="utf-8")
        _out({"written": pos[0], "layout": "mobile" if compact else "desktop",
              "theme": _resolve_theme(state, theme),
              "note": "standalone SVG, print-ready"})
    elif cmd == "replay":
        theme, rem = _pop_flag_val(rest, "--theme", None)
        compact = "--mobile" in rem
        pos = [a for a in rem if a != "--mobile"]
        if not pos:
            _out({"error": "usage: replay state.json <out.html> [--mobile] [--theme tavern|sts]"})
            return 1
        Path(pos[0]).write_text(to_replay(state, compact=compact, theme=theme), encoding="utf-8")
        _out({"written": pos[0], "layout": "mobile" if compact else "desktop",
              "theme": _resolve_theme(state, theme),
              "note": "animated run replay; open in a browser, or deep-link #step=N / #step=end"})
    elif cmd == "gif":
        theme, rem = _pop_flag_val(rest, "--theme", None)
        compact = "--mobile" in rem
        pos = [a for a in rem if a != "--mobile"]
        if not pos:
            _out({"error": "usage: gif state.json <out.gif> [width_cap] [--mobile] [--theme tavern|sts]"})
            return 1
        try:
            cap = int(pos[1]) if len(pos) > 1 else 1600
        except ValueError:
            _out({"error": "width_cap must be an integer"})
            return 1
        res = export_gif(state, pos[0], cap, compact=compact, theme=theme)
        _out(res)
        return 1 if "error" in res else 0
    else:
        print(__doc__)
        return 1
    return 0


def cli():
    sys.exit(main(sys.argv))


if __name__ == "__main__":
    cli()
