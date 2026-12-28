"""``_resume_position`` / ``_unused_id``: a resumed skillopt run continues after every candidate
already on disk and never hands out an id that exists (from the #1050 review, reviewer 2)."""
import random
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from cap_evolve import skillopt


def _rd(root, names):
    c = root / "candidates"
    c.mkdir(parents=True, exist_ok=True)
    for n in names:
        (c / n).mkdir()
    return SimpleNamespace(candidates=c, candidate_dir=lambda cid: c / cid)


@pytest.mark.parametrize("names,spe,want", [
    ([], 3, (1, 0)),
    (["seed"], 3, (1, 0)),
    (["seed", "so_e01s01"], 3, (1, 1)),
    (["so_e01s01", "so_e01s02", "so_e01s03"], 3, (2, 0)),   # epoch done -> next epoch
    (["so_e01s03", "so_e01_slow"], 3, (2, 0)),               # slow update ran -> epoch done
    (["so_e01s01", "so_e01s01_r2"], 3, (1, 1)),              # a _rN copy is the same position
    (["so_e02s01", "so_e01_slow"], 3, (2, 1)),
    (["so_e01s05"], 3, (2, 0)),                              # batch size shrank between runs
    (["so_e02s01"], 1, (2, 1)),          # epoch 2 steps done, slow pending -> resume at epoch 2 (#1086)
    (["so_e01s01"], 1, (2, 0)),          # same, but epoch 1 -> slow never applies, advance as before
])
def test_resume_position_branches(tmp_path, names, spe, want):
    assert skillopt._resume_position(_rd(tmp_path, names), spe) == want


def test_next_id_is_after_everything_on_disk_and_unused():
    rng = random.Random(1050)
    for _ in range(2000):
        step_pos = [(rng.randint(1, 5), rng.randint(1, 6)) for _ in range(rng.randint(0, 8))]
        slow_eps = [rng.randint(1, 5) for _ in range(rng.randint(0, 3))]
        spe = rng.randint(1, 6)
        root = Path(tempfile.mkdtemp())
        try:
            names = ({f"so_e{e:02d}s{s:02d}" for e, s in step_pos}
                     | {f"so_e{e:02d}_slow" for e in slow_eps})
            rd = _rd(root, names)
            epoch, s0 = skillopt._resume_position(rd, spe)
            case = (sorted(names), spe, (epoch, s0))
            assert all((epoch, s0 + 1) > p for p in step_pos), case
            assert all(epoch > e for e in slow_eps), case
            nxt = skillopt._unused_id(rd, f"so_e{epoch:02d}s{s0 + 1:02d}")
            assert not (rd.candidates / nxt).exists(), case
        finally:
            shutil.rmtree(root)
