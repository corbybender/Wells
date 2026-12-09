"""Intent classification and conversation memory for Wells.

Two modes only:
  - ``"auto"``        — default; direct executor handles questions AND tasks.
  - ``"orchestrate"`` — full planner→coder→tester→reviewer graph for complex
                        multi-component work.

The classifier is intentionally biased toward ``"auto"``: the executor can do
everything auto can plus answer questions via tool-augmented LLM. Orchestrate is
reserved for requests where a planning pass genuinely adds value.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from wells.config import (
    _invoke_with_retry,
    get_llm_for_task,
)

Intent = Literal["auto", "orchestrate"]


# ---------------------------------------------------------------------------
# Heuristic classification — free, no model call
# ---------------------------------------------------------------------------

# Verbs that, combined with an architectural scope noun, signal orchestrate.
_ORCHESTRATE_VERBS = {
    "build", "implement", "create", "design", "architect",
    "set up", "setup", "rewrite", "develop", "scaffold",
}

# Scope nouns that represent multi-component systems.
_ORCHESTRATE_SCOPE = {
    "system", "service", "api", "framework", "platform",
    "authentication", "auth", "database", "pipeline",
    "microservice", "backend", "frontend", "oauth", "jwt",
    "workflow", "architecture",
}


# Ops/deploy verbs: these are execution tasks, not design tasks. A planning
# pass adds minutes and zero value — the direct executor handles them.
_OPS_VERBS = {
    "push", "deploy", "publish", "upload", "release", "restart", "install",
    "commit", "merge", "sync", "run", "start", "stop", "ship",
}


def _heuristic_classify(text: str) -> Intent | None:
    """Return ``"orchestrate"`` for clearly complex work, ``None`` when ambiguous.

    Everything that isn't obviously orchestrate-level returns None so the LLM
    fallback can decide — or just falls through to ``"auto"`` (the safe default).
    """
    if not text.strip():
        return "auto"

    lower = " " + text.strip().lower() + " "

    # Ops tasks route straight to the executor, even when they mention
    # architectural nouns ("push to the azure app SERVICE" is not a design
    # task). Check the first meaningful word.
    words = [w for w in text.strip().lower().split() if w not in ("please", "can", "you", "now")]
    if words and words[0] in _OPS_VERBS:
        return "auto"

    # Orchestrate: big-creation verb AND architectural scope noun.
    has_orch_verb = any(
        f" {v} " in lower or lower.lstrip().startswith(v + " ")
        for v in _ORCHESTRATE_VERBS
    )
    has_orch_scope = any(
        f" {n} " in lower or lower.rstrip().endswith(f" {n}")
        for n in _ORCHESTRATE_SCOPE
    )
    if has_orch_verb and has_orch_scope:
        return "orchestrate"

    return None  # let LLM or caller decide


# ---------------------------------------------------------------------------
# Small talk — free, no model call
# ---------------------------------------------------------------------------

# A message made of nothing but these words is social, not a request: a
# greeting, thanks, a farewell, a "test"/"ping" checking the assistant is
# alive. Nothing here is a yes/no answer or a consent word ("yes", "sure",
# "do it", "go ahead", "continue", "please" are deliberately absent): those
# answer a question the model just asked and usually MEAN "act now". Nor is
# there an imperative that takes an object, so a message composed only of
# these words cannot be read as "do something". The one deliberate trade:
# "test" on its own can mean "run the tests" — and calling it small talk
# only skips one coaching nudge (see executor), it never stops the model
# from calling a tool if that is what it decides the user meant.
_SMALL_TALK_WORDS = frozenset({
    "hi", "hello", "hey", "heya", "hiya", "howdy", "yo", "sup", "greetings",
    "good", "morning", "afternoon", "evening", "night", "day", "happy",
    "holiday", "holidays",
    "thanks", "thank", "you", "thx", "ty", "cheers", "ta", "appreciated",
    "much", "many", "lots", "lot", "a", "so",
    "ok", "okay", "k", "kk", "gotcha", "understood", "noted", "great",
    "cool", "nice", "awesome", "perfect", "sounds", "fine", "alright",
    "roger", "agreed", "brilliant", "sweet", "neat", "yay",
    "bye", "byebye", "goodbye", "later", "see", "ya", "farewell", "ciao",
    "adios",
    "test", "testing", "ping", "pong",
    "anyone", "there", "are", "is", "this", "thing", "on", "still",
    "online", "alive",
    "whats", "up", "new", "going", "happening", "how",
    "wells", "assistant", "man", "buddy", "dude", "pal", "mate", "friend",
    "bro", "guys",
    "wow", "whoa", "haha", "lol", "help", "for", "your",
})
_SMALL_TALK_MAX_WORDS = 8
_SMALL_TALK_WORD_RE = re.compile(r"[a-z0-9]+")


def is_small_talk(text: str) -> bool:
    """True when ``text`` is pure small talk: a greeting, thanks, a farewell,
    a liveness ping — a message that cannot be asking for any action.

    Strict by design: EVERY word must come from the list above, so "hi, please
    fix the bug in auth.py" is a task with a greeting on the front, and
    anything carrying content (a path, a command, a code block, a slash
    command) fails on that content. Punctuation, emoji and apostrophes
    don't count as words ("what's up?" is fine).
    """
    text = (text or "").strip()
    if not text or text.startswith("/"):
        return False
    words = _SMALL_TALK_WORD_RE.findall(text.replace("\u2019", "'").replace("'", "").lower())
    if not words or len(words) > _SMALL_TALK_MAX_WORDS:
        return False
    return all(w in _SMALL_TALK_WORDS for w in words)


# ---------------------------------------------------------------------------
# LLM-based classification — fallback for ambiguous inputs
# ---------------------------------------------------------------------------

_CLASSIFIER_SYSTEM = (
    "Reply with exactly one word: AUTO or ORCHESTRATE.\n\n"
    "AUTO — the default; handles questions, edits, deployments, running commands,\n"
    "reading files, or any task completable in a handful of steps:\n"
    "  'what does X do?', 'change the height in style.css', 'deploy to Azure',\n"
    "  'read publishing.md and push', 'fix the login bug', 'add error handling'\n\n"
    "ORCHESTRATE — only for complex multi-component work needing a planning pass:\n"
    "  'build a login system with OAuth2, JWT, and database schema'\n"
    "  'refactor the entire auth module across all files'\n"
    "  'implement a complete REST API with authentication and tests'\n\n"
    "When in doubt: AUTO. Orchestrate only when scope is clearly architectural."
)

_CLASSIFIER_CACHE: dict[str, Intent] = {}


def _llm_classify(text: str) -> Intent:
    """Classify via cheap model. Cached; defaults to ``"auto"`` on any error."""
    key = text.strip().lower()[:200]
    if key in _CLASSIFIER_CACHE:
        return _CLASSIFIER_CACHE[key]
    try:
        llm = get_llm_for_task("classification")
        resp = _invoke_with_retry(
            llm,
            [SystemMessage(content=_CLASSIFIER_SYSTEM), HumanMessage(content=text)],
        )
        answer = (resp.content or "").strip().upper()
        intent: Intent = "orchestrate" if answer.startswith("ORCHESTRATE") else "auto"
    except Exception:
        intent = "auto"  # conservative: auto can do everything
    _CLASSIFIER_CACHE[key] = intent
    return intent


def classify_intent(text: str, *, use_llm_fallback: bool = True) -> Intent:
    """Classify ``text`` as ``"auto"`` or ``"orchestrate"``.

    Heuristic handles the obvious orchestrate cases for free. Ambiguous inputs
    fall back to a cheap model call (unless ``use_llm_fallback=False``, in
    which case ambiguous → ``"auto"``).
    """
    if is_small_talk(text):
        return "auto"  # never architectural — and never worth a model call
    direct = _heuristic_classify(text)
    if direct is not None:
        return direct
    if use_llm_fallback:
        return _llm_classify(text)
    return "auto"


def clear_classifier_cache() -> None:
    _CLASSIFIER_CACHE.clear()


# ---------------------------------------------------------------------------
# Conversation memory
# ---------------------------------------------------------------------------


@dataclass
class ConversationMemory:
    """Lightweight context store: last_run_summary feeds context into auto runs.

    ``last_run_summary`` is updated after each auto or orchestrate run so that
    follow-up questions ("did it work?", "what did you change?") have context
    without re-running anything.
    """

    max_turns: int = 12
    turns: Deque[tuple[str, str]] = field(default_factory=lambda: deque(maxlen=12))
    last_run_summary: str = ""

    def __post_init__(self) -> None:
        self.turns = deque(self.turns, maxlen=self.max_turns)

    def add(self, role: str, content: str) -> None:
        self.turns.append((role, content))

    def clear(self) -> None:
        self.turns.clear()
        self.last_run_summary = ""

    def set_run_summary(self, summary: str) -> None:
        self.last_run_summary = (summary or "").strip()

    def as_messages(self, system: str) -> list:
        """Build a LangChain message list: system + run-summary + history."""
        msgs: list = [SystemMessage(content=system)]
        if self.last_run_summary:
            msgs.append(
                SystemMessage(
                    content=(
                        "Context — the most recent action in this session:\n"
                        + self.last_run_summary
                    )
                )
            )
        for role, content in self.turns:
            if role == "user":
                msgs.append(HumanMessage(content=content))
            else:
                msgs.append(AIMessage(content=content))
        return msgs
