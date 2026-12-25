"""Structured-output schemas for the pipeline. All person/room references are in
token space ([[P_DAD]], [[P_KID1]]…) — known family aliases are tokenized
house-side before anything reaches this pipeline."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

ActionType = Literal[
    "media_pause",            # pause a kid-facing media player
    "calendar_create_event",  # write a fix/entry to the family calendar
    "notify_family_member",   # message a person — sensitive, needs a permission slip
    "send_briefing",          # morning briefing to the household lead
]


class PlannedAction(BaseModel):
    action_type: ActionType
    entity: str = Field(description="Target entity or person token, e.g. media_player.family_tv or [[P_GRANDMA]]")
    when: str = Field(default="now", description="'now' or ISO-8601 local time to act")
    why: str = Field(description="One sentence: why this action, grounded in gathered facts")
    sensitive: bool = Field(default=False, description="True if a human must approve first")
    title: str = Field(default="", description="calendar_create_event: event title")
    start_iso: str = Field(default="", description="calendar_create_event: ISO start")
    end_iso: str = Field(default="", description="calendar_create_event: ISO end")
    message: str = Field(default="", description="notify/briefing: the message text (token space)")


Topic = Literal[
    "school", "activity", "appointment", "chore", "family_event",      # may reach a child
    "health", "money", "household", "adult",                          # adults only
]


class BriefItem(BaseModel):
    about: list[str] = Field(description="Token of EVERY person this fact concerns, or [[FAMILY]] for all")
    topic: Topic = Field(description="Use money, health, household or adult whenever one of them fits")
    text: str = Field(description="One fact in one short sentence, spoken to that person, naming nobody else")
    to_do: bool = Field(default=False, description="True only if somebody has to do something: sign, bring, reply")
    due: str = Field(default="", description="to_do only: the day it is due, YYYY-MM-DD, if a fact says so")


class DayPlan(BaseModel):
    summary: str = Field(description="Two sentences: the household's day at a glance")
    briefing_md: str = Field(description="Markdown morning briefing for the household lead")
    actions: list[PlannedAction] = Field(default_factory=list)
    items: list[BriefItem] = Field(
        default_factory=list, description="Today's facts one at a time, for each member's own briefing")

    @field_validator("items", mode="before")
    @classmethod
    def _drop_bad_items(cls, value: Any) -> list[Any]:
        """One badly written fact must not cost the household its whole plan."""
        good = []
        for item in value if isinstance(value, list) else []:
            try:
                good.append(BriefItem.model_validate(item))
            except ValidationError:
                continue
        return good


class Critique(BaseModel):
    grade: Literal["pass", "fail"]
    plan_hash: str = Field(description="Echo the plan hash you were shown, verbatim")
    required_changes: list[str] = Field(default_factory=list)


class PiiSpan(BaseModel):
    text: str = Field(description="The exact span from the input that is personal information")
    kind: str = Field(description="name | phone | email | address | school | id | other")


class PiiFindings(BaseModel):
    spans: list[PiiSpan] = Field(default_factory=list)
