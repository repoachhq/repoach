#!/usr/bin/env bash
# scripts/safe_merge.sh — gated wrapper around ``gh pr merge``.
#
# When the GitHub Actions budget is exhausted (the workflows fail in 4 s)
# the merge gate must live client-side.  This wrapper enforces, in order:
#
# 1. PR base is ``develop`` (never ``main`` — convention says the user
#    does ``develop → main`` manually).
# 2. Local checkout sync : check out the PR's head branch and fast-merge
#    the current ``origin/develop`` tip into it, so the gates below test
#    the post-merge state, not the PR's branch in isolation
#    (SP-SAFE-MERGE-AUTO-CHECKOUT — the prior version ran
#    ``ci_local.sh`` against the user's current working tree, which
#    could be on ``develop`` instead of the PR's branch and would
#    silently test the wrong code).  FORK PRs (``isCrossRepository``)
#    never get a local checkout nor a local merge: untrusted code must
#    not execute on the operator's machine (SP-SAFE-MERGE-FORK-ISOLATION,
#    threat T11) — the local checkout stays on the trusted branch.
# 3. ``scripts/ci_local.sh`` (full parity with .github/workflows/ci.yml).
#    Skipped for fork PRs (T11): their CI runs on GitHub-hosted runners
#    and is verified by the pure gate in step 5, not locally.
# 4. ``repoach review pr <N>`` (review-bot team runs locally over NIM)
#    — refreshes the findings ledger at head before the gate reads it.
# 5. Pure evidence-first merge gate (SP-VERDICT-FLIP 10a):
#    ``repoach review gate <N>`` re-verifies the ledger at head and
#    decides on facts (CI green, zero blocking findings surviving
#    re-verification, complete review, spec coverage), NOT the forgeable
#    archive 4/4-APPROVE verdict the prior version parsed. The gate's
#    JSON and exit code are read by ``repoach.review.safe_merge_verdict``
#    (SP-SAFE-MERGE-NAMES-AN-ALREADY-MERGED-PR), which names one verdict:
#    merge-ready (exit 0 with ``merge`` true); already-merged (exit 0,
#    outcome ALREADY_MERGED — the PR was merged by someone else, the
#    script says so and exits 0 without merging); refused (exit 5 —
#    reasons printed, emergency override prompt); unevaluable (anything
#    else) — retried with exponential backoff (rate limits / network)
#    before failing loudly. The local checkout is at the PR head (step
#    2), so the gate's on-disk re-verification is correct here.
# 6. Fresh-head guard (SP-AUTOMERGE-FRESH-HEAD): cross-check the API
#    ``headRefOid`` against ``git ls-remote origin`` —
#    ``refs/pull/<N>/head`` for fork PRs, ``refs/heads/<head>``
#    otherwise — and against the ``initial_head`` captured in step 1
#    (SP-SAFE-MERGE-FORK-ISOLATION, threat T7: the head must not have
#    moved at any point during the run). On a mismatch the PR state is
#    read again: a PR merged meanwhile exits 0 with the merging actor
#    and commit named; otherwise the script aborts with all SHAs
#    printed and NO emergency-override prompt — stale data is not
#    overridable.
# 7. The PR state is read once more (merged meanwhile → exit 0, no merge
#    attempt; closed without merge → refuse; unreadable → refuse), then
#    ``gh pr merge <N> --squash --match-head-commit <api_head>
#    [--delete-branch] --body-file -`` — ``--match-head-commit`` is
#    passed for EVERY PR (forks and same-repo alike) so the merge lands
#    exactly on the head verified in step 6 (T7/F18), and
#    ``--delete-branch`` is omitted for fork PRs (the head branch lives
#    in the fork, not in this repository). The body is composed by
#    ``repoach.conventions.squash_body`` from the PR's commits with every
#    AI attribution line removed (SP-CONVENTIONS-GATE G9).
#
# On any exit path (success or gate failure), the script restores the
# original branch — your working tree returns to whatever you were on
# before the run.
#
# Usage:
#   scripts/safe_merge.sh <PR_NUMBER>
#   scripts/safe_merge.sh <PR_NUMBER> --skip-tests   # skip pytest (lint-only)
#   scripts/safe_merge.sh <PR_NUMBER> --skip-review  # skip review-bot team
#   scripts/safe_merge.sh <PR_NUMBER> --skip-review --i-understand-skip-review
#                                                     # non-interactive opt-in,
#                                                     # see SP-SAFE-MERGE-SKIP-WARN
#
# --skip-tests and --skip-review each disable part of the gate
# (SP-SAFE-MERGE-SKIP-WARN, audit 2026-07-13). --skip-review disables
# BOTH the review-bot team run (step 4) AND the pure evidence-first
# merge gate (step 5) — no automated gate evaluates the PR at all. When
# either flag is set the script prints a loud bypass warning naming
# exactly what is disabled and refuses to proceed until the operator
# either types 'I understand' at the prompt or (for --skip-review only)
# passed --i-understand-skip-review up front; a non-interactive run
# (no tty, no opt-in flag) reads EOF and aborts (fails closed).
#
# Exit codes :
#   0 — merged successfully, or merged by someone else during steps 5-7
#       with all earlier local gate steps passed (step 7 included: a
#       failed ``gh pr merge`` whose re-read finds the PR MERGED).
#   1 — a gate failed and the user did not authorise the override.
#   2 — usage error.
#   3 — merged by someone else, local gate not passed: any failure at
#       steps 1-7 before this run's own merge, when the re-read at exit
#       finds the PR MERGED.
#   4 — merged by someone else from a different head than the one this
#       run gated (or merged head unreadable).

set -euo pipefail

cd "$(dirname "$0")/.."

if [[ $# -lt 1 ]] ; then
    echo "usage: $0 <PR_NUMBER> [--skip-tests | --skip-review [--i-understand-skip-review]]" >&2
    exit 2
fi

pr_number="$1"
shift

skip_tests="no"
skip_review="no"
understand_skip_review="no"
while [[ $# -gt 0 ]] ; do
    case "$1" in
        --skip-tests)  skip_tests="yes" ;;
        --skip-review) skip_review="yes" ;;
        --i-understand-skip-review) understand_skip_review="yes" ;;
        *) echo "unknown arg: $1" >&2 ; exit 2 ;;
    esac
    shift
done

bold() { printf "\n\033[1m== %s ==\033[0m\n" "$1" ; }
ok()   { printf "\033[32m  ✓ %s\033[0m\n" "$1" ; }
fail() { printf "\033[31m  ✗ %s\033[0m\n" "$1" ; }

if [[ "$skip_review" == "yes" || "$skip_tests" == "yes" ]] ; then
    printf "\n\033[1;31m!! merge-gate bypass requested !!\033[0m\n"
    if [[ "$skip_review" == "yes" ]] ; then
        printf "  --skip-review disables the review-bot run (step 4) AND the pure\n"
        printf "  evidence gate (step 5) — NO automated gate will evaluate PR #%s.\n" "$pr_number"
    fi
    if [[ "$skip_tests" == "yes" ]] ; then
        printf "  --skip-tests runs CI lint-only (step 3 — the pytest matrix is skipped).\n"
    fi
    printf "This merges into \033[1mdevelop\033[0m with the checks above DISABLED.\n"
    if [[ "$skip_review" == "yes" && "$understand_skip_review" == "yes" ]] ; then
        printf "\033[33m--i-understand-skip-review passed — bypass confirmed, proceeding.\033[0m\n"
    else
        printf "Type '\033[1mI understand\033[0m' to proceed, anything else aborts: "
        read -r bypass_ack || bypass_ack=""
        if [[ "$bypass_ack" != "I understand" ]] ; then
            echo "Aborted — bypass not confirmed."
            exit 1
        fi
        printf "\033[33mBypass confirmed by operator — proceeding.\033[0m\n"
    fi
fi

original_branch=$(git symbolic-ref --short -q HEAD || echo "")

restore_branch() {
    local target="$1"
    if [[ -z "$target" ]] || [[ "$target" == "(detached)" ]] ; then
        return 0
    fi
    if [[ "$(git symbolic-ref --short -q HEAD || echo "")" == "$target" ]] ; then
        return 0
    fi
    git checkout "$target" 2>/dev/null || true
}

current_step=""
passed_steps=0
merged_by_this_run="no"
exited_merged_other_head="no"
gated_head=""
readonly EXIT_MERGED_ELSEWHERE=3
readonly EXIT_MERGED_OTHER_HEAD=4

begin_step() {
    passed_steps=$(($1 - 1))
    current_step="$2"
    bold "$current_step"
}

reconcile_merged_elsewhere() {
    local state_verdict=""
    state_verdict=$(pr_state_verdict --failed-step "$current_step") || state_verdict=""
    if [[ "$(verdict_word "$state_verdict")" == "already-merged" ]] ; then
        fail "$(verdict_lines "$state_verdict")"
        return "$EXIT_MERGED_ELSEWHERE"
    fi
    return 0
}

cleanup_on_exit() {
    local exit_code=$?
    if [[ "$exit_code" -ne 0 ]] ; then
        git merge --abort 2>/dev/null || true
        restore_branch "$original_branch" || true
        if [[ "$merged_by_this_run" != "yes" && "$exited_merged_other_head" != "yes" ]] ; then
            local reconciled=0
            reconcile_merged_elsewhere || reconciled=$?
            if [[ "$reconciled" -ne 0 ]] ; then
                exit "$reconciled"
            fi
        fi
    fi
    return "$exit_code"
}
trap cleanup_on_exit EXIT

verdict_word() { head -n 1 <<<"$1" ; }
verdict_lines() { tail -n +2 <<<"$1" ; }

exit_already_merged() {
    ok "$1"
    restore_branch "$original_branch"
    exit 0
}

exit_merged_other_head() {
    exited_merged_other_head="yes"
    fail "$1"
    restore_branch "$original_branch"
    exit "$EXIT_MERGED_OTHER_HEAD"
}

pr_state_verdict() {
    local state_json
    local -a skip_args=()
    if [[ "${1:-}" == "--passed-through" ]] ; then
        if [[ "$skip_review" == "yes" ]] ; then skip_args+=(--skipped-steps "4,5") ; fi
        if [[ "$skip_tests" == "yes" ]] ; then skip_args+=(--lint-only-step3) ; fi
        if [[ -n "$gated_head" ]] ; then skip_args+=(--gated-head "$gated_head") ; fi
    fi
    state_json=$(gh pr view "$pr_number" --json state,mergedAt,mergeCommit,mergedBy,headRefOid) || state_json=""
    printf '%s' "$state_json" | python -m repoach.review.safe_merge_verdict pr-state --pr "$pr_number" "$@" ${skip_args[@]+"${skip_args[@]}"}
}

bold "[1/7] PR base must be develop"
base_ref=$(gh pr view "$pr_number" --json baseRefName --jq .baseRefName)
state=$(gh pr view "$pr_number" --json state --jq .state)
head_ref=$(gh pr view "$pr_number" --json headRefName --jq .headRefName)
initial_head=$(gh pr view "$pr_number" --json headRefOid --jq .headRefOid)
is_fork_raw=$(gh pr view "$pr_number" --json isCrossRepository --jq .isCrossRepository || echo "false")
is_fork="no"
if [[ "$is_fork_raw" == "true" ]] ; then
    is_fork="yes"
fi
if [[ "$state" != "OPEN" ]] ; then
    fail "PR #$pr_number state is $state, not OPEN"
    exit 1
fi
if [[ "$base_ref" != "develop" ]] ; then
    fail "PR #$pr_number targets $base_ref, not develop"
    exit 1
fi
ok "base=$base_ref state=$state head=$head_ref"
if [[ "$is_fork" == "yes" ]] ; then
    ok "fork PR (isCrossRepository=true): local checkout and local CI refused unconditionally; review/gate run data-only via refs/pull/$pr_number/head"
fi

begin_step 2 "[2/7] sync local checkout with PR head + origin/develop"
git fetch origin --quiet
if [[ "$is_fork" == "yes" ]] ; then
    echo "  fork PR — skipping local checkout (no local execution of untrusted code)"
    echo "  local checkout stays on trusted branch: $(git symbolic-ref --short -q HEAD || echo '(detached)')"
    gated_head="$initial_head"
else
    if ! git diff --quiet HEAD 2>/dev/null || ! git diff --cached --quiet 2>/dev/null ; then
        fail "uncommitted changes detected — commit or stash before safe_merge"
        git status --short
        exit 1
    fi
    gh pr checkout "$pr_number"
    merged_branch=$(git symbolic-ref --short HEAD)
    if [[ "$merged_branch" != "$head_ref" ]] ; then
        fail "expected local branch $head_ref after gh pr checkout, got $merged_branch"
        exit 1
    fi
    gated_head=$(git rev-parse HEAD)
    if [[ -z "$gated_head" ]] ; then
        fail "could not record gated head"
        exit 1
    fi
    if ! git merge --no-edit origin/develop ; then
        fail "merge conflict between origin/develop and PR branch — resolve manually"
        exit 1
    fi
    ok "checked out $head_ref + merged origin/develop"
fi

begin_step 3 "[3/7] scripts/ci_local.sh"
if [[ "$is_fork" == "yes" ]] ; then
    echo "  fork PR — local CI disabled (GitHub-hosted CI verified by the pure gate in step 5)"
elif [[ "$skip_tests" == "yes" ]] ; then
    ./scripts/ci_local.sh --fast
else
    ./scripts/ci_local.sh
fi

begin_step 4 "[4/7] repoach review pr $pr_number"
if [[ "$skip_review" == "yes" ]] ; then
    echo "  (skipped via --skip-review — verdict check also skipped)"
else
    repoach review pr "$pr_number"
fi

begin_step 5 "[5/7] pure merge gate (repoach review gate)"
if [[ "$skip_review" == "yes" ]] ; then
    echo "  (skipped — --skip-review implies the user accepts no automated gate)"
else
    gate_max_attempts=5
    gate_delay_s=10
    gate_attempt=1
    mkdir -p tmp
    gate_err="tmp/safe_merge_gate_err_${pr_number}.txt"
    while : ; do
        set +e
        gate_json=$(repoach review gate "$pr_number" 2>"$gate_err")
        gate_rc=$?
        set -e

        if ! gate_verdict=$(printf '%s' "$gate_json" \
                | python -m repoach.review.safe_merge_verdict gate --pr "$pr_number" --rc "$gate_rc") ; then
            fail "could not read the pure gate verdict — refusing to merge"
            exit 1
        fi
        gate_word=$(verdict_word "$gate_verdict")

        if [[ "$gate_word" == "merge-ready" ]] ; then
            ok "pure gate satisfied — merge-ready"
            verdict_lines "$gate_verdict"
            break
        fi

        if [[ "$gate_word" == "already-merged" ]] ; then
            state_verdict=$(pr_state_verdict --passed-through "$passed_steps") || state_verdict=""
            if [[ "$(verdict_word "$state_verdict")" == "already-merged-other-head" ]] ; then
                exit_merged_other_head "$(verdict_lines "$state_verdict")"
            fi
            if [[ "$(verdict_word "$state_verdict")" == "already-merged" ]] ; then
                ok "$(verdict_lines "$state_verdict")"
            else
                ok "$(sed -n '2p' <<<"$gate_verdict")"
            fi
            tail -n +3 <<<"$gate_verdict"
            restore_branch "$original_branch"
            exit 0
        fi

        if [[ "$gate_word" == "refused" ]] ; then
            fail "pure gate refused the merge"
            verdict_lines "$gate_verdict"
            echo
            echo "The evidence-first gate blocks this merge. Resolve the reasons above and re-run."
            echo "Override (emergency only) ? Type 'merge' to proceed, anything else to abort."
            read -r confirm
            if [[ "$confirm" != "merge" ]] ; then
                echo "Aborted by user."
                exit 1
            fi
            echo "Override accepted — proceeding."
            break
        fi

        raw_dump="tmp/safe_merge_gate_raw_${pr_number}_${gate_attempt}.txt"
        printf '%s\n' "$gate_json" > "$raw_dump"
        if [[ "$gate_attempt" -ge "$gate_max_attempts" ]] ; then
            fail "could not evaluate the pure gate after $gate_max_attempts attempts (rc=$gate_rc)"
            sed 's/^/    /' "$gate_err" 2>/dev/null || true
            exit 1
        fi
        echo "  gate evaluation failed ($(verdict_lines "$gate_verdict"))" \
             "— retry $gate_attempt/$((gate_max_attempts - 1)) in ${gate_delay_s}s"
        echo "  raw capture saved to $raw_dump"
        sleep "$gate_delay_s"
        gate_delay_s=$((gate_delay_s * 2))
        gate_attempt=$((gate_attempt + 1))
    done
fi

begin_step 6 "[6/7] fresh-head guard (SP-AUTOMERGE-FRESH-HEAD)"
api_head=$(gh pr view "$pr_number" --json headRefOid --jq .headRefOid)
if [[ "$is_fork" == "yes" ]] ; then
    remote_head=$(git ls-remote origin "refs/pull/$pr_number/head" | awk '{print $1}')
else
    remote_head=$(git ls-remote origin "refs/heads/$head_ref" | awk '{print $1}')
fi
if [[ -z "$api_head" ]] || [[ -z "$remote_head" ]] || [[ "$api_head" != "$remote_head" ]] || [[ "$api_head" != "$initial_head" ]] ; then
    state_verdict=$(pr_state_verdict --passed-through "$passed_steps") || state_verdict=""
    if [[ "$(verdict_word "$state_verdict")" == "already-merged-other-head" ]] ; then
        exit_merged_other_head "$(verdict_lines "$state_verdict")"
    fi
    if [[ "$(verdict_word "$state_verdict")" == "already-merged" ]] ; then
        exit_already_merged "$(verdict_lines "$state_verdict")"
    fi
    fail "stale head detected — refusing to merge"
    echo "    initial_head=$initial_head"
    echo "    api_head=$api_head"
    echo "    remote_head=$remote_head"
    echo "    head_ref=$head_ref"
    echo "Stale data is not overridable. Re-run after the API catches up."
    exit 1
fi
ok "head verified api=remote=$api_head"

begin_step 7 "[7/7] gh pr merge --squash"
state_verdict=$(pr_state_verdict --passed-through "$passed_steps") || state_verdict=""
case "$(verdict_word "$state_verdict")" in
    already-merged)
        exit_already_merged "$(verdict_lines "$state_verdict")"
        ;;
    already-merged-other-head)
        exit_merged_other_head "$(verdict_lines "$state_verdict")"
        ;;
    closed)
        fail "$(verdict_lines "$state_verdict")"
        exit 1
        ;;
    not-merged)
        ;;
    *)
        fail "could not re-read the state of PR #$pr_number — refusing to merge"
        verdict_lines "$state_verdict"
        exit 1
        ;;
esac
if ! squash_body=$(gh pr view "$pr_number" --json commits | python -m repoach.conventions.squash_body) ; then
    fail "could not compose the squash body — refusing to merge"
    exit 1
fi
merge_args=(gh pr merge "$pr_number" --squash --match-head-commit "$api_head" --body-file -)
if [[ "$is_fork" != "yes" ]] ; then
    merge_args+=(--delete-branch)
fi
set +e
printf '%s' "$squash_body" | "${merge_args[@]}"
merge_rc=$?
set -e
if [[ "$merge_rc" -ne 0 ]] ; then
    state_verdict=$(pr_state_verdict --passed-through "$passed_steps") || state_verdict=""
    if [[ "$(verdict_word "$state_verdict")" == "already-merged-other-head" ]] ; then
        exit_merged_other_head "$(verdict_lines "$state_verdict")"
    fi
    if [[ "$(verdict_word "$state_verdict")" == "already-merged" ]] ; then
        exit_already_merged "$(verdict_lines "$state_verdict")"
    fi
    exit "$merge_rc"
fi
merged_by_this_run="yes"
ok "PR #$pr_number merged into develop"

git fetch origin --quiet
restore_branch "develop"
git pull --ff-only origin develop 2>/dev/null || true
ok "local develop synced with origin"
