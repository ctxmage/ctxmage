"""Checkpoint builder results per session. Only map mutation needs the project lock."""
import hashlib
import json
import time
import uuid
from collections import Counter
from dataclasses import asdict

from .builders import HeuristicBuilder, apply_proposal, propose
from .store import ROOT_ID
from .transcript import EVIDENCE_RESULT, stream_entries


def fingerprint(turn):
    """Include UUIDs, files and tool events, even when rendered text is clipped."""
    raw = json.dumps(asdict(turn), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def historical_segments(store, sid, through):
    """Only scan evidence on a rewind. Exclude segments from the interrupted batch."""
    counts = Counter()
    for row, _ in stream_entries(store.p("segments.jsonl")):
        if row.get("session") != sid:
            continue
        number = row["id"].rsplit(".", 1)[-1]
        if not number.isdecimal() or int(number) > through:
            continue
        if row.get("fingerprint"):
            counts[row["fingerprint"]] += 1
        elif row.get("uuid"):
            # Older builds kept only the prompt identifier and rendered evidence.
            counts[(row["uuid"], row["text"])] += 1
    return counts


def previously_built(turn, remaining):
    if not remaining:
        return False
    key = fingerprint(turn)
    if not remaining[key] and turn.uuids:
        key = (turn.uuids[0], turn.render(EVIDENCE_RESULT, EVIDENCE_RESULT, EVIDENCE_RESULT))
    if not remaining[key]:
        return False
    remaining[key] -= 1
    if not remaining[key]:
        del remaining[key]
    return True


def _publish(store, sid, proposal, *, applied, retry):
    # Use stable event numbers even for a discarded proposal. Its provider
    # usage is still real, but it must never acquire replacement evidence.
    rows = []
    if applied and "evidence" in proposal:
        rows = [(0, "segments.jsonl", {**proposal["evidence"], "fingerprint": proposal["fingerprint"]}),
                (1, "ops.jsonl", {"evidence": proposal["uuids"], **proposal["accepted"]})]
    rows.extend((i, "ledger.jsonl", {"kind": "build", **u})
                for i, u in enumerate(proposal["usage"], 2))
    for index, name, row in rows:
        event = f"{proposal['ticket']}.{index}"
        if retry and any(r.get("build_event") == event for r in store.read_jsonl(name)):
            continue
        store.append_jsonl(name, {"at": time.time(), "session": sid, "build_event": event, **row})


def recover_rewrite(store, sid, batch):
    """Finish logging a published map from the original evidence, never the new transcript."""
    completed = list(batch.get("completed", []))
    reserved = batch.get("reserved", batch.get("done", 0)) + len(completed)
    proposal = batch.get("proposal")
    if proposal:
        with store.lock():
            applied = store.load_map().applied.get(sid) == proposal["ticket"]
            _publish(store, sid, proposal, applied=applied, retry=True)
        if applied:
            reserved += 1
            if "fingerprint" in proposal:
                completed.append(proposal["fingerprint"])
    return reserved, completed


def segment(store, sid, turn, number, builder, batch, journal):
    # Persist the result before publishing anything. A retry of this segment
    # can finish a partial commit without submitting a second model request.
    retry = "proposal" in batch
    if not retry:
        base = store.load_map()
        if batch.get("in_flight"):
            # The prior process died while a provider may have billed the
            # request. Finish locally rather than submitting it twice.
            ops, usage = propose(base, turn, HeuristicBuilder())
            ops["_fallback"] = "interrupted builder call; provider cost unknown"
        else:
            if not isinstance(builder, HeuristicBuilder):
                batch["in_flight"] = True
                store.write_json(journal, batch)
            ops, usage = propose(base, turn, builder)
        batch.pop("in_flight", None)
        targets = {item["id"] for item in ops.get("update") or [] if item.get("id") in base.nodes}
        targets.add(ROOT_ID)
        batch["proposal"] = {
            "fingerprint": fingerprint(turn), "uuids": turn.uuids[:1],
            "evidence": {"id": f"{sid}.{number}", "uuid": (turn.uuids or [""])[0],
                         "text": turn.render(EVIDENCE_RESULT, EVIDENCE_RESULT, EVIDENCE_RESULT)},
            "ticket": uuid.uuid4().hex, "ops": ops, "usage": [u.to_dict() for u in usage],
            "base": {key: asdict(base.nodes[key]) for key in targets},
        }
        store.write_json(journal, batch)
    proposal = batch["proposal"]
    ticket = proposal["ticket"]
    evidence = turn.uuids[:1]
    seg_id = f"{sid}.{number}"
    with store.lock():
        current = store.load_map()
        if current.applied.get(sid) != ticket:
            ops = proposal["ops"].copy()
            # Retain independent additions and links. Never overwrite newer
            # edits to a target node with stale builder output.
            conflicts = {key for key, old in proposal["base"].items()
                         if key not in current.nodes or any(
                             getattr(current.nodes[key], field) != old[field]
                             for field in ("topic", "details", "keywords", "status"))}
            if ROOT_ID in conflicts:
                ops.pop("title", None)
            ops["update"] = [u for u in ops.get("update") or [] if u.get("id") not in conflicts]
            accepted = apply_proposal(current, turn, ops, sid, [f"seg:{seg_id}"] + evidence)
            if conflicts:
                accepted["conflicts"] = sorted(conflicts)
            proposal["accepted"] = accepted
            store.write_json(journal, batch)
            current.applied[sid] = ticket
            store.save_map(current)
        accepted = proposal["accepted"]
        _publish(store, sid, proposal, applied=True, retry=retry)
    del batch["proposal"]
    batch["completed"].append(proposal["fingerprint"])
    store.write_json(journal, batch)
    return accepted, sum(u.get("usd") or 0 for u in proposal["usage"])
