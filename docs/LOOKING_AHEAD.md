# Looking ahead

Added after the contest entry (tag `submission-2026-08-31`), as stage 5 of the
follow-up work. A problem that is seen the evening before is a small one.

## How it works

Pure code in the house reads three things from Home Assistant: the forecast, the
school calendar and the pantry. No model takes part. It is used twice.

1. **In the evening**, the household lead gets one short message about tomorrow:
   - a day without school, an early release or a late start, and the end of a break
   - snow, rain, storms or wind, and frost or heat when it is new
   - what is still open today or due tomorrow, with **Done** buttons
   - what is running low, and if the lead is still out, a hint to pick it up

   If there is nothing to say, nothing is sent. This message never leaves the house.
2. **In the morning**, the planner gets the same facts in short form, so that a
   child's briefing can say "wear your boots".

Things that are low are mentioned once, and again after a week if nothing changed.
A long break is mentioned on its first evening and its last, not every day.

## Privacy

The cloud gets the weather as numbers and one word from a fixed list, "no_school",
"early_release" or "late_start" for the next four days, and the names that you gave
your pantry items. It never gets a word from the school's calendar, which people
outside the family write, nor the calendar's name, which says which school it is. The
forecast does tell it roughly what climate you live in.

Who is home was already part of what the house shares. This adds nothing to it: the
hint about the store is worked out in the house.

## Turning it on

Copy `fixtures/ahead.fixture.yaml` to `config/ahead.local.yaml` and put your own
entities in it. That file stays on the house machine. Without it nothing here runs,
and any part you leave out is skipped.

- **Weather:** any `weather` entity. Some have no daily forecast; then set
  `forecast` to `twice_daily` or `hourly`.
- **School:** any calendar that Home Assistant already has. Hearthbeat does not
  fetch or sign in to anything itself.
- **Pantry:** a counter, a number, a sensor or a dropdown that somebody or something
  keeps up to date. Hearthbeat cannot see into a cupboard.

## What this does not do

- School calendars are written in many ways. A title counts as a day off only if every
  part of it is a phrase that the code knows, such as "No School - Teacher Work Day".
  Anything else, such as "No School - Elementary only", is quoted to the lead as it
  stands. On a day that has any entry the code does not know, the
  lead gets all of them quoted, with no conclusion, and the planner is told nothing. The
  same goes for the planner when two school calendars differ.
- With a `twice_daily` or `hourly` forecast, "tomorrow" starts at 6 PM the evening
  before, so that snow overnight counts for the morning.
- A calendar can be wrong or late. A snow day that was called at 5 AM will not be on
  it. That is why messages say "the calendar says".
- A source that cannot be read is named in the evening message, so that silence does
  not pass for good news. If Home Assistant itself is down, there is no message.
- Only the lead gets the evening message, from the poller, between the time you set
  and the start of quiet hours. If it is not clear whether the message arrived, it is not
  sent a second time.
- It has run against the simulated home only.
