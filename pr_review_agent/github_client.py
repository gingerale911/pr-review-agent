import os
import subprocess
import re
from github import Github
from pr_review_agent.logging_utils import log_action


def get_github_client() -> Github:
    log_action("tool", "GitHub client init", "source=env_or_gh_cli")
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if not token:
        try:
            token = subprocess.check_output(["gh", "auth", "token"], text=True).strip()
        except Exception:
            token = None
    if not token:
        raise RuntimeError(
            "No GitHub token available. Set GITHUB_TOKEN or run 'gh auth login' and ensure 'gh auth token' works."
        )
    return Github(token)


def parse_pr_url(pr_url: str) -> tuple[str, int]:
    match = re.fullmatch(
        r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9][0-9]*)/?",
        pr_url,
    )
    if not match:
        raise ValueError("Expected https://github.com/OWNER/REPO/pull/NUMBER.")
    return match[1], int(match[2])


def get_repo_and_pr(pr_url: str):
    target, pr_number = parse_pr_url(pr_url)
    log_action("tool", "GitHub API call", f"method=get_repo owner_repo={target}")
    repo = get_github_client().get_repo(target)
    log_action("tool", "GitHub API call", f"method=get_pull number={pr_number}")
    return repo, repo.get_pull(pr_number)


def get_repo(pr_url: str):
    target, _ = parse_pr_url(pr_url)
    return get_github_client().get_repo(target)


def get_file_at_ref(repo, filename: str, ref: str) -> str:
    try:
        log_action("tool", "GitHub API call", f"method=get_contents repo={repo.full_name} ref={ref} path={filename}")
        content = repo.get_contents(filename, ref=ref)
        return content.decoded_content.decode("utf-8")
    except Exception:
        log_action("tool", "GitHub API call", f"method=get_contents failed repo={repo.full_name} ref={ref} path={filename}")
        return ""


def post_review_comment(pr_url: str, review_text: str, *, marker: str) -> str:
    target, pr_number = parse_pr_url(pr_url)
    client = get_github_client()
    pr = client.get_repo(target).get_pull(pr_number)
    body = f"## 🤖 Automated PR Review\n\n{marker}\n\n{review_text}"

    # A previous attempt may have posted successfully before its checkpoint was saved.
    for comment in pr.get_issue_comments():
        if comment.body == body and comment.user.login == client.get_user().login:
            return comment.html_url

    log_action("tool", "GitHub API call", f"method=create_issue_comment repo={target} pr={pr_number}")
    return pr.create_issue_comment(body).html_url
