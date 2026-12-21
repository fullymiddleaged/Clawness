#!/usr/bin/env python3
"""
Claude Code hook for Clawness — rule retrieval with global + project layers.

How it works:
  1. Fires on every UserPromptSubmit
  2. Loads GLOBAL rules from ~/.claude/clawness/rules/ (always)
  3. Loads PROJECT rules from <project>/.clawness/rules/ (if they exist)
  4. Merges both into a single retriever
  5. Retrieves relevant rules for the current prompt
  6. Prints the rule block to stdout → Claude sees it as context

Install once, works everywhere. Project rules layer on top when present.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
from pathlib import Path

# Force UTF-8 on both stdin and stdout. On Windows these default to the locale
# code page (cp1252), which (a) mangles non-ASCII in a prompt read from stdin —
# em-dashes, accents, emoji — before we ever see it, and (b) mangles or crashes
# (UnicodeEncodeError) when emitting the rules/memory blocks, dropping injection.
# Claude speaks UTF-8 on both ends, so pin it regardless of platform.
# isinstance narrows to the class that actually defines reconfigure() — sys.stdin
# is typed TextIO, which doesn't — and skips an already-replaced stream.
for _stream in (sys.stdin, sys.stdout):
    if isinstance(_stream, io.TextIOWrapper):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from clawness.core import Clawness, load_rules, Rule, render_memory_block
    from clawness.session_state import (
        bump_prompt_count,
        context_snapshot_with_model,
        memory_changed,
        should_alert_context,
        should_show_full,
        take_compacted,
    )
except Exception:
    # Dependencies not ready yet (e.g. the SessionStart bootstrap is still
    # installing pyyaml). Degrade silently rather than erroring the prompt.
    sys.exit(0)


def find_global_rules() -> Path:
    """Global rules: next to this script, or CLAW_RULES_DIR override."""
    if env := os.environ.get("CLAW_RULES_DIR"):
        return Path(env)
    return Path(__file__).resolve().parent.parent / "rules"


def find_project_rules(cwd: str) -> Path | None:
    """Walk up from cwd looking for .clawness/rules/ in the project tree."""
    current = Path(cwd).resolve()
    # Walk up at most 10 levels looking for .clawness/rules/
    for _ in range(10):
        candidate = current / ".clawness" / "rules"
        if candidate.is_dir():
            return candidate
        # Also check for .git to stop at repo root
        if (current / ".git").exists():
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def find_project_memory(cwd: str) -> Path | None:
    """Walk up from cwd looking for .clawness/memory.md in the project tree.

    Mirrors find_project_rules so the lessons log sits beside the project rules
    and is discovered the same way (stop at the repo root)."""
    current = Path(cwd).resolve()
    for _ in range(10):
        candidate = current / ".clawness" / "memory.md"
        if candidate.is_file():
            return candidate
        if (current / ".git").exists():
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def detect_stack(cwd: str) -> set[str] | None:
    """Detect the project's stack domains for codebase-aware retrieval.

    Returns the set of detected domains (e.g. {"python","fastapi","general"}) when
    at least one language/framework is recognized, else None — and None means "do
    not penalize off-stack rules", so an unknown/empty project behaves exactly as
    before. Opt out entirely with CLAW_NO_STACK_FILTER. Fails open to None."""
    if os.environ.get("CLAW_NO_STACK_FILTER"):
        return None
    try:
        from clawness.core import _STACK_DOMAINS
        from clawness.init import scan_project

        # Scan the project root (the dir that holds .clawness/) when we found one,
        # else cwd — so detection matches where rules/memory are anchored.
        proj = find_project_rules(cwd)
        scan_root = proj.parent.parent if proj else Path(cwd)
        domains = set(scan_project(scan_root).get("domains", []))
        # Only enable the off-stack penalty once we actually recognize a language
        # or framework — otherwise we'd penalize everything on a bare/unknown repo.
        return domains if (domains & _STACK_DOMAINS) else None
    except Exception:
        return None


def suggest_actions(prompt: str, cwd: str = "") -> str:
    """Detect audit/review/perf intent and return a short, deterministic nudge
    so Claude reliably *offers* the relevant skill (auto-invocation alone isn't
    reliable). The skills themselves confirm before spawning agents, so this only
    surfaces the offer — it never runs anything."""
    p = prompt.lower()

    def has(*phrases: str) -> bool:
        return any(ph in p for ph in phrases)

    lines: list[str] = []
    security = has("security audit", "pentest", "penetration test", "red team",
                   "blue team", "vulnerabilit", "is this secure", "is it secure",
                   "security review", "security check", "owasp", "threat model",
                   "exploit")
    # A scan request is a narrower ask than an audit, but it lands in the same
    # skill, and it's the moment a missing scanner matters.
    # "sast" needs word boundaries: as a substring it matches "disaster".
    scan = bool(re.search(r"\bsast\b", p)) or has(
        "security scan", "static analysis", "secret scan",
        "semgrep", "codeql", "bandit", "gitleaks", "trivy")
    # Scoped to what's changing now: Claude Code's built-in /security-review covers
    # exactly that, and is cheaper than a whole-repo audit, so it's named first.
    diff = has("this change", "my change", "these changes", "this diff", "my diff",
               "this pr", "my pr", "pending change", "staged", "before i commit",
               "before i push", "this commit", "this branch")
    diff_security = diff and has("secure", "security", "vulnerab")
    # Hunting in someone else's code is a different workflow from auditing your
    # own: it ends in private disclosure, not a fix. It takes the place of the
    # audit offer rather than joining it, since the two would contradict.
    hunt = has("cve hunt", "hunt for cve", "hunting for cve", "hunt cves", "vuln hunt",
               "vulnerability research", "bug bounty", "variant analysis")
    # The verb alone ("report", "write up") is everyday; it needs a security object.
    report = has("write up", "writeup", "write-up", "write a report", "write the report",
                 "draft a report", "draft the report", "advisory", "disclos",
                 "report this to", "report it to", "to the maintainers") and has(
                 "vulnerab", "cve", "advisory", "exploit", "security finding", "bounty",
                 "disclos")
    if hunt:
        lines.append(
            "This resembles vulnerability research in someone else's code. Offer "
            "/clawness:vuln-hunt: it contains the target, reads its threat model, runs "
            "variant analysis on past fixes and clawness scan, and keeps only findings "
            "that are reachable, new and reproducible. It spawns a sub-agent, so ask "
            "before running."
        )
    if report:
        lines.append(
            "This asks for a vulnerability write-up. Offer /clawness:vuln-report: a "
            "short, advisory-shaped draft saved locally, which the user submits "
            "privately themselves."
        )
    if diff_security:
        lines.append(
            "This asks about the pending changes. Claude Code's built-in /security-review "
            "reviews exactly those; mention it as the quick option. /clawness:security-audit "
            "is the whole-repo pass with a findings ledger."
        )
    # A write-up is about a finding already in hand; offering an audit there is noise.
    if (security or scan or diff_security) and not hunt and not report:
        lines.append(
            "This resembles a security audit. Offer to run /clawness:security-audit — it "
            "enumerates the attack surface deterministically first (clawness scan, "
            "zero LLM tokens, identical every run), records findings in a ledger, "
            "then the red/blue teams adjudicate only what's NEW, so repeat passes "
            "converge instead of re-scanning blind. It spawns several sub-agents, so "
            "ask before running."
        )
    # A hunt runs SAST too (vuln-hunt step 3), so it gets the scanner line as well.
    if (security or scan or diff_security or hunt) and not os.environ.get("CLAW_NO_SAST_OFFER"):
        try:
            from clawness.sast import sast_line
            line = sast_line(cwd)
            if line:
                lines.append(line)
        except Exception:
            pass
    if has("code review", "review my code", "review the code", "review my changes",
           "review my pr", "pr review", "pull request", "before merging",
           "before i merge", "ready to merge"):
        lines.append(
            "This resembles a code review. Offer to run the adversarial review "
            "(/clawness:review) — confirm before running."
        )
    if has("performance audit", "perf audit", "performance review", "optimize performance",
           "n+1", "bottleneck", "profiling", "why is this slow", "too slow",
           "memory leak", "re-render", "rerender"):
        lines.append(
            "This resembles a performance review. Offer to run the performance audit "
            "(/clawness:perf) — confirm before running."
        )

    if not lines:
        return ""
    return "\n--- CLAWNESS SUGGESTED ACTIONS ---\n" + "\n".join(f"- {ln}" for ln in lines)


def context_note(event: dict, cwd: str, session_id: str) -> str:
    """Alert text when this session's context is getting full, else "".

    Imported lazily inside the function so a broken/absent context_watch can
    never stop the rules block from printing."""
    from clawness.context_watch import (
        assess, find_transcript, payload_window, read_context, render_alert,
    )

    transcript = find_transcript(event, cwd, session_id)
    if not transcript:
        return ""
    found = read_context(transcript)
    if not found:
        return ""
    tokens, model = found
    previous, previous_model = context_snapshot_with_model(session_id, tokens, model)
    alert = assess(tokens, previous_tokens=previous, model=model,
                   previous_model=previous_model, window=payload_window(event))
    if not alert or not should_alert_context(session_id, alert.level, key=model):
        return ""
    return render_alert(alert)


def model_advice_note(prompt: str, session_id: str, cwd: str) -> str:
    """Note text when the session's model tier looks mismatched to the task, else "".

    Only meaningful on the session's FIRST prompt: that's the earliest turn where
    both halves exist — the model (stashed at SessionStart, the only event that
    receives it) and a task to weigh it against. Lazily imported for the same
    reason as context_note: this must never be able to stop the rules block."""
    from clawness.model_advisor import (
        assess, normalize_tier, read_settings_model, render_advice, should_advise,
    )
    from clawness.plan import find_project_root
    from clawness.session_state import recorded_model

    tier = normalize_tier(recorded_model(session_id) or read_settings_model())
    advice = assess(prompt, tier)
    if advice is None:
        return ""
    # Ledger check last, so a prompt that wouldn't have advised anyway never
    # burns this project's one-shot for the tier.
    if not should_advise(find_project_root(Path(cwd)), advice.tier):
        return ""
    return render_advice(advice)


def main() -> None:
    try:
        raw = sys.stdin.read()
        event = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, IOError):
        event = {}

    prompt = (
        event.get("prompt")
        or event.get("user_prompt")
        or event.get("message")
        or event.get("user_message")
        or event.get("query")
        or ""
    )

    if not prompt:
        sys.exit(0)

    cwd = event.get("cwd", os.getcwd())
    budget = int(os.environ.get("CLAW_BUDGET", "4000"))
    top_k = int(os.environ.get("CLAW_TOP_K", "5"))

    # --- Session-aware re-injection ---
    # The mandatory block is identical every prompt, yet re-sent in full on
    # every single turn. Show it in full on prompt 1 and every CLAW_FULL_EVERY
    # prompts after (default 5); abbreviate to an id list in between — the
    # rules stay just as binding, only their re-statement is compressed.
    # CLAW_FULL_EVERY=1 restores the old always-full behavior. Any failure in
    # the session-state lookup defaults to a full render (fail toward showing
    # more, never less).
    session_id = event.get("session_id", "") or ""
    try:
        full_every = int(os.environ.get("CLAW_FULL_EVERY", "5"))
    except ValueError:
        full_every = 5
    prompt_count = bump_prompt_count(session_id)
    # After a compaction the full text was summarised away, so the next prompt
    # re-states it whatever the cadence says. take_compacted runs either way so
    # the one-shot flag is always consumed.
    compacted = take_compacted(session_id)
    show_full = should_show_full(prompt_count, full_every) or compacted

    # --- Detect the project's stack (codebase-aware retrieval) ---
    # Off-stack language/framework rules then face a higher relevance floor, so a
    # vague prompt in a Python repo won't surface SQL/Capacitor/React noise — while
    # a genuinely strong cross-domain match still gets through. Scanned fresh each
    # prompt (~3ms) so a mid-session dependency is picked up immediately. If no
    # language/framework is recognized (unknown stack), pass None → no penalty.
    stack_domains = detect_stack(cwd)

    # --- Load global rules (always) ---
    global_dir = find_global_rules()
    if not global_dir.exists():
        sys.exit(0)

    # Pure-Python lexical + concept retrieval — ~1ms, no model, no deps beyond
    # PyYAML. build_index=False: defer the BM25/TF-IDF build until project rules
    # (below) are merged in, so a project with .clawness/rules/ only builds the
    # index once instead of once for global-only then again for the merged set.
    wl = Clawness(global_dir, context_budget=budget, top_k=top_k,
                  stack_domains=stack_domains, build_index=False)

    # --- Load project rules (if present) ---
    project_dir = find_project_rules(cwd)
    if project_dir and project_dir.exists():
        proj_ranked, proj_mandatory = load_rules(project_dir)
        if proj_ranked or proj_mandatory:
            wl.add_rules(proj_ranked, proj_mandatory)

    wl.build_index()

    block = wl.retrieve(prompt, abbreviate_mandatory=not show_full)

    # --- Inject project memory (lessons-learned log), if present ---
    # Memory is RETRIEVED, not dumped: pinned `## Always` entries plus the few
    # lessons that match this prompt (see clawness/memory.py). That's a handful
    # of lines however long the log gets, so it ships every turn rather than
    # riding the mandatory block's cadence — abbreviating a block that's already
    # prompt-specific and ~3 lines would save nothing and lose the match.
    # A file that changed this session forces its newest entries in regardless of
    # match, so a lesson written mid-session is never invisible on the next turn.
    memory_path = find_project_memory(cwd)
    if memory_path:
        try:
            mem_budget = int(os.environ.get("CLAW_MEMORY_BUDGET", "1200"))
        except ValueError:
            mem_budget = 1200
        memory_block = render_memory_block(
            memory_path,
            char_budget=mem_budget,
            query=prompt,
            force_recent=memory_changed(session_id, memory_path),
        )
        if memory_block:
            block = block + "\n\n" + memory_block

    # --- Context-pressure watch ---
    # Reads the session's own transcript to see how full the window is, and warns
    # once per level so a long session gets told BEFORE it degrades or auto-
    # compacts. Rides this hook rather than a separate one: it's a file tail plus
    # two small reads (~1.5ms), not worth another process spawn per prompt. Wrapped
    # whole — a session that can't be measured must never break the prompt.
    if not os.environ.get("CLAW_NO_CONTEXT_WATCH"):
        try:
            note = context_note(event, cwd, session_id)
            if note:
                block = block + "\n\n" + note
        except Exception:
            pass

    # --- Model-tier advisor (first prompt only) ---
    # Evidence, not a verdict: the note reports the signals and lets Claude decide
    # whether to raise it, so a wrong heuristic usually dies here instead of
    # reaching the user. Speaks at most once per project per tier. Wrapped whole
    # and fails SILENT (not open, unlike the context watch) — an unprompted wrong
    # opinion about someone's spend costs more than saying nothing.
    if prompt_count == 1 and not os.environ.get("CLAW_NO_MODEL_ADVISOR"):
        try:
            note = model_advice_note(prompt, session_id, cwd)
            if note:
                block = block + "\n\n" + note
        except Exception:
            pass

    suggestions = suggest_actions(prompt, cwd)
    if suggestions:
        block = block + "\n" + suggestions
    print(block)


if __name__ == "__main__":
    main()
