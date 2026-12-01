"""Task interface passed by the runtime to a method.

Lifecycle:
1. construction sets up a dedicated workspace (sources copied to
   ``workspace/inputs``) and creates a fresh simulator before the case
   clock starts;
2. the runtime logs ``TASK_STARTED``;
3. the method uses get / workspace / ask_user / submit;
4. the runtime derives one terminal outcome from the recorded task state and
   logs it.

The case provenance, user profile and checklist are never exposed: the
profile goes only into the simulator session, and none enters the workspace.
"""

from __future__ import annotations

import json
import shutil
import threading
from copy import deepcopy
from pathlib import Path

from llm_client.llm_client import LLMClient
from runtime.events import EventLogger
from runtime.errors import SimulatorFailure
from simulator.simulator import UserSimulator


class Task:
    def __init__(
        self,
        case_dir: str | Path,
        workspace_dir: str | Path,
        log_dir: str | Path,
        event_logger: EventLogger,
        simulator_client: LLMClient,
        simulator_max_attempts: int = 3,
    ):
        case_dir = Path(case_dir)
        self._workspace = Path(workspace_dir).resolve()
        self._log_dir = Path(log_dir).resolve()
        self._events = event_logger
        self._lock = threading.Lock()
        self._timed_out = False
        self._action_counter = 0

        self._task_data: dict = json.loads(
            (case_dir / "task.json").read_text(encoding="utf-8")
        )

        input_dir = self._workspace / "inputs"
        input_dir.mkdir(parents=True, exist_ok=True)
        (self._workspace / "outputs").mkdir(parents=True, exist_ok=True)
        for st in self._task_data["source_tables"]:
            source_path = case_dir / st["filename"]
            filename_path = input_dir / st["filename"]
            shutil.copy2(source_path, filename_path)

        self._submission: Path | None = None
        self._instruction = (case_dir / "user_instruction.md").read_text(
            encoding="utf-8"
        )
        self._simulator = UserSimulator(
            simulator_client,
            {
                "instruction": self._instruction,
                "source_tables": [
                    {
                        "table_id": st["table_id"],
                        "filename": st["filename"],
                        "csv_path": case_dir / st["filename"],
                    }
                    for st in self._task_data["source_tables"]
                ],
                "target_schemas": self._task_data["target_schemas"],
                "user_profile": (case_dir / "user_profile.md").read_text(
                    encoding="utf-8"
                ),
            },
            max_attempts=simulator_max_attempts,
        )

    # ---- lifecycle -----------------------------------------------------

    def _start(self) -> None:
        self._events.log(
            "TASK_STARTED",
            {
                "task_id": self._task_data["task_id"],
            },
        )

    def _stop_due_to_timeout(self) -> bool:
        """Mark the task timed out. Return True if it has no submission."""

        with self._lock:
            self._timed_out = True
            return self._submission is None

    def _finalize(
        self, error: str | None = None, *, abort_reason: str = "UNEXPECTED_ERROR",
    ) -> tuple[str, Path | None]:
        """Derive and record the task's terminal outcome."""

        if error is not None:
            outcome = "abort"
            self._events.log(
                "TASK_ABORT", {"reason": abort_reason, "error": error}
            )
        elif self._submission is None or not self._submission.is_file():
            outcome = "abort"
            self._events.log("TASK_ABORT", {"reason": "NO_PIPELINE"})
        else:
            outcome = "completed"
            self._events.log(
                "TASK_COMPLETED",
                {
                    "task_id": self._task_data["task_id"],
                    "final_pipeline_path": str(self._submission),
                },
            )
        return outcome, self._submission

    # ---- task information ----------------------------------------------

    def get(self) -> dict:
        return {
            "task_id": self._task_data["task_id"],
            "source_tables": deepcopy(self._task_data["source_tables"]),
            "target_schemas": deepcopy(self._task_data["target_schemas"]),
            "instruction": self._instruction,
            "user_available": self._simulator is not None,
        }

    def workspace(self) -> Path:
        return self._workspace

    def log_dir(self) -> Path:
        """Dedicated method-log directory, sibling of the workspace."""

        return self._log_dir

    # ---- method action audit -----------------------------------------

    def action_started(self, action: str, *, executable: bool = True, **detail) -> str:
        """Record the start of a method-side action in the event log."""
        if not isinstance(action, str) or not action:
            raise ValueError("action must be a non-empty string")
        with self._lock:
            self._action_counter += 1
            action_id = f"action-{self._action_counter:06d}"
        self._events.log("METHOD_ACTION_STARTED", {
            "action_id": action_id, "action": action, "executable": executable, **detail,
        })
        return action_id

    def action_finished(self, action_id: str, *, action: str | None = None, **detail) -> None:
        payload = {"action_id": action_id, **detail}
        if action is not None:
            payload["action"] = action
        self._events.log("METHOD_ACTION_FINISHED", payload)

    # ---- user channel ----------------------------------------------------

    def ask_user(
        self,
        question: str,
        options: list[str] | None = None,
    ) -> dict:
        """Ask the user and return the answer."""

        options = list(options or [])
        with self._lock:
            if self._timed_out:
                raise RuntimeError("task timed out")
        if self._simulator is None:
            raise RuntimeError("This task has no user to ask.")
        self._events.log(
            "USER_QUESTION_ASKED",
            {"question": question, "options": options},
        )
        try:
            simulator_answer = self._simulator.ask(question, options)
        except Exception as exc:
            raise SimulatorFailure(f"{type(exc).__name__}: {exc}") from exc
        selected_option = (
            options[simulator_answer["option_index"]]
            if simulator_answer["option_index"] is not None
            else None
        )
        answer = {
            "option_index": simulator_answer["option_index"],
            "text": simulator_answer["text"],
            "selected_option": selected_option,
        }
        self._events.log("USER_ANSWER_RECEIVED", {"answer": answer})
        return answer

    # ---- submission ------------------------------------------------------

    def submit(self, pipeline_path: str | Path) -> None:
        """Submit the final pipeline."""

        path = Path(pipeline_path)
        if not path.is_absolute():
            path = self._workspace / path
        with self._lock:
            if self._timed_out:
                raise RuntimeError("task timed out")
            self._submission = path
