"""Reserve a stable first Chat2 thread when an installed DSH agent becomes visible."""

from ....core.store import canonical, now_ms


def register_initial_threads(store, runtime, agent_ids):
    if not agent_ids:
        return
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = {row[0] for row in db.execute(
            "SELECT DISTINCT json_extract(data,'$.agentId') FROM objects WHERE kind='thread' AND runtime=?",
            (runtime,),
        )}
        for agent_id in agent_ids - existing:
            native = "initial:" + agent_id
            data = {"agentId": agent_id, "title": None, "updatedAt": now_ms(),
                    "segments": [store.object_id("segment", runtime, native)],
                    "isMain": True, "pendingInitialOpen": True}
            db.execute("INSERT INTO objects(id,kind,runtime,native,data) VALUES(?,'thread',?,?,?)",
                       (store.object_id("thread", runtime, native), runtime, native, canonical(data)))


def mark_initial_open(store, runtime, thread_id):
    with store.connect() as db:
        db.execute("UPDATE objects SET data=json_remove(data,'$.pendingInitialOpen') "
                   "WHERE kind='thread' AND runtime=? AND id=? AND json_extract(data,'$.pendingInitialOpen')=1",
                   (runtime, thread_id))
