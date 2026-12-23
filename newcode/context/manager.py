from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from newcode.session import ChatSession
from newcode.trace import Turn, emit
from newcode.trace.recorder import ignore_read_errors, take_observer

from .artifacts import ArtifactStore
from .estimator import TokenEstimator
from .history import AUTO_THRESHOLD, compact_history, select_recent_start
from .prevention import externalize_tool_results


class ContextManager:
    def __init__(self, session: ChatSession, workspace_root: Path, sensitive_values: tuple[str, ...] = (), *, artifact_session_id: str = "context-session") -> None:
        self.session = session
        self.estimator = TokenEstimator()
        self.artifacts = ArtifactStore(workspace_root, artifact_session_id, sensitive_values)
        self.consecutive_failures = 0
        self.circuit_open = False

    def _externalize(self, trace: Turn | None, *, manual: bool) -> None:
        if trace is not None:
            emit(trace, "context.begin", lambda: {"version": self.session.context_version}, manual=manual)
        result = externalize_tool_results(self.session, self.artifacts)
        if trace is not None:
            emit(trace, "artifact.externalized", lambda: {
                "count": result.externalized, "failures": len(result.diagnostics),
                "version": self.session.context_version,
            })

    def _finish_context(self, trace: Turn | None, state: str) -> None:
        if trace is not None:
            if state in ("replaced", "failed"):
                emit(trace, "history.compacted", lambda: {"version": self.session.context_version},
                     replaced=state == "replaced")
            emit(trace, "context.end", lambda: {"version": self.session.context_version}, state=state)

    def prepare(self, generator: Callable[[str], str] | None = None, *, trace: Turn | None = None) -> bool:
        with ignore_read_errors:
            trace = trace or take_observer(self, generator)
        try:
            self._externalize(trace, manual=False)
            return self._prepare(generator, trace)
        except BaseException:
            self._finish_context(trace, "exception")
            raise

    def _prepare(self, generator: Callable[[str], str] | None, trace: Turn | None) -> bool:
        self.estimator.invalidate_for_version(self.session.context_version)
        estimated = self.estimator.estimate(self.session.messages, self.session.context_version)
        if generator is None or self.circuit_open or estimated < AUTO_THRESHOLD:
            self._finish_context(trace, "unchanged")
            return False
        success = compact_history(self.session, generator)
        self._finish_context(trace, "replaced" if success else "failed")
        if success:
            self.consecutive_failures = 0
            self.circuit_open = False
            self.estimator.invalidate_for_version(self.session.context_version)
            return True
        self.consecutive_failures += 1
        self.circuit_open = self.consecutive_failures >= 3
        return False

    def retry_manual(self, generator: Callable[[str], str]) -> bool:
        success = compact_history(self.session, generator)
        if success:
            self.consecutive_failures = 0
            self.circuit_open = False
        else:
            self.consecutive_failures += 1
            self.circuit_open = self.consecutive_failures >= 3
        return success

    def manual_compact(self, generator: Callable[[str], str], *, trace: Turn | None = None) -> str:
        try:
            self._externalize(trace, manual=True)
            self.estimator.invalidate_for_version(self.session.context_version)
            if select_recent_start(self.session.messages) <= 0:
                self._finish_context(trace, "unchanged")
                return "no_history"
            success = self.retry_manual(generator)
            self._finish_context(trace, "replaced" if success else "failed")
            return "compacted" if success else "failed"
        except BaseException:
            self._finish_context(trace, "exception")
            raise

    def cleanup(self) -> bool:
        try:
            self.artifacts.cleanup_current()
            return True
        except (OSError, ValueError):
            return False

    def record_usage(self, usage: Any) -> bool:
        prompt_tokens = getattr(usage, "prompt_tokens", None)
        if isinstance(usage, dict):
            prompt_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
        return self.estimator.record_usage(prompt_tokens, self.session.context_version)
