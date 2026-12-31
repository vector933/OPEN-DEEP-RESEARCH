"""
Planner Agent Implementation
=============================
This module implements the Planner Agent that breaks down complex queries
into three actionable research sub-tasks.

Includes an OutputFixingParser-style wrapper for automatic JSON/Pydantic
repair if the LLM produces malformed output on the first attempt.
"""

import logging
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import PydanticOutputParser
from models import ResearchPlan
from .prompts import PLANNER_SYSTEM_PROMPT, PLANNER_HUMAN_TEMPLATE

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Inline OutputFixingParser (compatible with LangChain ≥0.1 / ≥1.x)
# ---------------------------------------------------------------------------
_FIX_PROMPT = """\
The following JSON output was produced by a language model but it failed \
Pydantic validation with this error:

{error}

Original (bad) output:
{completion}

Please return ONLY a corrected JSON object that satisfies the schema. \
Do NOT include any explanation, markdown fences, or extra text."""


class _OutputFixingParser:
    """
    A lightweight drop-in replacement for LangChain's OutputFixingParser.

    On a parse failure it re-prompts *llm* with the original (bad) output and
    the validation error, then retries parsing once more before re-raising.

    Args:
        parser: A ``PydanticOutputParser`` (or any parser with a ``parse``
                method that raises on bad input).
        llm: The language model used both for the initial chain and for repair.
    """

    def __init__(self, parser: PydanticOutputParser, llm):
        self._parser = parser
        self._llm = llm

    def parse(self, text: str):
        try:
            return self._parser.parse(text)
        except Exception as first_err:
            logger.warning(
                "[OutputFix] First parse failed (%s) — requesting LLM to repair output.",
                first_err,
            )
            fix_prompt = _FIX_PROMPT.format(error=first_err, completion=text)
            repaired_msg = self._llm.invoke(fix_prompt)
            repaired_text = (
                repaired_msg.content
                if hasattr(repaired_msg, "content")
                else str(repaired_msg)
            )
            logger.info("[OutputFix] Attempting to parse repaired output.")
            return self._parser.parse(repaired_text)  # raises if still broken


class PlannerAgent:
    """Agent responsible for breaking down research queries into sub-tasks.

    Uses a lightweight ``_OutputFixingParser`` as a safety net: if the primary
    ``PydanticOutputParser`` raises a validation error (e.g. fewer than 3
    sub-tasks, malformed JSON), the LLM is automatically re-prompted with the
    error details and asked to produce a corrected output matching the
    ``ResearchPlan`` schema.
    """

    def __init__(self, llm):
        """
        Initialize the Planner Agent.

        Args:
            llm: Language model instance (e.g., ChatGroq).
                 This same LLM is also used by _OutputFixingParser for repairs.
        """
        self.llm = llm

        # Primary parser - enforces ResearchPlan schema (min_length=3)
        self._base_parser = PydanticOutputParser(pydantic_object=ResearchPlan)

        # Wraps the base parser: catches parse errors and re-prompts the LLM
        # with the error message so it can self-correct the output.
        self._fixing_parser = _OutputFixingParser(
            parser=self._base_parser,
            llm=self.llm,
        )

        # Create the prompt template
        self.prompt = ChatPromptTemplate.from_messages([
            ("system", PLANNER_SYSTEM_PROMPT),
            ("human", PLANNER_HUMAN_TEMPLATE)
        ])

        # LLM-only chain; parsing is delegated to _fixing_parser so that
        # repair logic can intercept failures before they propagate.
        self._llm_chain = self.prompt | self.llm

    def plan(self, user_query: str, conversation_context: str = "") -> ResearchPlan:
        """
        Break down a user query into 3 research sub-tasks.

        Args:
            user_query: The original research question from the user.
            conversation_context: Previous conversation history for context.

        Returns:
            ResearchPlan: Contains exactly 3 sub-tasks with questions and
            expected formats.  If the LLM's first response is invalid, the
            fixing parser will automatically request a corrected version.
        """
        format_instructions = self._base_parser.get_format_instructions()

        # Add context header if conversation history exists
        context_section = ""
        if conversation_context:
            context_section = f"Conversation History:\n{conversation_context}\n---\n"

        logger.info("[Planner] Generating research plan for query: %s", user_query[:80])

        raw_response = self._llm_chain.invoke({
            "user_query": user_query,
            "conversation_context": context_section,
            "format_instructions": format_instructions,
        })

        # Extract text content from the LLM message object
        raw_text = (
            raw_response.content
            if hasattr(raw_response, "content")
            else str(raw_response)
        )

        result = self._fixing_parser.parse(raw_text)

        logger.info(
            "[Planner] Research plan created with %d sub-tasks.",
            len(result.sub_tasks),
        )
        return result


