# Copyright (c) 2026 Ivan Tugay
# SPDX-License-Identifier: GPL-3.0-or-later
# Licensed under GPL-3.0 or later; see https://www.gnu.org/licenses/gpl-3.0.html

"""Tests for tools/list.py with a stand-in gh (a Python script) on PATH.

The stand-in answers from a JSON scenario file and logs every call, so no network and no real
repository are involved. Unix only: the stand-in relies on a shebang."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="stand-in gh uses a shebang")

LIST_PY = Path(__file__).resolve().parents[1] / "tools" / "list.py"

FAKE_GH = """\
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
scenario = json.load(open(os.environ["FAKE_GH_SCENARIO"]))
key = " ".join(args)
for prefix, reply in scenario.items():
    if key.startswith(prefix):
        sys.stdout.write(reply.get("stdout", ""))
        sys.stderr.write(reply.get("stderr", ""))
        sys.exit(reply.get("code", 0))
sys.stderr.write("unexpected gh call: " + key)
sys.exit(3)
"""

RUNS_EMPTY: dict[str, dict[str, object]] = {
    f"run list --repo {repo}": {"stdout": "[]"} for repo in ("pyrlyn/a", "pyrlyn/b")
}


def load_list(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setitem(sys.modules, "questionary", ModuleType("questionary"))
    spec = importlib.util.spec_from_file_location("pyrlyn_tools_list", LIST_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "pyrlyn_tools_list", module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gh_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "gh"
    fake.write_text(f"#!{sys.executable}\n{FAKE_GH}")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_GH_LOG", str(tmp_path / "calls.log"))
    monkeypatch.setenv("FAKE_GH_SCENARIO", str(tmp_path / "scenario.json"))
    return tmp_path


def scenario(directory: Path, replies: dict[str, dict[str, object]]) -> None:
    (directory / "scenario.json").write_text(json.dumps(replies))


def calls(directory: Path) -> list[list[str]]:
    log = directory / "calls.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def args() -> argparse.Namespace:
    return argparse.Namespace(dry_run=False, method="squash", include_drafts=False)


def pr(number: int) -> dict[str, object]:
    return {
        "number": number,
        "title": "t",
        "isDraft": False,
        "headRefOid": "abc",
        "createdAt": "2026-01-01",
        "baseRefName": "main",
    }


def test_listing_failure_in_one_repo_keeps_the_report_of_the_others(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = load_list(monkeypatch)
    scenario(
        gh_env,
        {
            **RUNS_EMPTY,
            "pr list --repo pyrlyn/a": {"stdout": json.dumps([pr(1)])},
            "pr list --repo pyrlyn/b": {"stderr": "HTTP 502", "code": 1},
            "pr view 1 --repo pyrlyn/a --json headRefOid": {"stdout": '{"headRefOid":"abc"}'},
            "pr merge 1 --repo pyrlyn/a": {},
            "pr view 1 --repo pyrlyn/a --json mergeCommit": {
                "stdout": '{"mergeCommit":{"oid":"deadbeef00"}}'
            },
        },
    )
    results = [module.process_repo(repo, args()) for repo in ("pyrlyn/a", "pyrlyn/b")]
    module.print_report(results, False)
    out = capsys.readouterr().out
    assert results[0].merged == [1]
    assert results[1].errors and "HTTP 502" in results[1].errors[0]
    assert "merged: #1" in out
    assert "error: list pull requests: HTTP 502" in out


def test_run_listing_failure_does_not_stop_merging(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_list(monkeypatch)
    scenario(
        gh_env,
        {
            "run list --repo pyrlyn/a": {"stderr": "HTTP 500", "code": 1},
            "pr list --repo pyrlyn/a": {"stdout": json.dumps([pr(1)])},
            "pr view 1 --repo pyrlyn/a --json headRefOid": {"stdout": '{"headRefOid":"abc"}'},
            "pr merge 1 --repo pyrlyn/a": {},
            "pr view 1 --repo pyrlyn/a --json mergeCommit": {
                "stdout": '{"mergeCommit":{"oid":"deadbeef00"}}'
            },
        },
    )
    result = module.process_repo("pyrlyn/a", args())
    assert result.merged == [1]
    assert result.errors and "list runs: HTTP 500" in result.errors[0]


def test_invalid_json_from_gh_is_a_gh_error(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_list(monkeypatch)
    scenario(gh_env, {"pr list --repo pyrlyn/b": {"stdout": "<html>bad gateway</html>"}})
    with pytest.raises(module.GhError, match="invalid JSON"):
        module.open_prs("pyrlyn/b")
    result = module.process_repo("pyrlyn/b", args())
    assert result.errors and "invalid JSON" in result.errors[-1]


def test_missing_gh_is_a_gh_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = load_list(monkeypatch)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(module.GhError, match="cannot run gh"):
        module.gh("api", "user")
    with pytest.raises(SystemExit, match="not authenticated"):
        module.ensure_gh_auth()


def merged_after_delete_failure(state: str) -> dict[str, dict[str, object]]:
    return {
        **RUNS_EMPTY,
        "pr list --repo pyrlyn/a": {"stdout": json.dumps([pr(1)])},
        "pr view 1 --repo pyrlyn/a --json headRefOid": {"stdout": '{"headRefOid":"abc"}'},
        "pr merge 1 --repo pyrlyn/a": {"stderr": "failed to delete branch", "code": 1},
        "pr view 1 --repo pyrlyn/a --json state": {"stdout": json.dumps({"state": state})},
        "pr view 1 --repo pyrlyn/a --json mergeCommit": {
            "stdout": '{"mergeCommit":{"oid":"deadbeef00"}}'
        },
        "api -X PUT repos/pyrlyn/a/pulls/1/merge": {
            "stderr": "Pull Request is not mergeable",
            "code": 1,
        },
    }


def test_merge_that_succeeded_before_a_branch_delete_failure_counts_as_merged(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_list(monkeypatch)
    scenario(gh_env, merged_after_delete_failure("MERGED"))
    result = module.process_repo("pyrlyn/a", args())
    assert result.merged == [1]
    assert result.failed == {}
    assert not any(call[:3] == ["api", "-X", "PUT"] for call in calls(gh_env))


def test_merge_failure_on_an_open_pr_still_uses_the_api_fallback(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_list(monkeypatch)
    scenario(gh_env, merged_after_delete_failure("OPEN"))
    result = module.process_repo("pyrlyn/a", args())
    assert result.merged == []
    assert 1 in result.failed
    assert any(call[:3] == ["api", "-X", "PUT"] for call in calls(gh_env))


def test_merge_counts_as_merged_when_its_merge_commit_cannot_be_read(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_list(monkeypatch)
    replies = merged_after_delete_failure("MERGED")
    replies["pr merge 1 --repo pyrlyn/a"] = {}
    replies["pr view 1 --repo pyrlyn/a --json mergeCommit"] = {"stderr": "HTTP 502", "code": 1}
    scenario(gh_env, replies)
    result = module.process_repo("pyrlyn/a", args())
    assert result.merged == [1]
    assert result.failed == {}


def test_merge_after_a_branch_delete_failure_counts_when_its_merge_commit_cannot_be_read(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_list(monkeypatch)
    replies = merged_after_delete_failure("MERGED")
    replies["pr view 1 --repo pyrlyn/a --json mergeCommit"] = {"stderr": "HTTP 502", "code": 1}
    scenario(gh_env, replies)
    result = module.process_repo("pyrlyn/a", args())
    assert result.merged == [1]
    assert result.failed == {}
    assert not any(call[:3] == ["api", "-X", "PUT"] for call in calls(gh_env))


def test_api_fallback_merge_with_an_unreadable_reply_counts_as_merged(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_list(monkeypatch)
    replies = merged_after_delete_failure("OPEN")
    replies["api -X PUT repos/pyrlyn/a/pulls/1/merge"] = {"stdout": "<html>ok</html>"}
    scenario(gh_env, replies)
    result = module.process_repo("pyrlyn/a", args())
    assert result.merged == [1]
    assert result.failed == {}


def test_merge_uses_the_commit_from_the_listing(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_list(monkeypatch)
    replies = merged_after_delete_failure("OPEN")
    # Somebody pushed after the listing: GitHub now has another head commit.
    replies["pr view 1 --repo pyrlyn/a --json headRefOid"] = {"stdout": '{"headRefOid":"new"}'}
    replies["pr merge 1 --repo pyrlyn/a"] = {"stderr": "Head branch was modified", "code": 1}
    scenario(gh_env, replies)
    result = module.process_repo("pyrlyn/a", args(), [pr(1)])
    assert result.merged == []
    assert "Head branch was modified" in result.failed[1]
    merges = [call for call in calls(gh_env) if call[:2] == ["pr", "merge"]]
    assert [call[call.index("--match-head-commit") + 1] for call in merges] == ["abc"]
    fallback = [call for call in calls(gh_env) if call[:3] == ["api", "-X", "PUT"]]
    assert ["sha=abc" in call for call in fallback] == [True]


def test_main_merges_only_what_was_listed_before_the_confirmation(
    gh_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = load_list(monkeypatch)
    replies: dict[str, dict[str, object]] = {
        **merged_after_delete_failure("MERGED"),
        "api user": {"stdout": '{"login":"someone"}'},
        "api --paginate --slurp user/orgs": {"stdout": "[[]]"},
        "api --paginate --slurp user/repos": {
            "stdout": '[[{"full_name":"pyrlyn/a"},{"full_name":"pyrlyn/b"}]]'
        },
        "pr list --repo pyrlyn/b": {"stderr": "HTTP 502", "code": 1},
        "pr merge": {},
    }
    scenario(gh_env, replies)

    class Answer:
        def __init__(self, value: object) -> None:
            self.value = value

        def ask(self) -> object:
            return self.value

    def confirm(*_: object, **__: object) -> Answer:
        # While the question is open, another pull request appears and the failed listing recovers.
        late = dict(replies)
        late["pr list --repo pyrlyn/a"] = {"stdout": json.dumps([pr(1), pr(2)])}
        late["pr list --repo pyrlyn/b"] = {"stdout": json.dumps([pr(3)])}
        scenario(gh_env, late)
        return Answer(True)

    questions = sys.modules["questionary"]
    monkeypatch.setattr(
        questions, "checkbox", lambda *_, **__: Answer(["pyrlyn/a", "pyrlyn/b"]), raising=False
    )
    monkeypatch.setattr(questions, "select", lambda *_, **__: Answer("Merge all open PRs"), raising=False)
    monkeypatch.setattr(questions, "confirm", confirm, raising=False)
    monkeypatch.setattr(sys, "argv", ["list.py"])

    assert module.main() == 1  # the repository that could not be listed is reported
    assert "error: list pull requests: HTTP 502" in capsys.readouterr().out
    merges = [call[:5] for call in calls(gh_env) if call[:2] == ["pr", "merge"]]
    assert merges == [["pr", "merge", "1", "--repo", "pyrlyn/a"]]
