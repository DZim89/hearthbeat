# Fleet fit

Pointer only. This repo is not a fleet or Minecraft operations surface, so this change does not alter the household agent.

## Verdict

| Surface | Fit |
|---|---|
| Family household ops | Yes, for one home |
| Multi-host / game-server fleet ops | No |
| Minecraft ops | No |

## What this repo does

Hearthbeat is a no-chat morning agent for a single household. A cron run reads a token-scrubbed Home Assistant mirror, the family calendar (`calendar.hearthbeat_family`), and school email, then plans the day under `config/policy.yaml`. The house pulls allowed actions. Person-targeted messages stop at a permission slip. See [README.md](../README.md) and [ARCHITECTURE.md](ARCHITECTURE.md).

That is family ops for one house: school-morning logistics, not a control plane for many machines.

## What it does not do

- No Minecraft server, whitelist, mods, RCON, worlds, or player ops appear in code, config, or fixtures.
- No fleet scheduler, host inventory, or shared runbook for multiple homes, nodes, or game servers. Runtime is one Cloud Run service plus one in-house poller.
- "AI Agent Fleet Workspace" in the README and [SUBMISSION.md](../SUBMISSION.md) is the author's private multi-agent *engineering* environment used to build this hackathon entry. That infrastructure is explicitly outside this public repo. It is not a runtime this codebase operates.

## Where a fleet change would belong

A Minecraft or multi-node family fleet would need its own ops repo (inventory, server lifecycle, access). Wiring that into Hearthbeat would mix a household privacy pipeline with an unrelated control plane. Leave this repo on the single-home morning path.
