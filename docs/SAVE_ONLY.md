# Save only: look at the real house without touching it

`SAVE_ONLY=1` in `house/.env` turns every message and every change into a line in a file.
Home Assistant is still read. Nothing at home changes and no phone rings.

## One look

```bash
python -m house.look
```

This turns the switch on by itself. It reads what Hearthbeat reads from Home Assistant, runs it
through the same [privacy steps](MAIL_BOUNDARY.md), and writes three files to `data/saved/`:

| File | What is in it |
|---|---|
| `snapshot-….json` | what the cloud would get, with names replaced |
| `messages-….jsonl` | the evening message as your phone would show it |
| `requests-….txt` | every request it made to Home Assistant |

It does not open the cloud database or the cloud log, and it leaves no note that somebody was told
something. `data/` is gitignored. The messages hold real names, so only your user can read the files
(on Windows, whoever can read the folder can).

## What it asks Home Assistant

- `GET /api/states`: the state of everything. Only media players, people, calendars, energy and what the
  token map names is kept. The rest is dropped in memory.
- The family calendar for two days.
- If there is an [ahead file](LOOKING_AHEAD.md): the weather, the school calendars for eleven days, the pantry
  items and whether the lead is home.
- The [to-do list](DONE_AND_UNDO.md), if `TODO_ENTITY` is set.
- Whether the Hearthbeat calendar and the approval helper exist.

Titles from the calendar and from what is playing go to the local model, which is part of the house.

## Why nothing can get out

- `house/ha.py` is the only file that talks to Home Assistant, and one function in it, `_request`, does. With the
  switch on it lets a `GET` through, and two `POST`s that Home Assistant uses for reading: the items of a to-do list
  and a weather forecast. It refuses anything else.
- `call_service`, which every message and every change goes through, writes to the file before it gets that far. If
  the file cannot be written, the message is not sent either.
- Any value that is not clearly a no turns the switch on, so a typo does not start sending.
- The poller does not run in a real house while the switch is on. It would tell the cloud that a message is done
  when nobody got it.
- `tests/test_save_only.py` takes every kind of step that sends something and runs it twice against the simulated
  Home Assistant: with the switch off they all arrive, with it on none does. Another test fails if any other file in
  `house/` starts to use the network.

The switch is about Home Assistant. `house.snapshot_mirror` and `house.email_ingest`, when started by themselves, still
write to the cloud, because that is all they do.
