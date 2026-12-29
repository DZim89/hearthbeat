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

- Whether two sentences ask for the same thing is decided by comparing words, person
  and due date. It is strict, so a thing that is worded very differently the next day is
  listed again. A repeated reminder is better than a lost one. Two things that differ in
  one word of many can still be taken for one.
- A done thing without a due date stays quiet for three days. After that it can come
  back, because things like "pack your trombone" do.
- The briefing waits up to about a minute for a slow Home Assistant. At most ten new
  things go on the list each morning.
- The lead's briefing is written by a model that is told what is done. It can still
  mention it.
- Only crossing out can be undone. A sent message, a paused TV and a calendar entry
  cannot be taken back from here.
