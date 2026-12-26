from hashlib import sha256

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from pr_review_agent.github_client import post_review_comment
from pr_review_agent.logging_utils import log_action
from pr_review_agent.nodes import (
    analyze_single_file,
    decide_next_action,
    expand_context,
    fan_out_files,
    fetch_pr,
    read_cross_ref,
    synthesize,
)
from pr_review_agent.security import security_subgraph
from pr_review_agent.state import PRState


def route_files(state: PRState):
    return fan_out_files(state) or "synthesize"


def route_decision(state: PRState) -> str:
    decision = state.get("next_action", "synthesize")
    log_action("decide_next_action", f"route_decision -> {decision}")
    return decision


def human_approval(state: PRState) -> dict:
    decision = interrupt({
        "draft_review": state["final_review"],
        "security_findings": state.get("security_findings", []),
    })
    if not isinstance(decision, dict) or decision.get("approved") is not True:
        raise ValueError("Explicit approval is required to post a review.")

    review = decision.get("review", state["final_review"])
    if not isinstance(review, str) or not review.strip():
        raise ValueError("The approved review must contain text.")
    return {"approved": True, "final_review": review}


def post_to_github(state: PRState, config: RunnableConfig) -> dict:
    if state.get("approved") is not True:
        raise ValueError("Explicit approval is required to post a review.")

    thread_id = config["configurable"]["thread_id"]
    digest = sha256(thread_id.encode()).hexdigest()
    url = post_review_comment(
        state["pr_url"],
        state["final_review"],
        marker=f"<!-- pr-review-agent:{digest} -->",
    )
    log_action("post_to_github", "posted", f"url={url}")
    return {"comment_url": url, "observations": [f"Posted PR review to GitHub: {url}"]}


def build_graph(checkpointer=None):
    builder = StateGraph(PRState)
    builder.add_node("fetch_pr", fetch_pr)
    builder.add_node("expand_context", expand_context)
    builder.add_node("analyze_single_file", analyze_single_file)
    builder.add_node("decide_next_action", decide_next_action)
    builder.add_node("read_cross_ref", read_cross_ref)
    builder.add_node("security_check", security_subgraph)
    builder.add_node("synthesize", synthesize)

    builder.add_edge(START, "fetch_pr")
    builder.add_edge("fetch_pr", "expand_context")
    builder.add_conditional_edges("expand_context", route_files, ["analyze_single_file", "synthesize"])
    builder.add_edge("analyze_single_file", "decide_next_action")
    builder.add_conditional_edges("decide_next_action", route_decision, {
        "read_more": "read_cross_ref",
        "security_check": "security_check",
        "synthesize": "synthesize",
    })
    builder.add_edge("read_cross_ref", "decide_next_action")
    builder.add_edge("security_check", "decide_next_action")

    if checkpointer is None:
        builder.add_edge("synthesize", END)
    else:
        builder.add_node("human_approval", human_approval)
        builder.add_node("post_to_github", post_to_github)
        builder.add_edge("synthesize", "human_approval")
        builder.add_edge("human_approval", "post_to_github")
        builder.add_edge("post_to_github", END)

    return builder.compile(checkpointer=checkpointer)


# The original Python entry point remains available for draft-only reviews.
graph = build_graph()
