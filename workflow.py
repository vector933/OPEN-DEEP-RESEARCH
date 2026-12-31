"""
LangGraph Workflow for Multi-Agent Research System
===================================================
Implements a state graph workflow that coordinates the planner, searcher,
and writer agents with:

  * Node-level automatic retries (max 2 attempts, exponential back-off).
  * Conditional edges that route to END immediately if any node sets an error,
    preventing wasted downstream API calls.
  * Clean exception propagation so Flask can return informative 500 responses.
"""

import time
import logging
from typing import TypedDict, List, Dict, Optional, Literal

from langgraph.graph import StateGraph, END
from models import ResearchPlan, SubTask
from planner_agent.agent import PlannerAgent
from searcher_agent.academic_agent import AcademicSearcherAgent
from writer_agent.agent import WriterAgent

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Retry configuration
# ---------------------------------------------------------------------------
_MAX_RETRIES = 2          # total extra attempts after the first failure
_BASE_BACKOFF_SEC = 1.0   # initial sleep between retries (doubles each time)


# ---------------------------------------------------------------------------
# Shared state definition
# ---------------------------------------------------------------------------

class ResearchState(TypedDict):
    """State that flows through the research workflow."""
    query: str
    conversation_history: List[Dict[str, str]]
    research_plan: Optional[ResearchPlan]
    current_task_index: int
    findings: List[Dict]
    papers: List[Dict]
    final_report: str
    error: Optional[str]


# ---------------------------------------------------------------------------
# Helper: generic retry wrapper
# ---------------------------------------------------------------------------

def _with_retries(fn, node_name: str):
    """
    Execute *fn()* up to (_MAX_RETRIES + 1) times.

    Re-raises only after all attempts are exhausted.  Sleeps with exponential
    back-off between attempts to handle transient rate-limits or timeouts.

    Args:
        fn: Zero-argument callable to execute.
        node_name: Human-readable label used in log messages.

    Returns:
        Return value of *fn* on success.

    Raises:
        Exception: The last exception raised by *fn* after all retries fail.
    """
    last_exc: Exception | None = None
    backoff = _BASE_BACKOFF_SEC

    for attempt in range(1, _MAX_RETRIES + 2):  # e.g. attempts 1, 2, 3
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt <= _MAX_RETRIES:
                logger.warning(
                    "[%s] Attempt %d/%d failed: %s — retrying in %.1fs …",
                    node_name, attempt, _MAX_RETRIES + 1, exc, backoff
                )
                time.sleep(backoff)
                backoff *= 2  # exponential back-off
            else:
                logger.error(
                    "[%s] All %d attempt(s) failed. Last error: %s",
                    node_name, _MAX_RETRIES + 1, exc
                )

    raise last_exc  # propagate to caller after exhausting retries


# ---------------------------------------------------------------------------
# Conditional edge routing functions
# ---------------------------------------------------------------------------

def _should_continue_after_planner(
    state: ResearchState,
) -> Literal["searcher", "__end__"]:
    """Route to searcher if planning succeeded, otherwise terminate early."""
    if state.get("error"):
        logger.error("[Router] Error detected after planner — stopping workflow.")
        return END
    return "searcher"


def _should_continue_after_searcher(
    state: ResearchState,
) -> Literal["writer", "__end__"]:
    """Route to writer if searching succeeded, otherwise terminate early."""
    if state.get("error"):
        logger.error("[Router] Error detected after searcher — stopping workflow.")
        return END
    return "writer"


# ---------------------------------------------------------------------------
# Main workflow class
# ---------------------------------------------------------------------------

class ResearchWorkflow:
    """LangGraph workflow for coordinating research agents."""

    def __init__(self, llm):
        """
        Initialize the workflow with agents.

        Args:
            llm: Language model instance
        """
        self.planner = PlannerAgent(llm)
        self.searcher = AcademicSearcherAgent(llm)
        self.writer = WriterAgent(llm)
        self.workflow = self._build_workflow()

    def _build_workflow(self) -> StateGraph:
        """Build the LangGraph state graph with conditional edges."""
        workflow = StateGraph(ResearchState)

        # --- Nodes ---
        workflow.add_node("planner", self._planner_node)
        workflow.add_node("searcher", self._searcher_node)
        workflow.add_node("writer", self._writer_node)

        # --- Entry point ---
        workflow.set_entry_point("planner")

        # --- Conditional edges for early stopping on error ---
        workflow.add_conditional_edges(
            "planner",
            _should_continue_after_planner,
            {"searcher": "searcher", END: END},
        )
        workflow.add_conditional_edges(
            "searcher",
            _should_continue_after_searcher,
            {"writer": "writer", END: END},
        )
        workflow.add_edge("writer", END)

        return workflow.compile()

    # -----------------------------------------------------------------------
    # Node implementations
    # -----------------------------------------------------------------------

    def _planner_node(self, state: ResearchState) -> ResearchState:
        """
        Planner node: Creates research plan with conversation context.

        Retries up to _MAX_RETRIES times on transient failures.
        Populates state["error"] only when all attempts are exhausted.

        Args:
            state: Current workflow state

        Returns:
            Updated state with research_plan, or error set.
        """
        def _run():
            conversation_context = self._format_conversation_history(
                state.get("conversation_history", [])
            )
            return self.planner.plan(
                state["query"],
                conversation_context=conversation_context,
            )

        try:
            research_plan = _with_retries(_run, node_name="Planner")
            state["research_plan"] = research_plan
            state["current_task_index"] = 0
            state["findings"] = []
            state["papers"] = []
        except Exception as exc:
            state["error"] = f"Planner failed after {_MAX_RETRIES + 1} attempt(s): {exc}"
            logger.error("[Planner] %s", state["error"])

        return state

    def _searcher_node(self, state: ResearchState) -> ResearchState:
        """
        Searcher node: Searches academic papers for each sub-task.

        Each sub-task search is individually retried on transient failures.
        Populates state["error"] only when all retry attempts for a sub-task
        are exhausted.

        Args:
            state: Current workflow state

        Returns:
            Updated state with findings and papers, or error set.
        """
        try:
            research_plan: ResearchPlan = state["research_plan"]
            all_papers: List[Dict] = []

            for sub_task in research_plan.sub_tasks:
                def _run(st=sub_task):  # default-arg capture to avoid closure issues
                    return self.searcher.search_and_synthesize(st)

                summary, papers = _with_retries(_run, node_name="Searcher")
                sub_task.summary_of_sources = summary
                all_papers.extend(papers)

                state["findings"].append({
                    "question": sub_task.sub_question,
                    "summary": summary,
                    "paper_count": len(papers),
                })

            state["papers"] = all_papers

        except Exception as exc:
            state["error"] = f"Searcher failed after {_MAX_RETRIES + 1} attempt(s): {exc}"
            logger.error("[Searcher] %s", state["error"])

        return state

    def _writer_node(self, state: ResearchState) -> ResearchState:
        """
        Writer node: Creates final report with citations.

        Retries up to _MAX_RETRIES times on transient failures.
        Populates state["error"] only when all attempts are exhausted.

        Args:
            state: Current workflow state

        Returns:
            Updated state with final_report, or error set.
        """
        def _run():
            return self.writer.write_report(state["query"], state["research_plan"])

        try:
            report = _with_retries(_run, node_name="Writer")

            # Append references section
            if state.get("papers"):
                report += "\n\n## References\n\n"
                unique_papers = self._deduplicate_papers(state["papers"])
                for i, paper in enumerate(unique_papers, 1):
                    citation = self.searcher.format_citation(paper)
                    report += f"{i}. {citation}\n\n"

            state["final_report"] = report

        except Exception as exc:
            state["error"] = f"Writer failed after {_MAX_RETRIES + 1} attempt(s): {exc}"
            logger.error("[Writer] %s", state["error"])

        return state

    # -----------------------------------------------------------------------
    # Utility helpers
    # -----------------------------------------------------------------------

    def _format_conversation_history(self, history: List[Dict[str, str]]) -> str:
        """
        Format conversation history for agent context.

        Args:
            history: List of previous query/report pairs

        Returns:
            Formatted conversation context string
        """
        if not history:
            return ""

        context = "Previous conversation:\n\n"
        for i, msg in enumerate(history[-3:], 1):  # Last 3 exchanges
            context += f"Q{i}: {msg['query']}\n"
            report_preview = (
                msg["report"][:200] + "..."
                if len(msg["report"]) > 200
                else msg["report"]
            )
            context += f"A{i}: {report_preview}\n\n"

        return context

    def _deduplicate_papers(self, papers: List[Dict]) -> List[Dict]:
        """
        Remove duplicate papers based on title.

        Args:
            papers: List of paper dictionaries

        Returns:
            List of unique papers
        """
        unique_papers: List[Dict] = []
        seen_titles: set = set()

        for paper in papers:
            title = paper.get("title", "")
            if title and title not in seen_titles:
                unique_papers.append(paper)
                seen_titles.add(title)

        return unique_papers

    def run(
        self,
        query: str,
        conversation_history: List[Dict[str, str]] = None,
    ) -> tuple[str, List[Dict]]:
        """
        Execute the research workflow.

        Any node-level failure that survives all retries is captured in
        state["error"] and then re-raised here so Flask can return an
        informative HTTP 500 response.

        Args:
            query: User's research question
            conversation_history: Previous conversation messages

        Returns:
            Tuple of (final_report, papers_list)

        Raises:
            RuntimeError: With a descriptive message when any stage fails.
        """
        initial_state: ResearchState = {
            "query": query,
            "conversation_history": conversation_history or [],
            "research_plan": None,
            "current_task_index": 0,
            "findings": [],
            "papers": [],
            "final_report": "",
            "error": None,
        }

        logger.info("[Workflow] Starting research for query: %s", query[:80])
        final_state = self.workflow.invoke(initial_state)

        # Surface any recorded error as a structured exception
        if final_state.get("error"):
            error_msg = final_state["error"]
            logger.error("[Workflow] Workflow terminated with error: %s", error_msg)
            raise RuntimeError(error_msg)

        logger.info(
            "[Workflow] Completed. Papers found: %d", len(final_state["papers"])
        )
        return final_state["final_report"], final_state["papers"]



