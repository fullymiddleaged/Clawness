"""
Tests for the SessionStart project-stack detection note.

Runs under pytest, or standalone:  python tests/test_stack_detect.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
STACK_DETECT = REPO / "hooks" / "stack_detect.py"
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _run(cwd: Path, env_extra: dict | None = None) -> str:
    env = dict(os.environ)
    env.pop("CLAW_NO_STACK_NOTE", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(STACK_DETECT)],
        input=json.dumps({"cwd": str(cwd)}),
        capture_output=True, text=True, env=env,
    ).stdout


def test_detects_python():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "pyproject.toml").write_text("[project]\nname='x'\n")
        out = _run(Path(d))
        assert "Python" in out
        assert "Detected project stack" in out


def test_detects_node_frameworks_and_infra():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "package.json").write_text('{"dependencies":{"next":"14","react":"18"}}')
        (Path(d) / "Dockerfile").write_text("FROM node\n")
        out = _run(Path(d))
        for label in ("Next.js", "React", "Docker"):
            assert label in out


def test_plain_node_app_not_mislabelled_react():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "package.json").write_text('{"dependencies":{"express":"4"}}')
        out = _run(Path(d))
        assert "TypeScript" in out      # node/ts is fair
        assert "React" not in out        # but not React


def test_declared_majors_ride_the_labels():
    # "Next.js 14" is the difference between App Router advice and Pages Router
    # advice; the bare label carries neither.
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "package.json").write_text(
            '{"dependencies":{"next":"^14.2.3","react":"18.3.1"},'
            '"devDependencies":{"typescript":">=5.4.0"}}'
        )
        out = _run(Path(d))
        assert "Next.js 14.2" in out
        assert "React 18.3" in out
        assert "TypeScript 5.4" in out
        assert "major versions shown" in out


def test_frameworks_without_a_stack_label_still_get_versioned():
    # Pydantic and SQLAlchemy aren't stack labels of their own, but writing v1 code
    # against v2 is exactly the failure this note exists to prevent.
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "requirements.txt").write_text(
            "fastapi>=0.110.0\npydantic==2.7.1\nsqlalchemy~=1.4.52\n"
        )
        out = _run(Path(d))
        assert "Pydantic 2.7" in out
        assert "SQLAlchemy 1.4" in out


def test_unreadable_version_is_omitted_not_guessed():
    # A guessed version is worse than none — it gets acted on. `*`, git URLs and
    # workspace protocols all yield nothing, and the note falls back to the label.
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "package.json").write_text(
            '{"dependencies":{"react":"*","next":"github:vercel/next.js"}}'
        )
        out = _run(Path(d))
        assert "React" in out
        assert "major versions shown" not in out


def test_silent_when_nothing_detected():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "README.txt").write_text("just notes\n")
        assert _run(Path(d)).strip() == ""


def test_opt_out_is_silent():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "pyproject.toml").write_text("[project]\nname='x'\n")
        assert _run(Path(d), {"CLAW_NO_STACK_NOTE": "1"}).strip() == ""


# --- scan_project directly -------------------------------------------------
# Until now scan_project was only exercised through this hook by subprocess, so a
# regression in the detection tables surfaced as a confusing note-text failure.

sys.path.insert(0, str(REPO))
from clawness.init import (  # noqa: E402
    _clean_version,
    _python_version,
    _walk_project,
    scan_project,
)


def test_clean_version_strips_range_operators():
    assert _clean_version("^14.2.3") == "14.2"
    assert _clean_version(">=5.4.0") == "5.4"
    assert _clean_version("~1.4.52") == "1.4"
    assert _clean_version("18") == "18"
    # No numeric lead → no guess.
    for spec in ("*", "latest", "", "github:vercel/next.js", "workspace:*"):
        assert _clean_version(spec) == ""


def test_python_version_does_not_match_inside_a_longer_name():
    # "openai" must not be read out of "langchain-openai"; the same word-boundary
    # bug is why the domain scan over-detects.
    content = "langchain-openai==0.1.0\nsqlalchemy~=2.0.30\n"
    assert _python_version(content, "sqlalchemy") == "2.0"
    assert _python_version(content, "openai") == ""


def test_scan_project_reports_versions_and_domains_together():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "package.json").write_text(
            '{"dependencies":{"next":"^14.2.3"}}', encoding="utf-8"
        )
        (root / "requirements.txt").write_text("pydantic==2.7.1\n", encoding="utf-8")
        scan = scan_project(root)
        assert scan["versions"] == {"Next.js": "14.2", "Pydantic": "2.7"}
        assert {"nextjs", "react", "typescript"} <= set(scan["domains"])


# --- the bounded walk ------------------------------------------------------
# `Path.glob` is not recursive, so before 1.18.0 the extension detectors only ever
# saw the repo root and a project with src/styles/ never triggered `css`. These pin
# both halves of the fix: that nesting is now seen, and that seeing it stays bounded.

def test_extension_detectors_see_nested_files():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "src" / "styles").mkdir(parents=True)
        (root / "src" / "styles" / "main.css").write_text("body{}", encoding="utf-8")
        assert "css" in scan_project(root)["domains"]


def test_walk_skips_vendored_trees():
    # A stray .py under node_modules must not make a React app a Python project.
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "node_modules" / "pkg").mkdir(parents=True)
        (root / "node_modules" / "pkg" / "setup.py").write_text("x", encoding="utf-8")
        (root / "package.json").write_text("{}", encoding="utf-8")
        assert "python" not in scan_project(root)["domains"]


def test_walk_respects_the_depth_cap():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        deep = root / "a" / "b" / "c" / "d" / "e"
        deep.mkdir(parents=True)
        (deep / "x.py").write_text("x", encoding="utf-8")
        assert "python" not in scan_project(root)["domains"]
        (root / "a" / "b" / "c" / "y.py").write_text("x", encoding="utf-8")
        assert "python" in scan_project(root)["domains"]


def test_walk_respects_the_entry_cap():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        for i in range(12):
            (root / f"f{i}.txt").write_text("x", encoding="utf-8")
        assert len(_walk_project(root, max_entries=5)) == 5


def test_root_anchored_detector_ignores_a_nested_match():
    # "./main.py" means FastAPI only at the top of the project; nested it is noise.
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "scripts").mkdir()
        (root / "scripts" / "main.py").write_text("x", encoding="utf-8")
        assert "fastapi" not in scan_project(root)["domains"]
        (root / "main.py").write_text("x", encoding="utf-8")
        assert "fastapi" in scan_project(root)["domains"]


def test_path_pattern_matches_a_nested_layout_but_not_a_bare_file():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        wf = root / "packages" / "app" / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "ci.yml").write_text("on: push", encoding="utf-8")
        assert ("GitHub Actions CI", ["general"]) in scan_project(root)["detected"]
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "anywhere.yml").write_text("on: push", encoding="utf-8")
        assert ("GitHub Actions CI", ["general"]) not in scan_project(root)["detected"]


def test_scan_project_survives_a_malformed_manifest():
    # Fails open: a broken package.json costs detection, never the session.
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "package.json").write_text("{not json at all", encoding="utf-8")
        scan = scan_project(root)
        assert scan["versions"] == {}
        assert "typescript" in scan["domains"]   # the file's presence still counts


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok  {name}")
            except Exception as e:  # noqa: BLE001
                print(f"FAIL {name}: {e}")
    print("done")
