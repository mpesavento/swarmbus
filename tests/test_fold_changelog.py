"""Behaviour tests for scripts/fold_changelog.py, driven through subprocess."""

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fold_changelog.py"

HEADER = "# Changelog\n\nHeader text.\n\n---\n\n"

OLD_RELEASE = (
    "## [0.1.0] — 2026-01-01\n\n"
    "### Added\n"
    "- Old thing.\n\n"
    "### Wire-compat\n"
    "1. **Envelope shape — no change.**\n"
    "2. **Topic layout — no change.**\n"
    "3. **Retain/QoS defaults — no change.**\n"
    "4. **MCP tool contract — no change.**\n"
)

NO_CHANGE = [
    "1. Envelope shape: no change",
    "2. Topic layout: no change",
    "3. Retain/QoS defaults: no change",
    "4. MCP tool contract: no change",
]


def run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
    )


def make_changelog(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(HEADER + OLD_RELEASE, encoding="utf-8")
    return path


def frag(frag_dir, name, sections=None, wire=None):
    """Write a fragment. ``sections`` maps heading -> list of lines."""
    frag_dir.mkdir(exist_ok=True)
    parts = []
    for heading, lines in (sections or {}).items():
        parts.append(f"### {heading}\n" + "\n".join(lines) + "\n")
    wire_lines = NO_CHANGE if wire is None else wire
    parts.append("### Wire-compat\n" + "\n".join(wire_lines) + "\n")
    path = frag_dir / name
    path.write_text("\n".join(parts), encoding="utf-8")
    return path


def snapshot(frag_dir):
    return {p.name: p.read_bytes() for p in frag_dir.iterdir()}


@pytest.fixture
def fold_env(tmp_path):
    frags = tmp_path / "changelog.d"
    frags.mkdir()
    (frags / "README.md").write_text("# readme\n", encoding="utf-8")
    changelog = make_changelog(tmp_path)
    frag(
        frags,
        "3.md",
        {"Added": ["- Three added."], "Changed": ["- Three changed."]},
        [
            NO_CHANGE[0],
            NO_CHANGE[1],
            NO_CHANGE[2],
            "4. MCP tool contract: Tool `x` gains a param.",
        ],
    )
    frag(
        frags,
        "12.md",
        {"Added": ["- Twelve added."], "Fixed": ["- Twelve fixed."]},
        [
            NO_CHANGE[0],
            "2. Topic layout: A new topic exists.",
            NO_CHANGE[2],
            NO_CHANGE[3],
        ],
    )
    frag(
        frags,
        "12-second.md",
        {"Fixed": ["- Second fixed."]},
        [
            "1. Envelope shape: No change.",
            NO_CHANGE[1],
            NO_CHANGE[2],
            NO_CHANGE[3],
        ],
    )
    return changelog, frags


def test_multi_fragment_fold(fold_env):
    changelog, frags = fold_env
    r = run("0.2.0", "--date", "2026-12-30", "--changelog", changelog, "--fragments", frags)
    assert r.returncode == 0, r.stderr
    text = changelog.read_text(encoding="utf-8")
    new = text.index("## [0.2.0] — 2026-12-30")
    old = text.index("## [0.1.0]")
    assert new < old
    section = text[new:old]
    added = section.index("### Added")
    changed = section.index("### Changed")
    fixed = section.index("### Fixed")
    wire = section.index("### Wire-compat")
    assert added < changed < fixed < wire
    assert section.index("- Three added.") < section.index("- Twelve added.")
    # same issue: ordered by filename ("12-second.md" sorts before "12.md")
    assert section.index("- Second fixed.") < section.index("- Twelve fixed.")
    lines = section.splitlines()
    assert "2. **Topic layout** — #12: A new topic exists." in lines
    assert "4. **MCP tool contract** — #3: Tool `x` gains a param." in lines
    # every fragment says "no change" for item 1 (one spelled "No change.")
    assert "1. **Envelope shape — no change.**" in lines
    assert "3. **Retain/QoS defaults — no change.**" in lines
    assert sorted(p.name for p in frags.iterdir()) == ["README.md"]
    assert text.startswith(HEADER)
    assert text.endswith(OLD_RELEASE)


@pytest.mark.parametrize(
    "bad_name, body, reason",
    [
        (
            "50.md",
            "### Security\n- x.\n\n### Wire-compat\n" + "\n".join(NO_CHANGE) + "\n",
            "unknown heading",
        ),
        (
            "51.md",
            "### Added\n- x.\n\n### Wire-compat\n"
            + "\n".join([NO_CHANGE[0], NO_CHANGE[1], NO_CHANGE[3]])
            + "\n",
            "missing wire-compat item 3",
        ),
        (
            "52.md",
            "### Added\n- x.\n\n### Wire-compat\n"
            + "\n".join([NO_CHANGE[0], NO_CHANGE[1], "3. Retain/QoS defaults:", NO_CHANGE[3]])
            + "\n",
            "empty wire-compat item 3",
        ),
    ],
)
@pytest.mark.parametrize("mode", ["fold", "check"])
def test_malformed_fragment_is_refused(tmp_path, bad_name, body, reason, mode):
    frags = tmp_path / "changelog.d"
    changelog = make_changelog(tmp_path)
    frag(frags, "7.md", {"Added": ["- Fine."]})
    (frags / bad_name).write_text(body, encoding="utf-8")
    before_changelog = changelog.read_bytes()
    before_frags = snapshot(frags)
    args = ["--check"] if mode == "check" else ["0.2.0"]
    r = run(*args, "--changelog", changelog, "--fragments", frags)
    assert r.returncode == 1
    assert bad_name in r.stderr
    assert reason in r.stderr
    assert "nothing written" in r.stderr
    assert changelog.read_bytes() == before_changelog
    assert snapshot(frags) == before_frags


def test_check_writes_nothing(tmp_path):
    frags = tmp_path / "changelog.d"
    changelog = make_changelog(tmp_path)
    frag(frags, "7.md", {"Added": ["- A."]})
    frag(frags, "8.md", {"Fixed": ["- B."]})
    before_changelog = changelog.read_bytes()
    before_frags = snapshot(frags)
    r = run("--check", "--changelog", changelog, "--fragments", frags)
    assert r.returncode == 0, r.stderr
    assert "2 fragment(s) OK" in r.stdout
    assert changelog.read_bytes() == before_changelog
    assert snapshot(frags) == before_frags


def test_check_with_no_fragments_is_ok(tmp_path):
    frags = tmp_path / "changelog.d"
    frags.mkdir()
    changelog = make_changelog(tmp_path)
    r = run("--check", "--changelog", changelog, "--fragments", frags)
    assert r.returncode == 0, r.stderr
    assert "0 fragment(s) OK" in r.stdout


def test_fold_refuses_existing_version_and_no_fragments(tmp_path):
    frags = tmp_path / "changelog.d"
    changelog = make_changelog(tmp_path)
    frags.mkdir()
    r = run("0.2.0", "--changelog", changelog, "--fragments", frags)
    assert r.returncode == 1
    assert "no fragments to fold" in r.stderr
    frag(frags, "7.md", {"Added": ["- A."]})
    before = changelog.read_bytes()
    r = run("0.1.0", "--changelog", changelog, "--fragments", frags)
    assert r.returncode == 1
    assert "already has ## [0.1.0]" in r.stderr
    assert changelog.read_bytes() == before
    assert (frags / "7.md").exists()


def test_fold_requires_version(tmp_path):
    r = run("--changelog", tmp_path / "x.md", "--fragments", tmp_path)
    assert r.returncode == 2


def test_real_changelog_is_preserved(tmp_path):
    original = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(original, encoding="utf-8")
    frags = tmp_path / "changelog.d"
    frag(frags, "5.md", {"Added": ["- Five."]})
    frag(frags, "6.md", {"Changed": ["- Six."]})
    r = run("9.9.9", "--date", "2026-12-30", "--changelog", changelog, "--fragments", frags)
    assert r.returncode == 0, r.stderr
    new = changelog.read_text(encoding="utf-8")
    i = original.index("\n## [") + 1
    assert new[:i] == original[:i]
    assert new.endswith(original[i:])
    inserted = new[i : len(new) - len(original[i:])]
    assert inserted.startswith("## [9.9.9] — 2026-12-30\n")
    assert inserted.endswith("\n\n---\n\n")
    release = original.split("## [0.2.1]", 1)[1].split("\n## [", 1)[0]
    assert new.split("## [0.2.1]", 1)[1].split("\n## [", 1)[0] == release


def test_script_imports_only_stdlib():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
    assert mods
    assert mods <= set(sys.stdlib_module_names)


def test_check_passes_on_repo_fragments():
    assert (ROOT / "changelog.d").is_dir()
    assert (ROOT / "changelog.d" / "README.md").is_file()
    r = run("--check")
    assert r.returncode == 0, r.stderr
    assert re.search(r"\d+ fragment\(s\) OK", r.stdout), r.stdout


def test_changelog_has_no_unreleased_section():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [Unreleased]" not in text


def test_readme_example_fragment_passes_check(tmp_path):
    readme = (ROOT / "changelog.d" / "README.md").read_text(encoding="utf-8")
    m = re.search(r"```markdown\n(.*?)\n```", readme, re.S)
    assert m, "changelog.d/README.md has no ```markdown example"
    d = tmp_path / "frags"
    d.mkdir()
    (d / "42.md").write_text(m.group(1) + "\n", encoding="utf-8")
    r = run("--check", "--fragments", d)
    assert r.returncode == 0, r.stderr
    assert "1 fragment(s) OK" in r.stdout


def test_docs_point_at_fragments():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    header = changelog.split("\n## [", 1)[0]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for text in (header, readme):
        assert "changelog.d/" in text
        assert "scripts/fold_changelog.py" in text
    frag_readme = (ROOT / "changelog.d" / "README.md").read_text(encoding="utf-8")
    for needle in (
        "scripts/fold_changelog.py",
        "--check",
        "### Wire-compat",
        "Envelope shape",
        "Topic layout",
        "Retain/QoS defaults",
        "MCP tool contract",
    ):
        assert needle in frag_readme, needle


def test_ci_runs_fragment_check():
    wf = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    assert "scripts/fold_changelog.py --check" in wf
