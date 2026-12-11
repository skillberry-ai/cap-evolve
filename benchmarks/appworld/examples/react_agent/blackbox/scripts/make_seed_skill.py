"""The blackbox seed: build the committed seed, and render it into a project at setup.

    $AW_EVAL/.venv/bin/python make_seed_skill.py SEED_DIR OUT_SEED_DIR APP_DESCRIPTIONS_JSON
        render the committed seed (../seed_capability) into the project: copy it, filling
        {{ app_descriptions }} in my_skill/SKILL.md (what scripts/setup_project.sh runs)
    python make_seed_skill.py --build STOCK_INSTRUCTIONS_TXT SEED_DIR
        (re)write the committed seed from AppWorld's stock prompt (the direct seed's
        ../../seed_capability/policy/instructions.txt is that prompt, byte for byte)

The committed seed, ``seed_capability/``, is what every candidate looks like:
- ``my_skill/SKILL.md`` (the store skill, the system prompt). It holds the stock prompt's text, byte for byte,
  from its first line through the "**Key instructions**" turn: everything before the final
  "USER:\\nUsing these APIs, now generate code to solve the actual task:" turn. That turn is sent by
  AppWorld's client and kept by the proxy's history-start marker
  (adapters/appworld_tailoring.HISTORY_START_REGEX).
  The proxy sends SKILL.md as ONE system message, so the text is framed for that:
  - a header says the USER/ASSISTANT turns are a real, earlier session of the model's own;
  - the demo turns are wrapped in <previous_session> ... </previous_session>;
  - the Key instructions follow AFTER the closing tag, as the rules for the new session, with their
    "USER:" marker dropped;
  - a closing line restates the working loop.
  Measured on plain AppWorld, gpt-oss-120b, 50 runs each: the old framing ("…a worked few-shot example…
  They are not part of the current conversation.") scored about half of the stock chat-turn prompt;
  this framing scores on par with it (train task 0a9d82a_1: 0.86 vs 0.90 for the stock prompt).
- {{ app_descriptions }} stays a placeholder there, as in the direct seed: the rendered app list comes
  from AppWorld's installed app code and is never committed. At setup it is rendered exactly as
  AppWorld's agent renders it (all 11 apps, the same for every task); the rendered text also goes to
  APP_DESCRIPTIONS_JSON, which the lint uses to keep it verbatim. The proxy cannot fill it per request
  (multi-line JSON does not fit in a header).
- The {{ main_user.* }} slots stay in both: the proxy fills them per request from the
  skillberry-context-template-main_user-* headers.
- ``tools/helpers.py`` (a docstring only) and ``tools/api_notes.json`` ({}), the direct seed's own files:
  they load nothing, so the seed deploys no REPL loader and keeps the stock agent's behaviour.
"""

import json
import shutil
import sys
from pathlib import Path

SKILL_NAME = "my_skill"
FINAL_TURN = "USER:\nUsing these APIs, now generate code to solve the actual task:"
APP_SLOT = "{{ app_descriptions }}"
RULES_TURN = "USER:\n**Key instructions**"
HEADER = (
    "Below is a verbatim transcript of an earlier session between you (ASSISTANT) and the environment "
    "(USER). It is real: every ASSISTANT turn is code you wrote, and every USER turn after the first is "
    "the actual output the REPL returned for that code. Study how you worked in it. The new session, "
    "after the transcript, works exactly the same way: you write the ASSISTANT turns, and the USER turns "
    "are real outputs.\n\n"
    "<previous_session>\n\n"
)
RULES_INTRO = (
    "\n\n</previous_session>\n\n"
    "The transcript above is over. The next user message starts a NEW session with a new task.\n\n"
    "Rules for the new session. They apply to every step you take from now on:\n\n"
)
CLOSING = (
    "\n\nContinue the new session exactly as you did in the transcript: one code block per turn, read each "
    "real output before deciding the next step, follow every rule above, and call complete_task only when "
    "done.\n"
)


FRONTMATTER = (
    "---\n"
    f"name: {SKILL_NAME}\n"
    "description: AppWorld ReAct policy - a worked example session, then the rules for the new session\n"
    "---\n"
)


def stock_parts(stock_text: str, app_descriptions: str = APP_SLOT) -> tuple[str, str]:
    """``(demo, rules)`` of the stock prompt, byte for byte: the demo turns up to the Key instructions turn,
    and that turn's text without its "USER:" marker. The client's final task turn is not part of either."""
    cut = stock_text.rfind(FINAL_TURN)
    if cut < 0:
        raise ValueError("final task turn not found in the stock prompt")
    body = stock_text[:cut].rstrip("\n")
    if body.count(APP_SLOT) != 1:
        raise ValueError("expected exactly one {{ app_descriptions }} slot")
    body = body.replace(APP_SLOT, app_descriptions)
    k = body.rfind(RULES_TURN)
    if k < 0:
        raise ValueError("Key instructions turn not found in the stock prompt")
    return body[:k].rstrip("\n"), body[k + len("USER:\n"):]


def build(stock_text: str, app_descriptions: str = APP_SLOT) -> str:
    """SKILL.md from the stock prompt; the default keeps the app list a placeholder (the committed seed)."""
    demo, rules = stock_parts(stock_text, app_descriptions)
    return FRONTMATTER + HEADER + demo + RULES_INTRO + rules + CLOSING


def render(skill_text: str, app_descriptions: str) -> str:
    """Fill the one app-list placeholder of the committed SKILL.md."""
    if skill_text.count(APP_SLOT) != 1:
        raise ValueError("the committed SKILL.md must hold exactly one {{ app_descriptions }} slot")
    return skill_text.replace(APP_SLOT, app_descriptions)


SEED_HELPERS = (
    '"""Helper functions defined in the AppWorld REPL before step 1 (capability: tools).\n'
    "\n"
    "Empty in the seed. See optimizer/INSTRUCTIONS.md for the rules a helper must follow.\n"
    '"""\n'
)


def write_tools(seed: Path) -> None:
    """The seed's tools capability, as in the direct seed: no helpers, no API notes."""
    tools = seed / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "helpers.py").write_text(SEED_HELPERS, encoding="utf-8")
    (tools / "api_notes.json").write_text("{}\n", encoding="utf-8")


def render_app_descriptions() -> str:
    """As SimplifiedReActCodeAgent.initialize renders it, for the apps every task gets."""
    from appworld.apps import get_all_apps, get_app_to_description  # needs AppWorld ($AW_EVAL/.venv)

    descriptions = get_app_to_description()
    apps = get_all_apps(skip_admin=True)  # Task.load: allowed_apps
    return json.dumps([{"name": a, "description": descriptions[a]} for a in apps], indent=1)


def build_committed_seed(stock: Path, seed: Path) -> None:
    """--build: (re)write the committed seed from AppWorld's stock prompt."""
    (seed / SKILL_NAME).mkdir(parents=True, exist_ok=True)
    (seed / SKILL_NAME / "SKILL.md").write_text(build(stock.read_text(encoding="utf-8")), encoding="utf-8")
    write_tools(seed)
    print(f"wrote the committed seed {seed}")


def render_into_project(seed: Path, out_dir: Path, apps_json: Path) -> None:
    """Copy the committed seed into the project, with AppWorld's app list filled into SKILL.md."""
    apps = render_app_descriptions()

    # A fresh copy of the whole seed folder (my_skill/SKILL.md and tools/) ...
    if out_dir.exists():
        shutil.rmtree(out_dir)
    shutil.copytree(seed, out_dir, ignore=shutil.ignore_patterns("__pycache__"))

    # ... with the one placeholder rendered in its SKILL.md.
    text = render((seed / SKILL_NAME / "SKILL.md").read_text(encoding="utf-8"), apps)
    (out_dir / SKILL_NAME / "SKILL.md").write_text(text, encoding="utf-8")

    # The rendered list also goes to its own file: the lint keeps it verbatim in SKILL.md.
    apps_json.write_text(json.dumps({"text": apps}), encoding="utf-8")

    slots = text.count("{{ main_user.")
    print(f"wrote {out_dir} from {seed} ({len(text)} chars, {slots} main_user slots, "
          f"app list rendered) and {apps_json}")


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] == "--build":
        build_committed_seed(Path(argv[2]), Path(argv[3]))
        return 0
    render_into_project(Path(argv[1]), Path(argv[2]), Path(argv[3]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
