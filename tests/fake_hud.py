#!/usr/bin/python3
"""Stand-in for the HUD in automated tests: answers confirmations from env.

FAKE_HUD_GRANT / FAKE_HUD_DANGER: session | once | allow | deny | none (never answer)
FAKE_HUD_DELAY=seconds: think that long before answering a confirmation.
FAKE_HUD_RESUME=seconds: press Continue that long after a pause.
Every command received is appended to FAKE_HUD_LOG.
"""
import json
import os
import sys
import threading

log_path = os.environ.get("FAKE_HUD_LOG")
out_lock = threading.Lock()


def emit(**event):
    with out_lock:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()


emit(event="ready")
for line in sys.stdin:
    msg = json.loads(line)
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(msg, ensure_ascii=False) + "\n")
    if msg["cmd"] == "confirm":
        answer = os.environ.get("FAKE_HUD_" + msg["kind"].upper(), "deny")
        if answer != "none":
            delay = float(os.environ.get("FAKE_HUD_DELAY", "0"))
            threading.Timer(delay, emit, kwargs={"event": "confirm", "id": msg["id"], "choice": answer}).start()
    elif msg["cmd"] == "state" and msg["state"] == "paused" and os.environ.get("FAKE_HUD_RESUME"):
        threading.Timer(float(os.environ["FAKE_HUD_RESUME"]), lambda: emit(event="resume")).start()
    elif msg["cmd"] == "quit":
        break
