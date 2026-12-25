# The school-mail boundary

School email is the one input to Hearthbeat that anybody on the internet can
write. This is what stands between that text and the agents. It was added after
the contest entry (tag `submission-2026-08-31`) and is not in the demo video.

```
.eml ─► visible text ─► fixed rules ─► local model ─► links and tokens removed ─► PII scrub ─► cloud
                             │              │
                             └── held ──────┴─► data/school_inbox/held/   (nothing about its content leaves)
```

| Step | Where | What it does |
|---|---|---|
| Visible text | `house/mail_guard.py` | Separates what a reader sees from what the markup hides, for the few plain ways of hiding. Hidden text is not sent, and the fixed rules still check it. |
| Fixed rules | `app/untrusted.py` | Known injection shapes: overriding instructions, chat-role markup, speaking to an AI, naming our actions or entities, asking for secrecy, lookalike letters, encoded blobs, and our own `[[TOKEN]]` syntax. |
| Local model | `house/mail_guard.py` | Gemma, then Qwen, reads the text before links and names are taken out, cut to the length that may be sent, and answers `clean` or `suspicious`. It can only make the result stricter. |
| Cleaning | `house/mail_guard.py` | Web links in the usual forms become `[link]`. Double brackets are removed. |
| Read check | `app/tools.py` | The cloud reads only mail that carries the house's screening stamp, and reports how many it skipped. |
| Facts check | `app/agent.py` | If the mail gatherer's own output trips a rule, the planner gets one fixed sentence instead. The planner, critic and reviser are not shown the raw mail. |
| Policy | `config/policy.yaml` | An action with a web link in its title, message or reason is refused, at all three existing checks. |

**Failing closed.** If neither local model gives a usable answer, the email is
not sent. It is retried for about 40 minutes, then set aside in `failed/`. An
email with no readable text, such as a picture of a flyer, is held too.

**Telling a person.** The house adds one fixed line to the next briefing it
delivers, with the number of emails held or failed. If a day passes without a
delivered briefing, that line goes out on its own, outside quiet hours. It names
no sender or subject. An email counts as told only after the notification was
accepted, and then moves to a `told/` folder inside the one it was in. Reasons are logged as rule names,
never as quoted text.

## What this does not do

- It does not prove an email is genuine, and it is not a phishing filter.
- It does not catch every injection. The rules know known shapes, and a small
  model can be talked round. What a missed one could achieve is limited by the
  action whitelist and by permission slips, which do not depend on this file.
- A bare address with a rare ending and no path, like `home.it`, or with a
  capitalised word as its ending, like `Friday.School`, is not treated as a link,
  because it is usually a missing space.
- It does not open attached files, such as a flyer in PDF. The agent is told that
  there was one. A mail forwarded as a file is read like any other.
- Only the first 6,000 characters of an email are used, and the agent is told
  when the rest was cut.
- Text hidden any other way, such as moved off the page, counts as visible. It
  goes through the rules and the model, and can be sent, like any other text.
- It is not a browser. Styles it cannot be sure about are meant to count as
  visible, but one it reads wrongly could leave out a line that a reader would
  see, without a notice.
- Calendar entries and media titles do not pass through it yet.
- It will sometimes hold an honest email. The original stays in your inbox.
- The model step has not been measured against real local models yet.

## Turning it on in a real house

Update the house first, then the cloud service. The cloud ignores mail without
the screening stamp, so in the other order school mail goes unread until the
house catches up. The local model needs an 8,192-token context
(`GEMMA_NUM_CTX`), which uses more GPU memory than before.
