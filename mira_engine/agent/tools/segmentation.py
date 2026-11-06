"""Hand a segmentation plan to the UI wizard instead of submitting it blind."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from mira_engine.agent.tools.base import Tool
from mira_engine.bus.events import OutboundMessage


class OpenSegmentationWizardTool(Tool):
    """Open the interactive segmentation wizard with the agent's draft options.

    The wizard is the confirmation surface: the user sees the data inventory,
    can change any TotalSegmentator option, previews the plan, and starts the
    run. The agent must not also call ``submit_batch`` for the same batch.
    """

    def __init__(
        self,
        send_callback: Callable[[OutboundMessage], Awaitable[None]] | None = None,
    ) -> None:
        self._send_callback = send_callback
        self._channel = ""
        self._chat_id = ""

    def set_context(self, channel: str, chat_id: str) -> None:
        """Bind the tool to the turn's channel, the way ``message`` does."""
        self._channel = channel
        self._chat_id = chat_id

    @property
    def channel(self) -> str:
        """The channel of the current turn; empty until ``set_context`` runs."""
        return self._channel

    @property
    def name(self) -> str:
        return "open_segmentation_wizard"

    @property
    def description(self) -> str:
        return (
            "Open MIRA's interactive segmentation wizard with a prefilled input and "
            "options. Call this after plan_batch instead of submit_batch when the user "
            "is in the desktop UI: they review/edit the parameters, re-preview the plan, "
            "and start the run there. The tool returns immediately — STOP the turn and "
            "do not call submit_batch afterwards."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "description": "The input path the wizard should inventory.",
                },
                "project_dir": {
                    "type": "string",
                    "description": "Optional MIRA project directory; inferred from input when omitted.",
                },
                "experiment": {
                    "type": "string",
                    "description": "Optional experiment name for the output directory.",
                },
                "options": {
                    "type": "object",
                    "description": (
                        "The same options plan_batch accepts (task, speed, device, "
                        "roi_subset, statistics, ...). They only prefill the form."
                    ),
                },
                "max_parallel": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional number of subjects to run in parallel.",
                },
                "plan": {
                    "type": "object",
                    "description": "Optional plan_batch result to show in the wizard.",
                },
                "locale": {
                    "type": "string",
                    "enum": ["zh", "en"],
                    "description": (
                        "The language the user is writing in. The wizard explains "
                        "tasks and regions in this language (parameter names stay English)."
                    ),
                },
            },
            "required": ["input"],
        }

    async def execute(
        self,
        input: str,
        project_dir: str | None = None,
        experiment: str | None = None,
        options: dict[str, Any] | None = None,
        max_parallel: int | None = None,
        plan: dict[str, Any] | None = None,
        locale: str | None = None,
        **kwargs: Any,
    ) -> str:
        if not self._send_callback:
            return "Error: the UI channel is not connected."
        if not self._chat_id:
            return "Error: no active chat session to open the wizard in."
        if self._channel != "ui":
            return (
                "Error: the segmentation wizard is only available in the MIRA UI. "
                "Show the plan in chat and ask the user to confirm instead."
            )
        payload: dict[str, Any] = {"input": str(input or "").strip()}
        if project_dir:
            payload["project_dir"] = str(project_dir)
        if experiment:
            payload["experiment"] = str(experiment)
        if isinstance(options, dict) and options:
            payload["options"] = options
        if isinstance(max_parallel, int) and max_parallel > 0:
            payload["max_parallel"] = max_parallel
        if isinstance(plan, dict) and plan:
            payload["plan"] = plan
        if locale in ("zh", "en"):
            payload["locale"] = locale

        await self._send_callback(
            OutboundMessage(
                channel=self._channel,
                chat_id=self._chat_id,
                content="",
                metadata={"_segmentation_wizard": payload},
            )
        )
        return (
            "The segmentation wizard is now open in the UI with these parameters. "
            "STOP this turn: the user will review, edit and start the run there. "
            "Do not call submit_batch for this batch."
        )
