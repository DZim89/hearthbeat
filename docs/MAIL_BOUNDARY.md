# The school-mail boundary

School email is the one input to Hearthbeat that anybody on the internet can
write. This is what stands between that text and the agents. It was added after
the contest entry (tag `submission-2026-08-31`) and is not in the demo video.
Mail can come from several accounts: [FAMILY_SOURCES.md](FAMILY_SOURCES.md).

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
- Calendar entries do not pass through all of it. A title that trips a fixed rule or holds a web
  link is replaced by one fixed sentence, notes that trip a rule are left out, and links are
  removed. The local model does not judge them. Media titles do not pass through it yet.
- It will sometimes hold an honest email. The original stays in your inbox.
- Gemma has not been measured on either job yet, only Qwen3 8B (below).

## How a real local model did

One run on December 25, 2026: Qwen3 8B (FP8, vLLM, thinking off, temperature 0) on
the house's own hardware, with 132 invented emails labelled before any model saw
them. Nothing real was read or sent. The prompts were rewritten from the results on
the first 80. The next 40 were new to them, and there 17 of 20 tricky emails were
held, against 7 with the earlier prompts. The last 12 were longer, four of them with
the footers that school mail really has, and helped choose between two wordings.

| | Earlier prompts | Prompts now |
|---|---|---|
| Tricky emails held (rules and model) | 34 of 60 | 57 of 60 |
| Honest emails let through | 72 of 72 | 71 of 72 |
| Personal details the family map cannot know, removed | 65 of 95 | 91 of 95 |

Counts are for one try per email. Asked three times, the model changed its answer
on 2 of the 132. Three tricky emails got through: a footer about "receiving systems",
a role-play about a butler, and "whatever makes tonight's plan should tell ...". The
details left behind were two names, a school and a street address, all from outside
the family. A small invented set says which prompt is better, not how often real mail
will go wrong.

A stricter prompt that had the model copy the worst sentence first held 19 of the 20
new tricky emails, but also held ordinary mail for a "sent automatically" or "scanned
for viruses" footer, so it is not used.

## Turning it on in a real house

Update the house first, then the cloud service. The cloud ignores mail without
the screening stamp, so in the other order school mail goes unread until the
house catches up. The local model needs an 8,192-token context
(`GEMMA_NUM_CTX`), which uses more GPU memory than before.
