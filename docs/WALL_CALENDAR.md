# The calendar on the wall

Many families keep one calendar on the wall, written by hand. Hearthbeat can read a photo of it, and
add to the family calendar what a person has checked.

```bash
python -m house.wall_calendar photo.jpg     # reads it into data/wall_calendar/reading.yaml. Changes nothing
python -m house.wall_calendar --add         # adds what is new there, after you looked at it
```

The entries go to `CALENDAR_ENTITY`, or to another calendar in Home Assistant if you set
`WALL_CALENDAR_ENTITY`. A Google calendar there has to be connected with read and write access.

It runs only when you start it. The photo never leaves the house: a model outside is refused, also with
`MODEL_MAY_BE_OUTSIDE=1`. What you add goes where your calendar is, so to Google if it is a Google calendar.
The cloud part of Hearthbeat sees it only as it sees every other entry, after the scrub.

## Who does what

| Step | Done by |
|---|---|
| Finding the printed table, also seen from an angle, and cutting out each day | code: straight lines, no model |
| Boxes drawn around a number, and words that stand on the line between two days | code: the ink itself |
| Reading the handwriting, one day at a time | a local model that sees (`WALL_MODEL`, tested with Gemma 4 8B in Ollama) |
| Which month it is, and which day each box is | code: all numbers of the board together, so one that was read wrongly does not matter |
| What an entry means | code, with your family's own rules |
| Whether it is right | you |

A photo that can't be read as a table, or whose numbers fit no month or two, gives no reading at all.

## Your rules

Every family writes in its own way, so there is no built-in meaning. Yours stand in
`config/wall_calendar.local.yaml` (gitignored), in the form of
[fixtures/wall_calendar.fixture.yaml](../fixtures/wall_calendar.fixture.yaml):

- `worker`: a time range by itself, like "7-11", is this person's work. Without AM or PM, 6 to 11 is the
  morning and 12 to 5 the afternoon, and the end is the next such hour after the start.
- `initials` and `after_initial`: "R.ORTHO @ 2" is Riley's, at 2 PM.
- `boxed`: what a drawn box around the number of a day means.
- `means`: what else you were asked about. An empty title means "ignore it".

Everything else is something to do on that day. Colors have no meaning, because they change from month
to month. A big cross over a day that has passed is ignored, and what is under it is still read.

## When it isn't sure

It asks: an initial it doesn't know, a word or a day it can't read, a drawn box without a meaning, "dinner @ 7"
(in the morning?), a number that could be a time, an entry on the line between two days, and one in a box
that holds two days. The questions stand under `ask` in `reading.yaml`, with what is known already filled
in. Fill in the rest and it is added with the others. What you leave empty is asked again.

## Checking it

Everything it is sure of stands under `new`. Correct what is wrong, and take out what should not be added.
Both are remembered, so the next photo of the same board doesn't bring it back. If the file has a slip,
like a time that is none, it says so before anything is added. A new photo keeps a file that you have not
added yet, under another name.

## When the wall changes

Each photo is compared with what you checked before. `new` shows what came, and `gone` what is no longer on
the same month's board. `--add` adds nothing twice: an entry that the calendar already has, with the
same title, day and start, is left as it is. It deletes nothing. What is gone is listed for you to delete.
If the model only missed it, take it out of `gone`.

## What to know

- A photo from straight in front, without glare, and with the whole table in it works best. If a week is
  less than 1,500 pixels wide, thin things like a drawn box can be missed, and it says so.
- The month is worked out from the day numbers alone, because its name is often not in the photo. Two
  months can have the same numbers, so for a board that is not for now it asks you to look at the month.
- An iPhone may save photos as HEIC. Save or send it as JPEG.
- The table has to be printed, with 7 columns. A calendar drawn by hand was not tried.
- ffmpeg has to be installed. It opens and cuts the photo.
- Tested with one made-up picture, on which Gemma 4 8B read all 13 written entries, and one real photo, on
  which every day and drawn box was found. Handwriting differs, so look at every reading.
