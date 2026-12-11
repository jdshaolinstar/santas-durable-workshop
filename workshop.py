"""
Santa's Durable Workshop: an autonomous toy assembly line where every station is an
agent, and every toy is one durable Diagrid (Dapr) workflow.

Each station is a workflow *activity*. Diagrid records each activity's result, so if the
worker process dies mid-line, the restarted worker resumes every toy at the exact station
it was on. Stations that already finished are NOT re-run, and decisions already made
(like the letter agent's choice of colour and personality) are replayed from the record
instead of being made again.
"""

import hashlib
import json
import logging
import os
import random
import time
import uuid
from datetime import timedelta

from dapr.ext.workflow import DaprWorkflowContext, WorkflowActivityContext

logger = logging.getLogger("workshop")

# A fresh id every time the worker process boots. Every activity stamps its result with
# the boot that ran it, so the UI can prove which work happened before and after a crash.
BOOT_ID = uuid.uuid4().hex[:6]
BOOTED_AT = time.time()

SPEED = float(os.environ.get("LINE_SPEED", "1.0"))  # <1 = faster line

STATIONS = [
    # id, label, seconds
    ("letter", "Letter Agent", 3),
    ("chassis", "Chassis Bot", 4),
    ("paint", "Paint Booth", 4),
    ("firmware", "Firmware Flash", 9),
    ("qa", "QA Voice Check", 3),
    ("wrap", "Gift Wrap", 3),
    ("sleigh", "Sleigh Loader", 2),
]

COLORS = ["red", "green", "blue", "gold", "purple", "silver"]
PERSONALITIES = ["brave", "silly", "curious", "gentle", "sporty", "sleepy"]

LETTERS = [
    {"child": "Maya", "city": "Oakland", "text": "Dear Santa, I want a robot friend who loves space!"},
    {"child": "Leo", "city": "Austin", "text": "Can I have a robot that tells jokes? Thank you Santa."},
    {"child": "Priya", "city": "Seattle", "text": "Please bring a robot that helps me with dinosaurs."},
    {"child": "Sam", "city": "Denver", "text": "I would like a robot buddy for soccer practice!"},
    {"child": "Aiko", "city": "San Jose", "text": "A robot that can sing me to sleep please."},
    {"child": "Mateo", "city": "Phoenix", "text": "Robot that dances!!! and is green maybe."},
    {"child": "Zara", "city": "Chicago", "text": "I want a robot to explore the backyard with."},
    {"child": "Noah", "city": "Boston", "text": "Dear Santa, a robot that can read stories."},
]


def _work(station: str, order: dict) -> dict:
    seconds = dict((s[0], s[2]) for s in STATIONS)[station] * SPEED
    logger.info(f"[{BOOT_ID}] {order['serial']} {station}: working ~{seconds:.0f}s")
    time.sleep(seconds)
    return {"station": station, "boot": BOOT_ID, "at": time.time()}


# ── Station agents (activities) ───────────────────────────────────────────────

def letter_agent(ctx: WorkflowActivityContext, order: dict) -> dict:
    """Reads the child's letter and DECIDES the toy spec.

    This decision is deliberately non-deterministic (like an LLM call). Without durable
    execution a crash means re-asking, and the toy might be painted blue but flashed
    with a red config. With Diagrid the recorded decision is replayed after a crash.
    """
    r = _work("letter", order)
    r["spec"] = {
        "color": random.choice(COLORS),
        "personality": random.choice(PERSONALITIES),
        "greeting": f"Hi {order['child']}! Merry Christmas!",
    }
    logger.info(f"[{BOOT_ID}] {order['serial']} letter agent decided {r['spec']}")
    return r


def chassis_bot(ctx: WorkflowActivityContext, order: dict) -> dict:
    return _work("chassis", order)


def paint_booth(ctx: WorkflowActivityContext, order: dict) -> dict:
    r = _work("paint", order)
    r["painted"] = order["spec"]["color"]
    return r


def firmware_flash(ctx: WorkflowActivityContext, order: dict) -> dict:
    """Flashes the per-child firmware. Idempotent by design: the image is derived only
    from (serial, recorded spec), so a retried flash after a crash writes the exact same
    bytes to the same serial. It can never pick up another child's config."""
    r = _work("firmware", order)
    image = json.dumps({"serial": order["serial"], "spec": order["spec"]}, sort_keys=True)
    r["image"] = "FW-" + hashlib.sha256(image.encode()).hexdigest()[:10].upper()
    return r


def qa_voice_check(ctx: WorkflowActivityContext, order: dict) -> dict:
    r = _work("qa", order)
    r["said"] = order["spec"]["greeting"]
    r["pass"] = order["child"] in r["said"]
    return r


def gift_wrap(ctx: WorkflowActivityContext, order: dict) -> dict:
    return _work("wrap", order)


def sleigh_loader(ctx: WorkflowActivityContext, order: dict) -> dict:
    return _work("sleigh", order)


ACTIVITIES = {
    "letter": letter_agent,
    "chassis": chassis_bot,
    "paint": paint_booth,
    "firmware": firmware_flash,
    "qa": qa_voice_check,
    "wrap": gift_wrap,
    "sleigh": sleigh_loader,
}


# ── The workflow: one per toy ─────────────────────────────────────────────────

def build_toy(ctx: DaprWorkflowContext, order: dict):
    progress = {"serial": order["serial"], "child": order["child"], "station": "queued",
                "state": "waiting", "done": {}, "spec": None}

    def publish():
        ctx.set_custom_status(json.dumps(progress))

    publish()
    # Stagger toys onto the conveyor. A durable timer: survives crashes too.
    if order.get("delay", 0) > 0:
        yield ctx.create_timer(timedelta(seconds=order["delay"]))

    for station, _label, _secs in STATIONS:
        progress["station"], progress["state"] = station, "working"
        publish()
        result = yield ctx.call_activity(ACTIVITIES[station], input=order)
        if station == "letter":
            order = {**order, "spec": result["spec"]}
            progress["spec"] = result["spec"]
        progress["done"][station] = result
        publish()

    progress["station"], progress["state"] = "delivered", "done"
    publish()
    return progress
