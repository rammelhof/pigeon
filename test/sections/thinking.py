"""Section 4d3: the silent progress ack + where pi's thinking goes.
Every room's messaging goes through the signed Talk bot API only: when
pi starts, the bot posts one short SILENT ack (robot + ear, no
notification — reactions would notify the room on every change); after
the run, only the answer is posted — pi's thinking is saved to the
room folder for the !thinking command, never posted on its own. A
failed ack post must not break the run.
"""
import io
import json
import os
import subprocess
import sys

import nc_stub
from harness import (BOTS_TEST, check, new_payload, signed_webhook,
                     wait_room_done)
from pigeon.indicator import ACK


def _silents(since):
    """(message, silent) for the bot API posts since index `since` —
    received and bot_silent are appended together, so they align."""
    return [(m, s)
            for (r1, m), (r2, s) in zip(nc_stub.H.received[since:],
                                        nc_stub.H.bot_silent[since:])
            if r1 == r2]


def run():
    rec_before = len(nc_stub.H.received)
    s, body = signed_webhook("bot1", new_payload("think out loud",
                                                 room_token="bubrm0001",
                                                 room_name="Bubble Room"))
    check("thinking msg 202", s == 202, str(s))
    t = wait_room_done("bot1/rooms/bubble-room")
    check("thinking task done", bool(t) and t["status"] == "done", str(t))
    posts = [m for room, m in nc_stub.H.received[rec_before:]
             if room == "bubrm0001"]
    check("silent ack when pi starts, then the answer — nothing else "
          "(no thinking quote)",
          len(posts) == 2 and posts[0] == ACK
          and "hello from fake pi" in posts[1], str(posts))
    check("ack posted silent (no notification), answer not silent",
          [x for x in _silents(rec_before) if x[0] == ACK]
          == [(ACK, True)] and (ACK, False) not in _silents(rec_before),
          str(_silents(rec_before)))
    think_file = os.path.join(
        BOTS_TEST, "bot1", "rooms", "bubble-room", "last-thinking.md")
    check("thinking saved to the room folder instead of being posted",
          os.path.isfile(think_file)
          and "step one" in open(think_file).read(), "missing")

    # fail-soft: the ack post failing (Talk down/older version) must not
    # break the run — the ack is dropped quietly, the answer still posts
    nc_stub.H.post_fail = ACK
    rec2 = len(nc_stub.H.received)
    s, body = signed_webhook("bot1", new_payload("no ack here",
                                                 room_token="bubrm0002",
                                                 room_name="NoAck"))
    t = wait_room_done("bot1/rooms/noack")
    nc_stub.H.post_fail = ""
    check("task done when the ack post fails",
          bool(t) and t["status"] == "done", str(t))
    posts2 = [m for room, m in nc_stub.H.received[rec2:]
              if room == "bubrm0002"]
    check("answer still posted when the ack post fails",
          posts2 == ["hello from fake pi"], str(posts2))

    # 4d4. regression: the authoritative message_end thinking block must
    # REPLACE the streamed blocks, not append another copy of them. The
    # fake pi always emits the GOOD stream, so this drives the collection
    # loop with its own stream (subprocess.Popen is swapped out).
    from pigeon import pi as pi_mod
    from pigeon import tasks as tasks_mod
    from pigeon.room import handle_thinking_command, save_thinking

    def _collect(stream):
        """Drive the pi thinking-collection loop with an injected stream,
        returning (task, answer, thinking)."""
        ws = os.path.join(BOTS_TEST, "bot1", "rooms", "collect-room",
                          "workspace")
        task = {"id": "collect", "message": "think out loud",
                "session_id": "s1", "cwd": ws, "bot": "bot1",
                "room_id": "bubrm0001", "mode": "", "workspace": ws,
                "_last_message_end": {}, "_thinking": [],
                "_thinking_streamed": set()}

        class FakeProc:
            def __init__(self, stream):
                self.returncode = 0
                self._done = False
                self.stdout = iter(stream)
                self.stderr = io.StringIO()
            def wait(self):
                self._done = True
                return self.returncode
            def poll(self):
                return self.returncode if self._done else None
            def kill(self):
                self.returncode = 137
                self._done = True

        orig = subprocess.Popen
        subprocess.Popen = lambda *a, **k: FakeProc(stream)
        try:
            answer, thinking = pi_mod.run_pi_once(task)
            return task, answer, thinking
        finally:
            subprocess.Popen = orig

    # streamed deltas + thinking_end content, then the authoritative
    # message_end block whose text differs from the streamed blocks
    # (a real pi stream: the streamed block 0 is a prefix of the final
    # text, so a naive dedup would append a third copy)
    stream = [
        json.dumps({"type": "session_header", "id": "f1", "version": "1"}),
        json.dumps({"type": "message_update",
                    "assistantMessageEvent": {"type": "thinking_start",
                                              "contentIndex": 0}}),
        json.dumps({"type": "message_update",
                    "assistantMessageEvent": {"type": "thinking_delta",
                                              "contentIndex": 0,
                                              "delta": "step one\n"}}),
        json.dumps({"type": "message_update",
                    "assistantMessageEvent": {"type": "thinking_delta",
                                              "contentIndex": 0,
                                              "delta": "step two"}}),
        json.dumps({"type": "message_update",
                    "assistantMessageEvent": {"type": "thinking_end",
                                              "contentIndex": 0,
                                              "content": "step one\nstep two"}}),
        json.dumps({"type": "message_update",
                    "assistantMessageEvent": {"type": "thinking_start",
                                              "contentIndex": 1}}),
        json.dumps({"type": "message_update",
                    "assistantMessageEvent": {"type": "thinking_delta",
                                              "contentIndex": 1,
                                              "delta": "step three\n"}}),
        json.dumps({"type": "message_update",
                    "assistantMessageEvent": {"type": "thinking_end",
                                              "contentIndex": 1,
                                              "content": "step three"}}),
        json.dumps({"type": "message_end",
                    "message": {"role": "assistant",
                                "content": [
                                    {"type": "thinking",
                                     "thinking": "step one\nstep two\n"
                                                 "step three"},
                                    {"type": "text",
                                     "text": "hello from fake pi"}],
                                "stopReason": "stop"}}),
        json.dumps({"type": "agent_settled", "aborted": False}),
    ]

    task, answer, thinking = _collect(stream)
    check("!thinking: message_end replaces the streamed blocks, it does "
          "not append a third copy",
          thinking == "step one\nstep two\nstep three", str(thinking))
    check("!thinking: streamed blocks dropped once replaced",
          task["_thinking"] == ["step one\nstep two\nstep three"],
          str(task["_thinking"]))
    # every output line during the run refreshes _last_active, so a run
    # that is only emitting thinking stays alive past the PI_TIMEOUT that
    # was measured from job start — the timeout only fires on silence. The
    # harness uses PI_TIMEOUT=3, so use relative timestamps.
    running_proc = object()  # a truthy proc => the "kill" branch
    running = {"started_at": 0.0, "_last_active": 1.0, "proc": running_proc}
    check("!thinking: a recent _last_active keeps a running pi alive",
          tasks_mod._timeout_action(running, 2.0) == "none",
          str(tasks_mod._timeout_action(running, 2.0)))
    check("!thinking: silence past PI_TIMEOUT kills the running pi",
          tasks_mod._timeout_action(running, 4.5) == "kill",
          str(tasks_mod._timeout_action(running, 4.5)))
    stuck = {"started_at": 0.0, "_last_active": None, "proc": None}
    check("!thinking: a stuck task (no proc) still times out",
          tasks_mod._timeout_action(stuck, 34.0) == "fail",
          str(tasks_mod._timeout_action(stuck, 34.0)))

    # the collected reasoning is what !thinking posts back to the room
    think_cwd = os.path.join(BOTS_TEST, "bot1", "rooms", "collect-room")
    os.makedirs(think_cwd, exist_ok=True)
    save_thinking(think_cwd, thinking)
    think_file = os.path.join(think_cwd, "last-thinking.md")
    check("!thinking: the saved file holds the collected reasoning",
          open(think_file).read() == "step one\nstep two\nstep three",
          str(open(think_file).read()))

    # and the command returns it, quoted
    reply = handle_thinking_command("!thinking", think_cwd)
    check("!thinking: the command returns the collected reasoning",
          reply is not None and "step three" in reply
          and "> step one\n> step two\n> step three" in reply,
          str(reply))
