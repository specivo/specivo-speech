"""The diff-scoped structure check in ``scripts/complexity_diff.py``.

These tests pin what the check reports as new or worse and what it leaves
alone (old debt, code moved between files), on small samples.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "complexity_diff.py"
_spec = importlib.util.spec_from_file_location("complexity_diff", _SCRIPT)
assert _spec is not None and _spec.loader is not None
cd = importlib.util.module_from_spec(_spec)
sys.modules["complexity_diff"] = cd  # dataclasses resolve annotations through sys.modules
_spec.loader.exec_module(cd)


def _branchy(name: str, branches: int, indent: str = "") -> str:
    """A function with cognitive complexity ``branches`` (one flat ``if`` each)."""
    body = "".join(f"{indent}    if x == {i}:\n{indent}        return {i}\n" for i in range(branches))
    return f"{indent}def {name}(x):\n{body}{indent}    return -1\n"


def _messages(findings: list) -> list[str]:
    return [str(f) for f in findings]


class TestFunctionFindings:
    def test_new_function_above_the_limit_is_listed(self) -> None:
        head = _branchy("route", 16)
        assert _messages(cd.function_findings("m.py", None, head)) == ["m.py:1: route - cognitive 16, new"]

    def test_new_function_at_the_limit_is_not_listed(self) -> None:
        assert cd.function_findings("m.py", None, _branchy("route", 15)) == []

    def test_function_that_got_worse_is_listed_with_its_old_score(self) -> None:
        found = cd.function_findings("m.py", _branchy("route", 9), _branchy("route", 17))
        assert _messages(found) == ["m.py:1: route - cognitive 17, was 9"]

    def test_old_debt_that_did_not_grow_is_left_alone(self) -> None:
        source = _branchy("route", 25)
        assert cd.function_findings("m.py", source, source) == []

    def test_method_names_are_dotted(self) -> None:
        head = "class Service:\n" + _branchy("run", 16, "    ")
        names = [f.message.split(" - ")[0] for f in cd.function_findings("m.py", None, head)]
        assert names == ["Service.run"]

    def test_nested_function_counts_in_its_parent(self) -> None:
        head = "def outer():\n" + _branchy("inner", 16, "    ") + "    return inner\n"
        found = cd.function_findings("m.py", None, head)
        assert [f.message.split(" - ")[0] for f in found] == ["outer"]

    def test_function_moved_from_another_touched_file_is_not_new(self) -> None:
        baseline = cd.Baseline.of([(_branchy("route", 17), "")])
        assert cd.function_findings("new.py", None, _branchy("route", 17), baseline=baseline) == []

    def test_same_name_still_in_its_own_file_does_not_hide_a_new_function(self) -> None:
        other = _branchy("route", 20)
        baseline = cd.Baseline.of([(other, other + "\nX = 1\n")])
        found = cd.function_findings("api.py", None, _branchy("route", 18), baseline=baseline)
        assert _messages(found) == ["api.py:1: route - cognitive 18, new"]

    def test_moved_function_that_also_grew_is_listed(self) -> None:
        baseline = cd.Baseline.of([(_branchy("route", 16), None)])
        found = cd.function_findings("new.py", None, _branchy("route", 19), baseline=baseline)
        assert _messages(found) == ["new.py:1: route - cognitive 19, was 16"]

    def test_complexipy_ignore_markers_do_not_hide_a_function(self) -> None:
        for marker in ("# noqa: complexipy", "# complexipy: ignore"):
            head = _branchy("route", 16).replace("def route(x):", f"def route(x):  {marker}")
            assert _messages(cd.function_findings("m.py", None, head)) == ["m.py:1: route - cognitive 16, new"]

    def test_max_complexity_widens_the_list(self) -> None:
        assert len(cd.function_findings("m.py", None, _branchy("route", 6), max_complexity=5)) == 1


class TestNoqaFindings:
    def test_added_complexity_noqa_is_listed(self) -> None:
        head = "def f(a, b, c, d, e, f, g, h, i, j, k):  # noqa: PLR0913\n    pass\n"
        assert _messages(cd.noqa_findings("m.py", "", head)) == ["m.py:1: # noqa: PLR0913"]

    def test_c901_in_a_list_of_codes_is_listed(self) -> None:
        head = "def f():  # noqa: E501, C901 - reason\n    pass\n"
        assert len(cd.noqa_findings("m.py", None, head)) == 1

    def test_complexipy_noqa_is_listed(self) -> None:
        head = "def f():  # noqa: complexipy\n    pass\n"
        assert _messages(cd.noqa_findings("m.py", None, head)) == ["m.py:1: # noqa: complexipy"]

    def test_complexipy_ignore_comment_is_listed(self) -> None:
        head = "def f():  # complexipy: ignore\n    pass\n"
        assert _messages(cd.noqa_findings("m.py", None, head)) == ["m.py:1: # complexipy: ignore"]

    def test_other_noqa_codes_are_ignored(self) -> None:
        assert cd.noqa_findings("m.py", None, "x = 1  # noqa: S608\n") == []

    def test_existing_and_moved_noqa_lines_are_not_added(self) -> None:
        line = "def f(a, b):  # noqa: PLR0913"
        assert cd.noqa_findings("m.py", f"{line}\n", f"{line}\n") == []
        baseline = cd.Baseline.of([(f"class A:\n    {line}\n        pass\n", None)])
        assert cd.noqa_findings("new.py", None, f"{line}\n    pass\n", baseline) == []

    def test_a_file_that_does_not_parse_is_skipped(self) -> None:
        broken = "def f(:\n"
        assert cd.Baseline.of([(broken, None)]).complexities == {}
        assert cd.function_findings("m.py", broken, broken) == []


class TestSizeFinding:
    def test_module_over_the_limit_that_grew_is_listed(self) -> None:
        found = cd.size_finding("m.py", "x\n" * 790, "x\n" * 810, max_lines=800)
        assert found is not None
        assert str(found) == "m.py: 810 lines (+20), limit 800"

    def test_module_over_the_limit_that_shrank_is_left_alone(self) -> None:
        assert cd.size_finding("m.py", "x\n" * 900, "x\n" * 850, max_lines=800) is None

    def test_module_under_the_limit_is_left_alone(self) -> None:
        assert cd.size_finding("m.py", None, "x\n" * 100, max_lines=800) is None


class TestParseNameStatus:
    def test_statuses_map_to_files_and_touched_base_paths(self) -> None:
        name_status = "\0".join(
            [
                "M", "src/specivo_speech/a b.py",
                "A", "src/specivo_speech/b.py",
                "D", "src/specivo_speech/c.py",
                "R087", "src/specivo_speech/old.py", "src/specivo_speech/new.py",
                "C075", "src/specivo_speech/src.py", "src/specivo_speech/copy.py",
                "",
            ]
        )  # fmt: skip
        changes = cd.parse_name_status(name_status, ["src/specivo_speech/untracked.py"])
        assert changes.files == {
            "src/specivo_speech/untracked.py": None,
            "src/specivo_speech/a b.py": "src/specivo_speech/a b.py",
            "src/specivo_speech/b.py": None,
            "src/specivo_speech/new.py": "src/specivo_speech/old.py",
            "src/specivo_speech/copy.py": None,
        }
        assert changes.touched == {
            "src/specivo_speech/a b.py": "src/specivo_speech/a b.py",
            "src/specivo_speech/c.py": None,
            "src/specivo_speech/old.py": "src/specivo_speech/new.py",
        }


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


class TestMain:
    @pytest.fixture
    def repo(self, tmp_path: Path) -> Path:
        _git(tmp_path, "init", "-q", "-b", "main")
        _git(tmp_path, "config", "user.email", "dev@example.com")
        _git(tmp_path, "config", "user.name", "Dev")
        (tmp_path / "src" / "specivo_speech").mkdir(parents=True)
        (tmp_path / "src" / "specivo_speech" / "old.py").write_text(_branchy("kept", 20))
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-q", "-m", "base")
        _git(tmp_path, "branch", "release/9.9.9")
        return tmp_path

    def test_reports_uncommitted_work_when_run_from_a_subdirectory(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "src" / "specivo_speech" / "new.py").write_text(_branchy("route", 16))
        monkeypatch.chdir(repo / "src" / "specivo_speech")
        assert cd.main(["--base", "release/9.9.9"]) == 0
        out = capsys.readouterr().out
        assert "src/specivo_speech/new.py:1: route - cognitive 16, new" in out
        assert "kept" not in out

    def test_checks_the_scripts_directory_too(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "scripts").mkdir()
        (repo / "scripts" / "tool.py").write_text(_branchy("report", 16))
        (repo / "docs").mkdir()
        (repo / "docs" / "example.py").write_text(_branchy("sample", 16))
        monkeypatch.chdir(repo)
        assert cd.main(["--base", "release/9.9.9"]) == 0
        out = capsys.readouterr().out
        assert "scripts/tool.py:1: report - cognitive 16, new" in out
        assert "sample" not in out

    def test_unknown_base_exits_2_without_a_traceback(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(repo)
        assert cd.main(["--base", "release/0.0.0"]) == 2
        assert "failed" in capsys.readouterr().err
