# Usage reports

Usage reports help us see which setups save tokens and where compaction costs more. A random install ID links reports from the same installation. Reports exclude code, prompts, file names and map contents.

Basic reporting is on by default. To turn it off, use any of these:

```
ctxmage telemetry off
CTXMAGE_TELEMETRY=0
DO_NOT_TRACK=1
```

`ctxmage telemetry show` prints exactly what the next report holds. Every report that was sent is kept in `~/.config/ctxmage/telemetry-sent.jsonl`, so you can check it afterwards too.

## When reports start

Nothing is sent until ctxmage has shown you the notice once, at setup (`ctxmage setup --agent codex`) or in `/ctxmage:map-stats` or `/ctxmage:map-savings`, or until a week has passed since first use. Reports are never sent from CI.

`ctxmage telemetry` on its own says whether reports are on and when the last one went out.

After that, ctxmage sends at most one report an hour, and only when something changed. The hook at the end of a turn starts a separate background process for it and returns at once: the turn never waits for the report, the network or the 2-second limit on the request. If a report fails, it goes again with the next one.

A report holds what changed since the last one: today's check-in so far, any finished days not sent yet (up to 30 days back), and the savings of each restore in every project used in the last 30 days. A restore is reported while it is still being measured, and again as later calls add to it, under the same ID, so the server updates it instead of counting it twice. It is final once a later restore happens in its session, or a day after its session was last used. You don't need to return to a project for its restores to be reported, but a turn somewhere is needed: there is no timer.

The server keeps only the day a report arrived, not the time, so hourly reports don't show when you work.

`ctxmage telemetry send` sends a report right away, whatever the hourly schedule says. It still sends nothing while reports are off.

## What is sent

The full list is [telemetry/schema.json](telemetry/schema.json). The server rejects any field that isn't in it.

- **A random install ID.** It is made on first run, and nothing about your machine, account or project goes into it. `ctxmage telemetry reset-id` replaces it.
- **Your setup:** ctxmage version, agent, builder, backend, plan type and operating system family.
- **A daily check-in** for each day ctxmage was used: the date (no time of day) and counts of sessions, restores and recalls.
- **Savings per restore:** the token and cost estimates from `ctxmage savings`, rough sizes of the map and replaced history, and counts of recalls, cache misses and avoided compactions.
- **Model usage per restore:** calls, input and output tokens, and estimated API costs by model, including subagent calls. For example, GPT-6.3 Astra and Claude Fable 5.2 each have their own totals. Only public model IDs listed in the schema are sent. Other models are grouped by family, “other” or “unknown”.

## Detailed reports (opt-in)

If you want to help more, `ctxmage telemetry detailed` adds a little more to each report. It is off unless you turn it on, and `ctxmage telemetry basic` turns it off again. It is still numbers and categories only:

- **Random session and project keys.** They let us follow how savings and restores change over a long session, and as a project's map grows over weeks. They are made by ctxmage and kept in `~/.config/ctxmage/`, never in the project folder, so a committed folder can't link teammates. They are not derived from paths or session IDs, so they can't be traced back to your files.
- **The map's exact size** at each restore, and for each project each day: node and link counts, and how many days old the map is.
- **What each restore picked:** how many nodes of each kind (task, decision, finding, ...) and of each age, and how many of your standing rules ("from now on ...") it kept.
- **How recalls went:** how many found nothing, and how many were followed straight away by another recall in different words. Never the words you searched for.
- **Project traits in bands:** roughly how many files git tracks, and up to three main languages with their rough share of the files.

In `ctxmage telemetry show`, the detailed fields are the `detail` objects and the `project` events. `ctxmage telemetry forget` asks the server to delete everything sent under your install ID, at either level.

## What is never sent

- Your prompts, Claude's or Codex's replies, or any text from the map
- File names, paths, project or repository names, branch names
- Session IDs, transcript contents, error messages (the detailed level's session and project keys are random, not these IDs)
- The words of your recall searches, at any level
- Your name, email, account, or anything from your login files (ctxmage reads only whether you are on a plan)
- Location fields, including your time zone, country and IP address, are not included in the report. We may estimate your country from your connection. If we do, we only store country code, not your IP address.

## Where it goes

Reports go over HTTPS to `https://api.brainstorm-map.com/functions/v1/ctxmage-telemetry`, run by the ctxmage authors. It checks each report against the schema and stores the fields above, and nothing else. We use the data only to improve ctxmage and to publish totals, such as overall savings across all users. We never sell or share individual records.
