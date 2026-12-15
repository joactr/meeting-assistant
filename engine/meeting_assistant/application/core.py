from __future__ import annotations

from typing import TYPE_CHECKING

from meeting_assistant.application.analysis import register_analysis
from meeting_assistant.application.entities import register_entities
from meeting_assistant.application.jobs import register_jobs
from meeting_assistant.application.lifecycle import register_lifecycle
from meeting_assistant.application.meetings import register_meetings
from meeting_assistant.application.resume import register_resume
from meeting_assistant.domain.ports import CommandRegistry

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace


def register_core(w: Workspace, r: CommandRegistry) -> None:
    register_lifecycle(w, r)
    register_meetings(w, r)
    register_jobs(w, r)
    register_entities(w, r)
    register_analysis(w, r)
    register_resume(w, r)
