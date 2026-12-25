# Done, and undo

Added after the contest entry (tag `submission-2026-08-31`), as stage 4 of the
follow-up work. A reminder that comes back after you did the thing is a nag.

## How it works

1. When a fact in the morning plan asks somebody to do something, the house puts
   it on one Home Assistant to-do list, once, even if tomorrow's plan words it
   differently.
2. It is done when somebody crosses it out on that list, or taps **Done** on the
   morning briefing. The briefing has a button for up to three things due today
   or tomorrow.
3. After a tap on **Done**, the phone shows what was crossed out, with an **Undo**
   button that puts it back.
4. What is done, or was deleted from the list, is left out of the children's
   briefings, and the planner is told so that it stops mentioning it.

## Privacy

The cloud only hears back what it wrote itself, in tokens, plus "open" or "done".
Anything a person types on the list, and any new wording they give an item, stays
in the house. The items themselves show real names, so think about who can open
the list in Home Assistant. It can hold money and health items.

## Turning it on

Create a Local to-do list in Home Assistant, then set `TODO_ENTITY` in the house's
`.env`, for example `todo.hearthbeat`. Without it nothing here runs.

## What this does not do

- Two facts count as the same thing if they are about the same person, share most
  of their words, and have the same due date, or come within a week of each other
  when a date is missing. That can be wrong both ways: a thing can be listed twice,
  or a second, similar thing can be missed. It is still in the briefing text.
- The lead's briefing is written by a model that is told what is done. It can still
  mention it.
- Only crossing out can be undone. A sent message, a paused TV and a calendar entry
  cannot be taken back from here.
