from importlib import import_module
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from pr_review_agent import github_client
from pr_review_agent.main import app
from pr_review_agent.nodes import analyze, cross_ref, decide, fetch
from pr_review_agent.security import subgraph

PR_URL = "https://github.com/example/project/pull/42"
THREAD_ID = "pr-42-test"


class ReviewModel:
    def invoke(self, messages):
        prompt = messages[0].content
        if prompt.startswith("Security review"):
            assert "Check for:" in prompt
            content = '[{"issue": "Add a regression test", "severity": "MEDIUM"}]'
        elif prompt.startswith("You are orchestrating"):
            if "Security scan already completed: False" in prompt:
                content = '{"action": "security_check"}'
            elif "related.py" not in prompt:
                content = '{"action": "read_more", "files_to_read": ["related.py"]}'
            else:
                content = '{"action": "synthesize"}'
        elif prompt.startswith("PR title:"):
            content = "Draft review with a verdict"
        else:
            content = "Per-file review"
        return SimpleNamespace(content=content)


class FakePullRequest:
    number = 42
    title = "Example"
    body = ""
    user = SimpleNamespace(login="reviewer")
    base = SimpleNamespace(ref="main")
    comment_url = f"{PR_URL}#issuecomment-1"

    def __init__(self):
        self.comments = []
        self.lose_post_response = False

    def get_files(self):
        return [
            SimpleNamespace(filename="session.py", patch='+changed = "{example}"'),
            SimpleNamespace(filename="other.py", patch="+changed = True"),
        ]

    def get_issue_comments(self):
        return self.comments

    def create_issue_comment(self, body):
        comment = SimpleNamespace(body=body, user=self.user, html_url=self.comment_url)
        self.comments.append(comment)
        if self.lose_post_response:
            raise RuntimeError("GitHub accepted the comment but the response was lost.")
        return comment


@pytest.fixture
def workflow(monkeypatch, tmp_path):
    pull = FakePullRequest()
    repo = SimpleNamespace(get_pull=lambda number: pull)
    client = SimpleNamespace(get_repo=lambda name: repo, get_user=lambda: pull.user)
    monkeypatch.setattr(github_client, "get_github_client", lambda: client)
    monkeypatch.setattr(fetch, "get_file_at_ref", lambda repo, path, ref: "Base content")
    monkeypatch.setattr(cross_ref, "get_file_at_ref", lambda repo, path, ref: "Related content")
    model = ReviewModel()
    for module in (analyze, decide, subgraph, import_module("pr_review_agent.nodes.synthesize")):
        monkeypatch.setattr(module, "model", model)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'reviews.db'}")
    return CliRunner(), pull


def start(runner):
    return runner.invoke(app, ["review", PR_URL, "--thread", THREAD_ID])


def test_review_streams_and_saves_a_draft_before_posting(workflow):
    runner, pull = workflow
    result = start(runner)
    assert result.exit_code == 0, result.output
    assert "▶ fetch_pr" in result.output
    assert "▶ security_scan" in result.output
    assert "▶ read_cross_ref" in result.output
    assert "Awaiting approval" in result.output
    assert "Draft review with a verdict" in result.output
    assert "Add a regression test" in result.output
    assert pull.comments == []

    result = runner.invoke(app, ["status", THREAD_ID])
    assert result.exit_code == 0, result.output
    assert "Files reviewed: 2" in result.output
    assert "Awaiting approval" in result.output

    result = runner.invoke(app, ["approve", THREAD_ID])
    assert result.exit_code == 0, result.output
    assert pull.comment_url in result.output
    assert len(pull.comments) == 1
    assert "Draft review with a verdict" in pull.comments[0].body
    assert "Add a regression test" in pull.comments[0].body


def test_approval_uses_edited_text_and_retry_reuses_posted_comment(workflow):
    runner, pull = workflow
    assert start(runner).exit_code == 0
    pull.lose_post_response = True
    result = runner.invoke(app, ["approve", THREAD_ID, "--edit", "Edited review"])
    assert result.exit_code == 1, result.output
    assert len(pull.comments) == 1
    assert pull.comments[0].body.endswith("Edited review")

    for _ in range(2):
        result = runner.invoke(app, ["approve", THREAD_ID])
        assert result.exit_code == 0, result.output
        assert pull.comment_url in result.output
    assert len(pull.comments) == 1


def test_approval_rejects_unknown_thread_or_blank_edit(workflow):
    runner, pull = workflow
    assert runner.invoke(app, ["approve", THREAD_ID]).exit_code == 1
    assert start(runner).exit_code == 0
    assert runner.invoke(app, ["approve", THREAD_ID, "--edit", " "]).exit_code == 2
    assert pull.comments == []
