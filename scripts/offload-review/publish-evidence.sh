#!/usr/bin/env bash
# Publish a reviewer's evidence files (screenshots, GIFs, videos, plots, logs) so a review can show
# them inline, and print the Markdown to paste into .review.md.
#
#   scripts/offload-review/publish-evidence.sh <pr123|issue45> <1|2> <file...>
#
# The files go to the branch review-assets/<target>-r<reviewer> on origin, one commit per call, so
# no binary ever enters the PR's own history. Links name the commit, not the branch, so an image in
# an earlier round's review still shows the earlier file. `offload-review.sh <n> --cleanup`
# deletes the branches. GitHub shows images and GIFs inline; a video gets a link (convert a short
# clip to GIF with ffmpeg for an inline view, see review-prompt.md).
set -euo pipefail
usage="usage: publish-evidence.sh <pr123|issue45> <1|2> <file...>"
target=${1:?$usage}
r=${2:?$usage}
shift 2
[[ $target =~ ^(pr|issue)[0-9]+$ && $r =~ ^[12]$ && $# -gt 0 ]] || { echo "$usage" >&2; exit 1; }
for f; do
  [ -f "$f" ] || { echo "no file $f" >&2; exit 1; }
  # GitHub refuses a file over 100 MB in a push; a review image should be far smaller anyway.
  [ "$(wc -c < "$f")" -le 26214400 ] || { echo "$f is over 25 MB; make it smaller (lower fps or resolution)" >&2; exit 1; }
done

repo=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
url=$(git remote get-url origin)
ref=review-assets/$target-r$r
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
git -C "$tmp" init -q
# Add to the branch when it exists, so earlier rounds' files stay reachable from its tip.
if git -C "$tmp" fetch -q --depth 1 "$url" "refs/heads/$ref" 2>/dev/null; then
  git -C "$tmp" checkout -q FETCH_HEAD
fi
names=()
for f; do
  # A flat, safe name: the round's files sit side by side, and a name never escapes the folder.
  n=$(basename "$f" | tr -c 'A-Za-z0-9._-\n' '_')
  cp -- "$f" "$tmp/$n"
  names+=("$n")
done
git -C "$tmp" add -A
git -C "$tmp" commit -q -m "review evidence: $target reviewer $r" --allow-empty
git -C "$tmp" push -q "$url" "HEAD:refs/heads/$ref"
commit=$(git -C "$tmp" rev-parse HEAD)

for n in "${names[@]}"; do
  link="https://github.com/$repo/blob/$commit/$n?raw=true"
  # tr, not ${n,,}: macOS ships bash 3.2.
  case $(tr A-Z a-z <<<"$n") in
    *.png|*.jpg|*.jpeg|*.gif|*.svg|*.webp) echo "![${n%.*}]($link)" ;;
    *.mp4|*.webm|*.mov) echo "[▶ video: ${n%.*}]($link)" ;;
    *) echo "[${n}]($link)" ;;
  esac
done
