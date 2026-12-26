import json
from langchain_core.messages import HumanMessage
from langgraph.graph import StateGraph, START, END
from typing import TypedDict
from pr_review_agent.llm import model

SECURITY_CHECKS = [
    "SQL injection", "XSS / template injection",
    "Broken authentication", "Insecure direct object reference",
    "Sensitive data in logs or cookies", "Missing authorization checks",
]


class SecurityState(TypedDict, total=False):
    diff_by_file: dict[str, str]
    security_findings: list[dict]


def security_scan(state: SecurityState) -> dict:
    findings = []
    for filename, diff in state.get("diff_by_file", {}).items():
        response = model.invoke([HumanMessage(content="""\
Security review of this diff.

File: {filename}
{diff}

Check for: {checks}

Return JSON: [{{"issue":"...","severity":"HIGH|MEDIUM|LOW","line_hint":"..."}}]
Return [] if none.
""".format(filename=filename, diff=diff[:4000], checks=", ".join(SECURITY_CHECKS)))])
        try:
            parsed = json.loads(response.content)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(parsed, list):
            continue
        for finding in parsed:
            if (
                isinstance(finding, dict)
                and isinstance(finding.get("issue"), str)
                and finding.get("severity") in ("HIGH", "MEDIUM", "LOW")
            ):
                findings.append({**finding, "file": filename})

    return {
        "security_findings": findings,
    }


sec_builder = StateGraph(SecurityState)
sec_builder.add_node("security_scan", security_scan)
sec_builder.add_edge(START, "security_scan")
sec_builder.add_edge("security_scan", END)
security_subgraph = sec_builder.compile()
