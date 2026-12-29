# Save only: look at the real house without touching it

`SAVE_ONLY=1` in `house/.env` turns every message and every change into a line in a file.
Home Assistant is still read. Nothing at home changes and no phone rings. The two programs that upload
to the cloud do not start while it is on.

## One look

```bash
python -m house.look
```

This turns the switch on by itself. It reads what Hearthbeat reads from Home Assistant, runs it
through the same [privacy steps](MAIL_BOUNDARY.md), and writes three files to `data/saved/`:

| File | What is in it |
|---|---|
| `snapshot-….json` | what the cloud would get, with the names on your token map replaced |
| `messages-….jsonl` | the evening message as your phone would show it, if you had not been told anything on earlier evenings |
| `requests-….txt` | every request it made to Home Assistant |

Read the snapshot first. Calendar titles and what is playing also go through the local model, but the names
of devices and entities do not. A name that is not on your token map can still be in there.

It does not open the cloud database or the cloud log, and it leaves no note that somebody was told
something. `data/` is gitignored. The messages hold real names, so only your user can read the files
(on Windows, whoever can read the folder can).

## What it asks Home Assistant

- `GET /api/states`: the state of everything. Only media players, people, calendars, energy, the approval helper
  and what the token map names is kept. The rest is dropped in memory.
- The family calendar for two days, and the further ones if there is a [sources file](FAMILY_SOURCES.md).
- If there is an [ahead file](LOOKING_AHEAD.md): the weather, the school calendars for eleven days, the pantry
  items and whether the lead is home.
- The [to-do list](DONE_AND_UNDO.md), if `TODO_ENTITY` is set.

Titles from the calendar and from what is playing go to the local model. Its address has to be in the house (this
machine or a private address, also behind a name, or with https only as a number), unless `MODEL_MAY_BE_OUTSIDE=1` is set.

## Why nothing can get out

- `house/ha.py` is the only file that talks to Home Assistant, and one function in it, `_request`, does. With the
  switch on it lets a `GET` through, and two `POST`s that Home Assistant uses for reading: the items of a to-do list
  and a weather forecast. It refuses anything else.
- `call_service`, which every message and every change goes through, writes to the file before it gets that far. If
  the file cannot be written, the message is not sent either.
- `SAVE_ONLY=` followed by anything that is not clearly a no turns the switch on. A misspelt name, or `:` for `=`,
  does not, so the poller says when it starts whether messages are saved or sent. `house.look` does not depend on it.
- The poller does not run in a real house while the switch is on. It would tell the cloud that a message is done
  when nobody got it.
- `tests/test_save_only.py` runs one of every kind of step that sends something, twice, against the simulated Home
  Assistant. With the switch off each one arrives. With it on none does, and the file holds the same messages in the
  same order. Another test fails if a new file in `house/` imports something that can open a connection.

`house.snapshot_mirror` and `house.email_ingest`, which only upload, do not start either while the switch is on.
