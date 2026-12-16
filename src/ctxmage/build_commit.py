"""Checkpoint builder results per session. Only map mutation needs the project lock."""
import time
import uuid
from dataclasses import asdict

from .builders import HeuristicBuilder, apply_proposal, propose
from .store import ROOT_ID
from .transcript import EVIDENCE_RESULT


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
        rows = [("segments.jsonl", {"id": seg_id, "uuid": (evidence or [""])[0],
                 "text": turn.render(EVIDENCE_RESULT, EVIDENCE_RESULT, EVIDENCE_RESULT)}),
                ("ops.jsonl", {"evidence": evidence, **accepted})]
        rows.extend(("ledger.jsonl", {"kind": "build", **u}) for u in proposal["usage"])
        for index, (name, row) in enumerate(rows):
            event = f"{ticket}.{index}"
            if retry and any(r.get("build_event") == event for r in store.read_jsonl(name)):
                continue
            store.append_jsonl(name, {"at": time.time(), "session": sid, "build_event": event, **row})
    del batch["proposal"]
    batch["done"] += 1
    store.write_json(journal, batch)
    return accepted, sum(u.get("usd") or 0 for u in proposal["usage"])
