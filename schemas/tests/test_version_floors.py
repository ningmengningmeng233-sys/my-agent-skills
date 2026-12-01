# -*- coding: utf-8 -*-
"""版本下限一致性门禁：声明的 Python/Node 下限不得低于 CI 实际实测的下限。"""
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import cabinet_tools as ct  # noqa: E402

CI_TEXT = """
      matrix:
        python: ["3.12", "3.13"]
      uses: actions/setup-python@v6
        with:
          python-version: "3.12"
      uses: actions/setup-node@v6
        with:
          node-version: "24"
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_declared_floor_matching_ci_is_clean(tmp_path):
    _write(tmp_path / "skillA" / "SKILL.md", "# A\n\nPython ≥ 3.12 可用。\n")
    _write(tmp_path / "skillA" / "pyproject.toml",
           '[project]\nrequires-python = ">=3.12"\n')
    assert ct.find_version_floor_violations(tmp_path, CI_TEXT) == []


def test_python_floor_below_ci_is_reported_with_path(tmp_path):
    _write(tmp_path / "skillB" / "INSTALL.md", "- Python ≥ 3.10（产线脚本）。\n")
    violations = ct.find_version_floor_violations(tmp_path, CI_TEXT)
    assert violations, "声明 3.10 低于 CI 实测 3.12，必须报违规"
    assert any("skillB/INSTALL.md" in v for v in violations), violations
    assert any("Python ≥ 3.10" in v and "3.12" in v for v in violations), violations


def test_node_floor_below_ci_is_reported(tmp_path):
    _write(tmp_path / "skillC" / "README.md", "需要 Node ≥ 18 运行质量门。\n")
    violations = ct.find_version_floor_violations(tmp_path, CI_TEXT)
    assert any("Node ≥ 18" in v and "24" in v for v in violations), violations


def test_excluded_paths_are_not_reported(tmp_path):
    _write(tmp_path / "vendor" / "README.md", "Python ≥ 3.8\n")
    _write(tmp_path / "x" / "vendor" / "README.md", "Python ≥ 3.8\n")
    assert ct.find_version_floor_violations(tmp_path, CI_TEXT) == []
