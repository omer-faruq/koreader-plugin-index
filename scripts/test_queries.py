"""Run the ranking quality suite against the freshly built index.

Exits non-zero when a known answer drops out of the top three, so a change to
the ranking that makes recommendations worse fails where its author sees it.

With `--unattended`, which is how the scheduled build runs it, a lost ranking
is reported and the build goes on: see `gate`.
"""

import argparse
import json
import os
import pathlib
import sys
import tomllib

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import rank  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX = ROOT / "docs" / "index.json"
CASES = ROOT / "tests" / "queries.toml"

TOP_N = 3


def breakdown(entry, tokens, raw_words=()):
    """Per-field hit counts, so a loss can be diagnosed rather than guessed at."""
    fields = {
        "kw": (rank.WEIGHT_KEYWORD, " ".join(entry.get("keywords", [])), False),
        "purp": (rank.WEIGHT_PURPOSE, entry.get("purpose", ""), False),
        "desc": (rank.WEIGHT_DESCRIPTION, entry.get("description", ""), False),
        "cat": (rank.WEIGHT_CATEGORY, " ".join(entry.get("categories", [])), False),
        "name": (rank.WEIGHT_NAME, " ".join(rank.name_words(rank.name_of(entry))), True),
    }
    parts = []
    for label, (weight, text, substring) in fields.items():
        n = rank._hits(tokens, text, substring)
        if n:
            parts.append(f"{label}×{n}={weight * n:.1f}")
    # Named even when it is absent: "the query was this plugin's own name and
    # it still lost" and "the name never matched" are different diagnoses, and
    # a line that only appears on a win cannot tell them apart.
    if rank.title_match(entry, tokens, raw_words):
        parts.append(f"title=+{rank.TITLE_BONUS:.1f}")
    tier = entry.get("tier", "?")
    parts.append(f"tier{tier}={rank.TIER_BONUS.get(tier, 0):+.1f}")
    parts.append(f"★{entry.get('stars', 0)}")
    return " ".join(parts)


def explain_failure(entries, query, expected, top):
    """Show why the expected answer lost to whatever won.

    Tuning ranking against a bare pass/fail is guesswork; the interesting
    number is always which field the expected entry failed to match on.
    """
    tokens = rank.tokenise(query)
    raw = rank.query_words(query)
    by_id = {e["id"]: e for e in entries}
    print(f"          tokens: {tokens}")
    for label, entry_id in [("want", expected[0]), ("won ", top[0] if top else None)]:
        entry = by_id.get(entry_id) if entry_id else None
        if not entry:
            print(f"          {label} {entry_id}: NOT IN INDEX")
            continue
        total = rank.score(entry, tokens, raw)
        print(f"          {label} {entry_id}  = {total:.1f}   {breakdown(entry, tokens, raw)}")
        if label == "want":
            print(f"               keywords: {(entry.get('keywords') or [])[:12]}")
            print(f"               purpose:  {(entry.get('purpose') or '')[:110]}")


# Floors, not targets. Measured on the August 2026 catalogue: 92.6% of plugins
# were reachable in English and 2.4% had no prose at all. These sit far enough
# below that to survive the catalogue growing a Chinese-documented tail, and
# close enough to catch the failure they exist for -- extraction silently
# returning nothing, or the English view of a non-English README breaking and
# taking a whole language back out of the index. A ratio rather than a count,
# because the catalogue grows and a count would need editing every few months.
MIN_ENGLISH_SHARE = 0.85
MAX_SILENT_SHARE = 0.05

# Every case names a third-party repository, and any of them can be deleted,
# renamed or transferred overnight by someone with no idea this suite exists.
# That is not a ranking regression, and failing on it stops the nightly build
# from publishing anything at all -- an unrelated stranger's `git push` taking
# the site down until a human edits a TOML file. This build runs unattended by
# design, so it has to survive the ecosystem moving under it.
#
# Three steps, in order of how much is still known.
#
# The owner was always incidental. A case asks "does a reading-streak tracker
# win for this query", and `advokatb/readingstreak.koplugin` is how that was
# spelled on the day it was written. When that exact id is gone, any plugin of
# the same name answers the same question, and the catalogue is full of forks
# that outlive their originals. So a case repoints itself by name first.
#
# Only when nothing of that name is left anywhere is the case genuinely about
# something the ecosystem no longer has. It is reported and skipped, not failed.
#
# A substitute can still lose the query its original won, and that is not a
# failure either. Tier and purpose in curation.toml are keyed by id, on
# purpose: a repository must not inherit a hand-given tier by taking a name.
# So the substitute competes on its own README, without the curation that put
# the original in the top three. What is missing is a line of TOML only a
# human may write. It is reported, loudly, and the site keeps publishing.
#
# With a ceiling, because the same symptom has a second cause: if extraction
# breaks or the index is truncated, *everything* goes missing at once, and a
# suite that quietly skipped its way to green would be the worst possible
# outcome. Churn takes out one case at a time; a broken build takes out most.
MAX_RETIRED_SHARE = 0.25


def slug_of(name):
    """A plugin's name with the owner, the suffix and the punctuation gone."""
    return "".join(rank.name_words(name.split("/", 1)[-1]))


def resolve(expected, entries, by_id):
    """Which entries a case is really about, now.

    Returns the ids to judge against and how they were arrived at: `None` when
    the case still names something in the index, or the substitutes found by
    name when it does not.
    """
    live = [want for want in expected if want in by_id]
    if live:
        return live, None
    # Short names are not distinctive enough to repoint on -- `sync` would
    # match half the catalogue -- and the same floor is used for deciding a
    # name is a name at all.
    wanted = {slug_of(want) for want in expected}
    wanted = {slug for slug in wanted if len(slug) >= rank.MIN_TITLE_SLUG}
    if not wanted:
        return [], None
    moved = [e["id"] for e in entries if slug_of(rank.name_of(e)) in wanted]
    return moved, (moved or None)


def verdict(live, substitutes, top):
    """`ok`, `fail`, or `lost` for a repointed plugin that did not place."""
    if any(want in top for want in live):
        return "ok"
    return "lost" if substitutes else "fail"


def gate(failed, unjudged, total, unattended):
    """Why this index must not be published; empty when it may be.

    The same failed case means two different things. In a run somebody
    started, the code or the curation has usually just changed, the author is
    looking, and a known answer leaving the top three is theirs to fix before
    it ships. In the scheduled run nothing changed but the ecosystem: an owner
    rewrote a description, a newer plugin earned its place, an account was
    closed. Refusing to publish then does not protect the ranking -- the new
    ranking is simply what the catalogue now says -- it only freezes the site
    on yesterday's index until a human turns up, and this build is meant to
    need none.

    So unattended, a failed case is excused the way a moved or vanished one
    is, under the same ceiling. A few cases drifting is the world moving; most
    of them at once is a broken index, and that still stops everything.
    """
    reasons = []
    if failed and not unattended:
        reasons.append(f"{failed}/{total} failed")
    excused = unjudged + (failed if unattended else 0)
    if excused > MAX_RETIRED_SHARE * total:
        reasons.append(f"{excused}/{total} cases lost their answer, over the "
                       f"{MAX_RETIRED_SHARE:.0%} ceiling -- that is an index "
                       f"problem, not repositories going away")
    return reasons


def annotate(message):
    """Put a warning on the run's summary page, where a green build is read."""
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning title=Ranking suite::{message}")


def check_coverage(index):
    """Refuse a run that can no longer be searched, whatever it ranks.

    The query cases above measure whether the right answer wins. They cannot
    see an entry that dropped out of contention entirely: a plugin scoring zero
    against every query never appears in any case, so the suite stays green
    while the catalogue quietly shrinks underneath it.
    """
    coverage = index.get("coverage")
    if not coverage:
        # An index built before coverage existed. Not a failure -- there is
        # simply nothing to check, and saying so beats a confusing pass.
        print("  no coverage block in the index; skipping")
        return []
    total = coverage.get("plugins") or 1
    english = coverage["english"] / total
    silent = coverage["silent"] / total
    problems = []
    print(f"  reachable in English {english:.1%} (floor {MIN_ENGLISH_SHARE:.0%})")
    print(f"  no prose at all      {silent:.1%} (ceiling {MAX_SILENT_SHARE:.0%})")
    if english < MIN_ENGLISH_SHARE:
        problems.append(
            f"only {english:.1%} of plugins are reachable in English, "
            f"below the {MIN_ENGLISH_SHARE:.0%} floor")
    if silent > MAX_SILENT_SHARE:
        problems.append(
            f"{silent:.1%} of plugins have no prose at all, "
            f"above the {MAX_SILENT_SHARE:.0%} ceiling")
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--unattended", action="store_true",
                        help="report lost rankings instead of failing on them")
    args = parser.parse_args()

    # The failure explanation prints stars and plugin names, and a Windows
    # console defaults to cp1252 -- so the one path that says why a case failed
    # died with a UnicodeEncodeError instead of saying anything, on the machine
    # most likely to be reading it. The runner is UTF-8 and never saw this.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    if not INDEX.exists():
        print(f"no index at {INDEX} -- run build.py first", file=sys.stderr)
        return 1

    with INDEX.open(encoding="utf-8") as handle:
        index = json.load(handle)
    entries = index.get("plugins", [])
    with CASES.open("rb") as handle:
        cases = tomllib.load(handle).get("case", [])

    print("coverage")
    coverage_problems = check_coverage(index)
    for problem in coverage_problems:
        print(f"  FAIL  {problem}", file=sys.stderr)
    print()

    print(f"{len(cases)} queries against {len(entries)} plugins\n")

    by_id = {e["id"]: e for e in entries}
    failures, retired, moved, lost = [], [], [], []
    for case in cases:
        query = case["query"]
        expected = case["expect_top3"]
        # Judged only against the answers that still exist. A case listing two
        # right answers where one has been deleted is still a live case.
        live, substitutes = resolve(expected, entries, by_id)
        if substitutes:
            moved.append((query, expected, substitutes))
        if not live:
            retired.append(query)
            print(f"  gone  {query}")
            print(f"          not in the index any more: {', '.join(expected)}")
            print(f"          got:                       "
                  f"{', '.join(e['id'] for e in rank.rank(entries, query, limit=TOP_N)) or '(nothing)'}")
            continue
        top = [e["id"] for e in rank.rank(entries, query, limit=TOP_N)]
        # Any one of the expected answers in the top three is a pass: several
        # cases legitimately have more than one right answer, and the point is
        # that the user is shown something that solves their problem.
        outcome = verdict(live, substitutes, top)
        print(f"  {'FAIL' if outcome == 'fail' else outcome.ljust(4)}  {query}")
        if outcome != "ok":
            print(f"          expected one of: {', '.join(live)}")
            print(f"          got:             {', '.join(top) or '(nothing)'}")
            explain_failure(entries, query, live, top)
            (lost if outcome == "lost" else failures).append((query, expected, live))

    print()
    if moved:
        print("Repointed by name -- the id in the file is gone, the plugin is not:")
        for query, expected, substitutes in moved:
            print(f"  {query}: {', '.join(expected)} -> {', '.join(substitutes)}")
        print()
    if retired:
        print(f"{len(retired)} case(s) name a plugin the index no longer has. "
              f"Retire or repoint them in {CASES.name}:")
        for query in retired:
            print(f"  {query}")
        print()
    if lost:
        print(f"{len(lost)} repointed case(s) no longer place. The plugin moved and its "
              f"curation did not follow -- repoint the id in curation.toml and {CASES.name}:")
        for query, expected, live in lost:
            print(f"  {query}: {', '.join(expected)} -> {', '.join(live)}")
            annotate(f"'{query}': {', '.join(expected)} is gone and "
                     f"{', '.join(live)} does not place without its curation. "
                     f"Repoint the id in curation.toml and {CASES.name}.")
        print()
    if failures and args.unattended:
        print(f"{len(failures)} case(s) lost their ranking and nobody is here to "
              f"judge why. Published anyway -- look at curation.toml and {CASES.name}:")
        for query, _, live in failures:
            print(f"  {query}: {', '.join(live)}")
            annotate(f"'{query}': {', '.join(live)} is no longer in the top "
                     f"{TOP_N}. Published anyway; the run's log says what won.")
        print()

    # Counted together: both are cases the suite could not really judge.
    unjudged = len(retired) + len(lost)
    reasons = gate(len(failures), unjudged, len(cases), args.unattended)
    if coverage_problems:
        reasons.append(f"{len(coverage_problems)} coverage floor(s) breached")
    if reasons:
        for reason in reasons:
            print(reason, file=sys.stderr)
        return 1
    drifted = len(failures)   # only non-zero here when unattended
    judged = len(cases) - unjudged - drifted
    notes = [f"{len(retired)} skipped"] if retired else []
    notes += [f"{len(lost)} waiting on curation"] if lost else []
    notes += [f"{drifted} lost their ranking"] if drifted else []
    print(f"all {judged} passed" + (f" ({', '.join(notes)})" if notes else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
