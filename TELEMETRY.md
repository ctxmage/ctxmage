# Usage reports

Daily reports help us see which setups save tokens and where compaction costs more. A random install ID links reports from the same installation. Reports exclude code, prompts, file names and map contents.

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

After that, ctxmage sends at most one report a day, in the background from the hook that already runs at the end of each turn. It has a 2-second limit and is dropped if it fails, so it never slows you down and never retries.

There is no timer: the report goes out with the first turn of a later day, in any project. If you don't use ctxmage for a few days, the report waits and then covers every finished day since the last one (up to 30 days back). A restore is reported once it is finished, at the first turn back in the project it happened in.

`ctxmage telemetry send` sends a report right away. It picks up finished restores from every project used in the last 30 days, not only the current one. If the server can't be reached, the report is kept for the next send. It still sends nothing while reports are off.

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

## Public leaderboard

Basic and detailed reports never enroll you. Run `ctxmage leaderboard join` to read the disclosure. Confirm only if you want to publish scores from up to 90 days of already sent restores and future reports. Joining requires usage reports to the standard endpoint. Scores appear after the daily refresh once you reach five matching restores and 100,000 estimated baseline tokens. Claude Code and Codex share a profile when they share an installation ID.

The public list shows a generated alias and rounded estimates of the input tokens, percentage and API value saved. Anyone can filter by period, agent, model family and billing type. Those filters can reveal patterns of use even when very few people join. Demo profiles have no competitive rank and contribute nothing to community totals.

For this optional feature the CLI makes a separate request to `https://api.brainstorm-map.com/functions/v1/ctxmage-leaderboard/v1/publish`. It sends the installation ID, random restore IDs from your sent reports, a consent version and a random membership secret. The server stores a hash of that secret. Keep both `leaderboard.json` and `telemetry-sent.jsonl` in your ctxmage configuration directory private. The website does not need either file for enrollment.

Use `ctxmage leaderboard status` to see your alias and `ctxmage leaderboard sync` to retry publication. Turning off reports pauses future updates. To remove an existing profile run `ctxmage leaderboard leave`. It sends the installation ID and secret to `/v1/leave` even if reports are off. A failed withdrawal pauses updates and can be retried. A successful withdrawal clears public scores after up to one minute of caching. Copies others have saved may persist. Changing your installation ID does not transfer membership. Withdraw the old profile before joining again.

## What is never sent

- Your prompts, Claude's or Codex's replies, or any text from the map
- File names, paths, project or repository names, branch names
- Session IDs, transcript contents, error messages (the detailed level's session and project keys are random, not these IDs)
- The words of your recall searches, at any level
- Your name, email, account, or anything from your login files (ctxmage reads only whether you are on a plan)
- Location fields, including your time zone, country and IP address, are not included in the report. We may estimate your country from your connection. If we do, we only store country code, not your IP address.

## Where it goes

Reports go over HTTPS to `https://api.brainstorm-map.com/functions/v1/ctxmage-telemetry`, run by the ctxmage authors. It checks each report against the schema and stores the fields above, and nothing else. We use reports to improve ctxmage and publish community totals. Only users who explicitly join the leaderboard publish scores under an alias. We never sell data or publish individual restore records.
