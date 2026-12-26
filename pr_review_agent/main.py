import asyncio
import os
import sys
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import typer
from dotenv import load_dotenv
from filelock import FileLock, Timeout
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pr_review_agent.github_client import parse_pr_url
from pr_review_agent.graph import build_graph
from pr_review_agent.logging_utils import redact_secrets

app = typer.Typer()
WORKFLOW_NODES = {
    "fetch_pr", "expand_context", "analyze_single_file", "decide_next_action",
    "read_cross_ref", "security_check", "security_scan", "synthesize",
    "human_approval", "post_to_github",
}


@asynccontextmanager
async def open_thread(thread_id: str):
    load_dotenv()
    database_url = os.getenv("DATABASE_URL", "sqlite:///reviews.db")
    prefix = "sqlite:///"
    if not database_url.startswith(prefix) or database_url == prefix:
        raise ValueError("DATABASE_URL must be a SQLite file URL such as sqlite:///reviews.db.")
    database = Path(database_url[len(prefix):]).expanduser().resolve()
    database.parent.mkdir(parents=True, exist_ok=True)

    # Serialize commands for the same database and thread across CLI processes.
    lock_dir = database.with_name(f"{database.name}.locks")
    lock_dir.mkdir(exist_ok=True)
    digest = sha256(thread_id.encode()).hexdigest()
    with FileLock(lock_dir / f"{digest}.lock", timeout=0):
        async with AsyncSqliteSaver.from_conn_string(str(database)) as checkpointer:
            config = {"configurable": {"thread_id": thread_id}}
            yield build_graph(checkpointer), config


async def stream_run(graph, config, graph_input):
    async for event in graph.astream_events(
        graph_input, config=config, version="v2", durability="sync",
    ):
        name = event["name"]
        if event["event"] == "on_chain_start" and name in WORKFLOW_NODES:
            typer.echo(f"▶ {name}")
    return await graph.aget_state(config)


def print_status(snapshot, thread_id: str):
    if snapshot.values.get("comment_url"):
        typer.echo(f"Posted to GitHub: {snapshot.values['comment_url']}")
    elif snapshot.next == ("human_approval",) and any(task.interrupts for task in snapshot.tasks):
        typer.echo(snapshot.values["final_review"])
        typer.echo(f"Awaiting approval. Run: pr-review approve {thread_id}")
    elif snapshot.next == ("post_to_github",):
        typer.echo(f"Approved. Retry posting with: pr-review approve {thread_id}")
    else:
        typer.echo("Review in progress.")


async def start_review(pr_url: str, thread_id: str, focus: str):
    async with open_thread(thread_id) as (graph, config):
        snapshot = await graph.aget_state(config)
        if snapshot.values:
            target = parse_pr_url(pr_url)
            if parse_pr_url(snapshot.values["pr_url"]) != target:
                raise ValueError("This thread belongs to a different PR.")
            if snapshot.values.get("comment_url") or any(task.interrupts for task in snapshot.tasks):
                print_status(snapshot, thread_id)
                return
            if snapshot.next == ("post_to_github",):
                print_status(snapshot, thread_id)
                return
            graph_input = None
        else:
            graph_input = {"pr_url": pr_url, "question": focus}
        snapshot = await stream_run(graph, config, graph_input)
        print_status(snapshot, thread_id)


async def approve_review(thread_id: str, edit: str | None):
    async with open_thread(thread_id) as (graph, config):
        snapshot = await graph.aget_state(config)
        if snapshot.values.get("comment_url"):
            print_status(snapshot, thread_id)
            return
        if snapshot.next == ("human_approval",) and any(task.interrupts for task in snapshot.tasks):
            decision = {"approved": True}
            if edit is not None:
                decision["review"] = edit
            graph_input = Command(resume=decision)
        elif snapshot.next == ("post_to_github",) and snapshot.values.get("approved"):
            if edit is not None:
                raise ValueError("The review is already approved. Retry without --edit.")
            graph_input = None
        else:
            raise ValueError("This thread has no draft awaiting approval.")
        snapshot = await stream_run(graph, config, graph_input)
        print_status(snapshot, thread_id)


async def show_status(thread_id: str):
    async with open_thread(thread_id) as (graph, config):
        snapshot = await graph.aget_state(config)
        if not snapshot.values:
            raise ValueError("No review found for this thread.")
        typer.echo(f"Thread: {thread_id}")
        typer.echo(f"PR: {snapshot.values['pr_url']}")
        typer.echo(f"Pending nodes: {', '.join(snapshot.next) or 'none'}")
        typer.echo(f"Files reviewed: {len(snapshot.values.get('file_reviews', []))}")
        typer.echo(f"Routing iterations: {snapshot.values.get('iteration', 0)}")
        print_status(snapshot, thread_id)


def run_command(coroutine):
    try:
        asyncio.run(coroutine)
    except Timeout:
        typer.echo("Another command is running for this review thread.", err=True)
        raise typer.Exit(1) from None
    except Exception as error:
        typer.echo(redact_secrets(f"{type(error).__name__}: {error}"), err=True)
        raise typer.Exit(1) from None


@app.callback(invoke_without_command=True)
def cli(
    context: typer.Context,
    pr_url: Annotated[str | None, typer.Option(help="PR URL for the original runner syntax.")] = None,
    question: Annotated[str, typer.Option(help="Review focus for the original runner syntax.")] = "",
):
    if context.invoked_subcommand is None:
        url = pr_url or os.getenv("PR_URL")
        if url:
            review(url, None, question)
        else:
            typer.echo(context.get_help())


@app.command()
def review(
    pr_url: Annotated[str, typer.Argument(help="GitHub pull request URL.")],
    thread_id: Annotated[str | None, typer.Option("--thread", "--thread-id")] = None,
    focus: Annotated[str, typer.Option(help="Optional review focus.")] = "",
):
    """Start or inspect a review thread and show its draft."""
    try:
        _, number = parse_pr_url(pr_url)
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="pr_url") from error
    thread_id = thread_id or f"pr-{number}-{uuid4().hex[:12]}"
    typer.echo(f"Thread: {thread_id}")
    run_command(start_review(pr_url, thread_id, focus))


@app.command()
def approve(
    thread_id: Annotated[str, typer.Argument(help="Thread ID shown by review.")],
    edit: Annotated[str | None, typer.Option(help="Replace the draft with this Markdown.")] = None,
):
    """Approve a draft and post it to GitHub."""
    if edit is not None and not edit.strip():
        raise typer.BadParameter("The edited review must contain text.", param_hint="--edit")
    run_command(approve_review(thread_id, edit))


@app.command()
def status(thread_id: Annotated[str, typer.Argument(help="Thread ID shown by review.")]):
    """Show the saved state of a review."""
    run_command(show_status(thread_id))


if __name__ == "__main__":
    app()
