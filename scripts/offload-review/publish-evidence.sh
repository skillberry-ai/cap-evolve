#!/usr/bin/env bash
# Publish a reviewer's evidence files (screenshots, GIFs, videos, plots, logs) so a review can show
# them inline, and print the Markdown to paste into .review.md.
#
#   scripts/offload-review/publish-evidence.sh <pr123|issue45> <1|2> <file...>
#
# The files go to the branch review-assets/<target>-r<reviewer> on origin, one commit per call, so
# no binary ever enters the PR's own history. Links name the commit, not the branch, so an image in
# an earlier round's review still shows the earlier file. The branches stay after the PR merges,
# so the images in its reviews keep working. GitHub shows images and GIFs inline; a video gets a
# link (scripts/tools/record_dashboard.py also writes a GIF).
#
# Only evidence types are accepted (images, video, text, Markdown, JSON, CSV): the branch is public,
# and a log or a run dir can hold a prompt or a key.
set -euo pipefail
usage="usage: publish-evidence.sh <pr123|issue45> <1|2> <file...>"
target=${1:?$usage}
r=${2:?$usage}
shift 2
[[ $target =~ ^(pr|issue)[0-9]+$ && $r =~ ^[12]$ && $# -gt 0 ]] || { echo "$usage" >&2; exit 1; }
for f; do
  # Not a symlink: a link named x.png could push any file the reviewer can read.
  { [ -f "$f" ] && [ ! -L "$f" ]; } || { echo "no regular file $f" >&2; exit 1; }
  case $(basename "$f" | tr A-Z a-z) in
    .*) echo "$f: a hidden file is not evidence" >&2; exit 1 ;;
    *.png|*.jpg|*.jpeg|*.gif|*.svg|*.webp|*.webm|*.mp4|*.mov|*.txt|*.md|*.json|*.csv) ;;
    *) echo "$f: not an evidence type (png jpg gif svg webp webm mp4 mov txt md json csv)" >&2; exit 1 ;;
  esac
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
  # '-' last: GNU tr reads '_-\n' as a reverse range and fails.
  n=$(basename "$f" | tr -c 'A-Za-z0-9._\n-' '_')
  cp -- "$f" "$tmp/$n"
  names+=("$n")
done
git -C "$tmp" add -A
# A fixed identity: a fresh box may have no global git user, and this commit holds no code.
git -C "$tmp" -c user.name=offload-review -c user.email=offload-review@users.noreply.github.com \
  commit -q -m "review evidence: $target reviewer $r" --allow-empty
git -C "$tmp" push -q "$url" "HEAD:refs/heads/$ref" || {
  echo "Could not push $ref. If a ruleset restricts branch creation, an admin must allow" \
    "review-assets/** for the reviewers' accounts. Until then, link the files by their path in .review-evidence/." >&2
  exit 1
}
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
