"""Measure the transcript parser's persisted-state cost on a large SYNTHETIC session (CCPLUGIN-28).

Builds a session shaped like the one the CCPLUGIN-3/27 performance gates measured (one main transcript plus thousands
of subagent transcripts, about 112k messages in total) out of generated rows only, then times hook-shaped calls:
update_state + summarize + mark_reported. Prints numbers only. Never reads a real transcript.

    python3 scripts/measure_transcript_state.py --lib plugins/spec-keeper/lib --dir /some/scratch [--load 12]

``--dir`` must be empty or a directory this script created before (it holds a ``.measure_transcript_state`` marker):
the script deletes and rebuilds ``<dir>/session`` and ``<dir>/data`` and refuses any other directory. The CCPLUGIN-28
figures in DECISIONS.md came from ``--load 0`` and ``--load 12`` on 8 cores, against this branch and against the
single-file state it replaced (``--lib`` pointed at an export of the older ``plugins/spec-keeper/lib``).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import multiprocessing as mp
import os
import shutil
import statistics
import sys
import time


def _asst(mid, ts, model="claude-opus-5-5"):
    return {"type": "assistant", "timestamp": ts, "version": "2.1.329", "uuid": "u-" + mid,
            "message": {"id": mid, "model": model, "stop_reason": "end_turn",
                        "content": [{"type": "tool_use", "id": "tu-" + mid, "name": "Bash"}],
                        "usage": {"input_tokens": 3, "output_tokens": 120, "cache_read_input_tokens": 40000,
                                  "cache_creation": {"ephemeral_5m_input_tokens": 900, "ephemeral_1h_input_tokens": 0},
                                  "service_tier": "standard"}}}


def _result(mid, ts, err):
    return {"type": "user", "timestamp": ts, "uuid": "r-" + mid,
            "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-" + mid, "is_error": err}]}}


def _ts(i):
    return "2026-11-%02dT%02d:%02d:%02d.000Z" % (1 + (i // 86400) % 28, (i // 3600) % 24, (i // 60) % 60, i % 60)


def _write_file(path, prefix, n, t0):
    with open(path, "w") as fh:
        for i in range(n):
            mid = "%s%06d" % (prefix, i)
            row = json.dumps(_asst(mid, _ts(t0 + 2 * i)))
            fh.write(row + "\n" + row + "\n")  # one API message split across two rows, as Claude Code writes it
            fh.write(json.dumps(_result(mid, _ts(t0 + 2 * i + 1), i % 17 == 0)) + "\n")


def build(root, n_sub, sub_msgs, main_msgs):
    if os.path.exists(root):
        shutil.rmtree(root)
    sid = "00000000-0000-4000-8000-0000000000aa"
    main = os.path.join(root, sid + ".jsonl")
    sub = os.path.join(root, sid, "subagents")
    os.makedirs(sub)
    _write_file(main, "msg_main", main_msgs, 0)
    for k in range(n_sub):
        _write_file(os.path.join(sub, "agent-a%016x.jsonl" % k), "msg_s%05d_" % k, sub_msgs, 1000 + 40 * k)
    return main, sub


def _burn(stop):
    while not stop.is_set():
        sum(i * i for i in range(10000))


def _append(path, mid, t):
    with open(path, "a") as fh:
        fh.write(json.dumps(_asst(mid, _ts(t))) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", required=True, help="a plugins/spec-keeper/lib directory (the implementation measured)")
    ap.add_argument("--dir", required=True, help="scratch directory for the synthetic session and its state")
    ap.add_argument("--subagents", type=int, default=3505)
    ap.add_argument("--sub-messages", type=int, default=30)
    ap.add_argument("--main-messages", type=int, default=7000)
    ap.add_argument("--load", type=int, default=0, help="busy processes to run alongside (CPU load)")
    ap.add_argument("--repeat", type=int, default=30)
    ap.add_argument("--reuse", action="store_true", help="reuse an already built session")
    a = ap.parse_args()

    marker = os.path.join(a.dir, ".measure_transcript_state")
    os.makedirs(a.dir, exist_ok=True)
    if os.listdir(a.dir) and not os.path.exists(marker):
        sys.exit("refusing: --dir is not empty and was not created by this script")
    open(marker, "a").close()
    sys.path.insert(0, os.path.abspath(a.lib))
    from speckeeper import fsutil
    from speckeeper import transcript as T

    sess = os.path.join(a.dir, "session")
    data = os.path.join(a.dir, "data")
    if a.reuse and os.path.exists(sess):
        main_path = [os.path.join(sess, f) for f in os.listdir(sess) if f.endswith(".jsonl")][0]
        sub = main_path[:-6] + "/subagents"
    else:
        t = time.monotonic()
        main_path, sub = build(sess, a.subagents, a.sub_messages, a.main_messages)
        print("built %d files in %.1f s" % (a.subagents + 1, time.monotonic() - t))
    shutil.rmtree(data, ignore_errors=True)
    os.makedirs(data, mode=0o700)
    os.environ["CLAUDE_PLUGIN_DATA"] = data
    state = os.path.join(data, "state.json")
    sharded = hasattr(T, "SessionState")

    # Seed: catch up fully, offline (no hook budget), so the measured calls are steady-state hook calls.
    t = time.monotonic()
    with contextlib.ExitStack() as es:
        if sharded:
            es.callback(setattr, T, "MAX_SHARDS_PER_CALL", T.MAX_SHARDS_PER_CALL)
            T.MAX_SHARDS_PER_CALL = 10 ** 9
        while True:  # each consume reads at most 16 MiB of one file, so a big file takes several seeding calls
            st = T.update_state(state, main_path, budget=T.Budget(max_bytes=1 << 40, seconds=1e9))
            if T.mark_reported(state, st):
                break
    print("seeded in %.1f s" % (time.monotonic() - t))
    sizes = [os.path.getsize(state)]
    if sharded:
        d = state + T.SHARDS_SUFFIX
        shard_sizes = [os.path.getsize(os.path.join(d, f)) for f in os.listdir(d)]
        print("index %.2f MB; %d shards, %.2f MB total, largest %.2f MB (main)" % (
            sizes[0] / 1e6, len(shard_sizes), sum(shard_sizes) / 1e6, max(shard_sizes) / 1e6))
    else:
        print("single state %.2f MB" % (sizes[0] / 1e6))

    # Instrument restore and persist.
    timings = {"restore": 0.0, "persist": 0.0, "write": 0.0}
    real_from_json = T.TranscriptState.from_json.__func__
    real_write = fsutil.atomic_write

    def from_json(cls, d):
        t0 = time.monotonic()
        try:
            return real_from_json(cls, d)
        finally:
            timings["restore"] += time.monotonic() - t0

    def write(path, data_, mode=0o600, **kw):
        t0 = time.monotonic()
        try:
            return real_write(path, data_, mode, **kw)
        finally:
            timings["persist"] += time.monotonic() - t0
            timings["write"] += time.monotonic() - t0

    T.TranscriptState.from_json = classmethod(from_json)
    fsutil.atomic_write = write
    if sharded:
        real_index = T.SessionState._index_json

        def index_json(self):
            t0 = time.monotonic()
            try:
                return real_index(self)
            finally:
                timings["persist"] += time.monotonic() - t0
        T.SessionState._index_json = index_json
        real_shard_json = T.TranscriptState.to_json

        def to_json(self):
            t0 = time.monotonic()
            try:
                return real_shard_json(self)
            finally:
                timings["persist"] += time.monotonic() - t0
        T.TranscriptState.to_json = to_json
    else:
        real_to_json = T.TranscriptState.to_json

        def to_json(self):
            t0 = time.monotonic()
            try:
                return real_to_json(self)
            finally:
                timings["persist"] += time.monotonic() - t0
        T.TranscriptState.to_json = to_json

    stop = mp.Event()
    procs = [mp.Process(target=_burn, args=(stop,), daemon=True) for _ in range(a.load)]
    for p in procs:
        p.start()
    subs = sorted(os.path.join(sub, f) for f in os.listdir(sub) if f.endswith(".jsonl"))
    seq = [0]

    def hook_call(grow, run_paths):
        for p in grow:
            seq[0] += 1
            _append(p, "msg_new%06d" % seq[0], 10_000_000 + seq[0])
        timings["restore"] = timings["persist"] = timings["write"] = 0.0
        t0 = time.monotonic()
        try:
            st = T.update_state(state, main_path, deadline_at=t0 + 3.0)
        except TimeoutError:
            return time.monotonic() - t0, 0.0, "timeout"
        t1 = time.monotonic()
        if st is None:
            return t1 - t0, 0.0, None
        if sharded:  # a run summarises its OWN file; human prompts come from main through the index (no restore)
            s = st.summarize(paths=run_paths)
            st.human([main_path])
        else:
            s = st.summarize()
        T.mark_reported(state, st)
        t2 = time.monotonic()
        return t2 - t0, t2 - t1, (timings["restore"], timings["persist"], s["complete"], timings["write"])

    def scenario(name, grow_fn, run_fn):
        totals, rp, timeouts = [], [], 0
        for i in range(a.repeat):
            grow = grow_fn(i)
            total, summ, extra = hook_call(grow, run_fn(grow))
            totals.append(total)
            if extra == "timeout":
                timeouts += 1
            elif extra:
                rp.append(extra)
        p95 = sorted(totals)[max(0, int(round(0.95 * len(totals))) - 1)]
        line = "%-34s median %.3f s  p95 %.3f s  worst %.3f s  TimeoutError %d/%d" % (
            name, statistics.median(totals), p95, max(totals), timeouts, a.repeat)
        if rp:
            line += "  restore worst %.3f s  persist worst %.3f s (fsync'd writes %.3f s)  complete %s" % (
                max(r[0] for r in rp), max(r[1] for r in rp), max(r[3] for r in rp), all(r[2] for r in rp))
        print(line)

    try:
        scenario("nothing new (fast path)", lambda i: [], lambda g: None)
        scenario("one line on main", lambda i: [main_path], lambda g: [main_path])
        scenario("one line on one subagent", lambda i: [subs[i]], lambda g: [g[0]])
        scenario("one line on main + 8 subagents", lambda i: [main_path] + subs[100 + 8 * i:108 + 8 * i],
                 lambda g: [main_path])
        scenario("one line on main + 15 subagents", lambda i: [main_path] + subs[600 + 15 * i:615 + 15 * i],
                 lambda g: [main_path])  # 16 files: exactly the per-call cap, so no backlog builds
        if sharded:  # a cold catch-up (an upgrade, or a lost index): every file from 0, as a hook drives it
            cold = os.path.join(data, "cold.json")
            totals, calls = [], 0
            while calls < 2000:
                calls += 1
                t0 = time.monotonic()
                try:
                    st = T.update_state(cold, main_path, deadline_at=t0 + 3.0)
                except TimeoutError:
                    totals.append(time.monotonic() - t0)
                    continue
                st.summarize(paths=[main_path])
                ok = T.mark_reported(cold, st)
                totals.append(time.monotonic() - t0)
                if ok:
                    break
            p95 = sorted(totals)[max(0, int(round(0.95 * len(totals))) - 1)]
            print("%-34s %d calls  median %.3f s  p95 %.3f s  worst %.3f s" % (
                "cold catch-up", calls, statistics.median(totals), p95, max(totals)))
    finally:
        stop.set()
        for p in procs:
            p.join(timeout=5)
            if p.is_alive():
                p.terminate()


if __name__ == "__main__":
    main()
