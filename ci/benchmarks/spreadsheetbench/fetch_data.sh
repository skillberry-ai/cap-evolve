#!/usr/bin/env bash
# fetch_data.sh — download a SpreadsheetBench dataset variant at CI/run time.
#
# The harness code is vendored (benchmarks/spreadsheetbench/harness, a filtered git subtree);
# the DATA (spreadsheet files) is deliberately NOT vendored — it's tens of MB of xlsx
# blobs that don't belong in git history. This script fetches it into a cache dir so
# repeated runs don't re-download.
#
#   fetch_data.sh [dest_dir]
#
# dest_dir defaults to $CAPEVOLVE_CI_CACHE/spreadsheetbench-data (or ~/.cache/capevolve-ci/…).
# Fetched from a commit-SHA raw URL (SPREADSHEETBENCH_REPO_REF, bench_pins.sh), not a `main`
# URL, and the download's sha256 is checked against the pinned value for the variant (also in
# bench_pins.sh) — see issue #513. Overriding SPREADSHEETBENCH_REPO_REF to test a newer upstream
# commit skips the sha256 check (there's no pinned hash for an arbitrary ref) and warns.
#
# SPREADSHEETBENCH_VARIANT selects which dataset to fetch (default sample_200):
#   sample_200   — the 200-task curated sample used by the smoke tier (~19MB).
#   full_912     — the original 912-task set self-reported leaderboards are computed over
#                  (used by the full tier, ~91MB). THREE graded cases per task.
#   verified_400 — the 400-task verified re-release (~15MB), which recent skill-evolution
#                  work evaluates on (used by the full_verified tier). ONE graded case per task,
#                  under different filenames (`_init`/`_golden`; five tasks ship bare
#                  `initial.xlsx`/`golden.xlsx`) — the adapter reads the layout off disk.
#
#                  NOT a filter of full_912: its 400 ids all appear there, but 226 of the
#                  instructions were rewritten, 4 answer_positions changed, and 61 golden
#                  workbooks differ. Deriving it by subsetting the 912 archive would score
#                  the OLD benchmark while claiming comparability.
# On success, prints the path to the extracted dataset root to stdout, and writes the
# fetched tarball's sha256 to <dest_dir>/<variant_inner>.sha256, plus "true"/"false" to
# <dest_dir>/<variant_inner>.verified (read by ci_setup.sh for the run's BENCH_SOURCE_SHA /
# BENCH_SOURCE_VERIFIED — an overridden SPREADSHEETBENCH_REPO_REF is never checked against a
# pinned hash, so it is never "verified", however "ci_setup done" the run otherwise looks).
set -euo pipefail
LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../lib" && pwd)"
# shellcheck source=ci/benchmarks/lib/bench_pins.sh
. "$LIB_DIR/bench_pins.sh"
CACHE="${CAPEVOLVE_CI_CACHE:-$HOME/.cache/capevolve-ci}"
DEST="${1:-$CACHE/spreadsheetbench-data}"
VARIANT="${SPREADSHEETBENCH_VARIANT:-sample_200}"

case "$VARIANT" in
  sample_200)
    URL="https://raw.githubusercontent.com/RUCKBReasoning/SpreadsheetBench/$SPREADSHEETBENCH_REPO_REF/data/sample_data_200.tar.gz"
    INNER="sample_data_200"
    EXPECT_SHA256="$SPREADSHEETBENCH_SHA256_SAMPLE_200"
    ;;
  full_912)
    URL="https://raw.githubusercontent.com/RUCKBReasoning/SpreadsheetBench/$SPREADSHEETBENCH_REPO_REF/data/spreadsheetbench_912_v0.1.tar.gz"
    INNER="all_data_912_v0.1"
    EXPECT_SHA256="$SPREADSHEETBENCH_SHA256_FULL_912"
    ;;
  verified_400)
    URL="https://raw.githubusercontent.com/RUCKBReasoning/SpreadsheetBench/$SPREADSHEETBENCH_REPO_REF/data/spreadsheetbench_verified_400.tar.gz"
    INNER="spreadsheetbench_verified_400"
    EXPECT_SHA256="$SPREADSHEETBENCH_SHA256_VERIFIED_400"
    ;;
  *)
    echo "::error:: unknown SPREADSHEETBENCH_VARIANT: $VARIANT (want sample_200|full_912|verified_400)" >&2
    exit 1
    ;;
esac
OUT="$DEST/$INNER"
SHA_FILE="$DEST/$INNER.sha256"
VERIFIED_FILE="$DEST/$INNER.verified"

_sha256() { sha256sum "$1" 2>/dev/null | awk '{print $1}' || shasum -a 256 "$1" | awk '{print $1}'; }

if [ "$SPREADSHEETBENCH_REPO_REF" = "$SPREADSHEETBENCH_REPO_REF_DEFAULT" ]; then VERIFIED=true; else VERIFIED=false; fi
mkdir -p "$DEST"
# Independent of whether this call fetches or reuses the cache below: "verified" describes the
# REF, not today's network activity, and must not go stale from a previous override.
echo "$VERIFIED" > "$VERIFIED_FILE"

# A cache from a `main`-URL pre-#513 fetch has no recorded sha256 (or the wrong one) — re-fetch
# rather than silently reuse an unverified tree. An overridden REPO_REF always re-fetches: the
# cache's sha256, if any, was recorded against whatever ref last fetched it, not this one.
if [ "$VERIFIED" = true ] \
   && [ -f "$OUT/dataset.json" ] && [ -f "$SHA_FILE" ] && [ "$(cat "$SHA_FILE")" = "$EXPECT_SHA256" ]; then
  # A tree cached by an older revision of this script may still carry the archive's
  # restrictive root mode, and the root is the one that matters (see below). O(1).
  chmod a+rX "$OUT" 2>/dev/null || true
  echo "$OUT"
  exit 0
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

echo "::group::fetching SpreadsheetBench $VARIANT ($URL)" >&2
curl -sSL -o "$tmp/$INNER.tar.gz" "$URL"
got_sha256="$(_sha256 "$tmp/$INNER.tar.gz")"
if [ "$VERIFIED" = false ]; then
  echo "::warning:: SPREADSHEETBENCH_REPO_REF overridden ($SPREADSHEETBENCH_REPO_REF) — skipping sha256 check (got $got_sha256)" >&2
elif [ "$got_sha256" != "$EXPECT_SHA256" ]; then
  echo "::error:: $URL sha256 mismatch: got $got_sha256, expected $EXPECT_SHA256 (pin $SPREADSHEETBENCH_REPO_REF in ci/benchmarks/lib/bench_pins.sh)" >&2
  exit 1
fi
tar -xzf "$tmp/$INNER.tar.gz" -C "$tmp"
[ -f "$tmp/$INNER/dataset.json" ] || { echo "::error:: $INNER.tar.gz did not contain dataset.json" >&2; exit 1; }
rm -rf "$OUT"
mv "$tmp/$INNER" "$OUT"
echo "$got_sha256" > "$SHA_FILE"

# Normalize modes for the sandbox container. `tar` preserves the modes STORED in the
# archive, and the upstream 912 archive stores its top-level dir as `drwx------` (the
# 200-task sample and the verified 400 store 0755 — but this runs unconditionally, because
# the extracting shell's umask can narrow any of them). The adapter bind-mounts that top-level dir AT /mnt/data
# inside a container running as uid 1000, so a non-traversable root makes every path under
# the mount unreachable — reads included — and a whole run scores 0.000 with 50 EACCES
# tracebacks (run 30691123806: $77 and ~3h). a+rX adds traverse/read only, never write:
# this tree is read-only INPUT.
chmod -R a+rX "$OUT"
echo "::endgroup::" >&2

echo "$OUT"
