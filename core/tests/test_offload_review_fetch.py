"""offload-review.sh must fetch the PR head by pull/<n>/head so fork PRs work."""
import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "offload-review.sh"


def test_fetch_uses_pull_ref_not_head_branch():
    fetches = [l for l in SCRIPT.read_text().splitlines()
               if re.search(r'\bfetch\b.*\borigin\b', l) and not l.lstrip().startswith("#")]
    assert any('"pull/$pr/head"' in l for l in fetches)
    assert not any('$head_ref' in l for l in fetches)
