"""Run inside /AstrBot using docker exec -i astrbot python -B - . No raw text leaves the process."""
import json
import runpy
import sqlite3
import time
from collections import Counter
from pathlib import Path


def connect(plugin):
    path = Path("data/plugin_data") / ("astrbot_plugin_" + plugin) / (plugin + ".db")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def main():
    chat = connect("chat_dynamics")
    memory = connect("dynamics_memory")
    tp = runpy.run_path("data/plugins/astrbot_plugin_chat_dynamics/services/tool_profiles.py")
    blocked = set()
    for old, payload in memory.execute("SELECT target_id,payload_json FROM review_queue WHERE status='pending' AND kind='memory_conflict'"):
        blocked.update(int(x) for x in (old, json.loads(payload).get("new_memory_id")) if str(x).isdigit())
    totals = Counter()
    for scope, raw, ts in memory.execute("SELECT umo,metadata_json,timestamp FROM evidence WHERE role='assistant' AND umo LIKE '%GroupMessage%' AND timestamp>?", (time.time()-72*3600,)):
        event = json.loads(raw)
        row = chat.execute("""SELECT trigger_text,reply_to_text,decision_json FROM decision_snapshots
          WHERE umo=? AND msg_id=? AND json_extract(decision_json,'$.should_reply')=1
          ORDER BY abs(created_at-?) LIMIT 1""", (scope,event.get("trigger_msg_id"),ts)).fetchone()
        totals["sent"] += 1
        if not row:
            totals["unmatched"] += 1
            continue
        text, quote, raw_decision = row
        dec = json.loads(raw_decision)
        kw = dict(trigger_text=text,reply_text=quote,is_private=False)
        tier = tp["select_context_tier"](**kw, action=dec["action"],state=dec["state"],length=dec["length"])
        totals[tier] += 1
        predicted = tp["predict_prefetch_tier"](**kw,is_direct=event.get("is_direct",False))
        totals["predicted_tier_matches"] += predicted == tier
        for mid in event.get("injected_memory_ids", []):
            totals["historical_links"] += 1
            row = memory.execute("SELECT evidence_ids_json FROM memories WHERE id=? AND umo=?", (mid,scope)).fetchone()
            if not row or not json.loads(row[0]):
                totals["missing_source"] += 1
            elif mid in blocked:
                totals["pending_conflict"] += 1
    print(json.dumps(dict(totals),sort_keys=True))


if __name__ == "__main__":
    main()

