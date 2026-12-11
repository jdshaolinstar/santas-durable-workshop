"""
Santa's Durable Workshop: the DURABLE line.

Every toy is one durable Diagrid (Dapr) workflow and every station is an agent *activity*.
Diagrid records each activity's result, so if the worker dies mid-line the restarted worker
resumes every toy at the exact station it was on: finished stations are not re-run, and the
letter agent's decision is replayed from history instead of being made again.

Physical actions are written to the factory floor (Neo4j) idempotently, keyed by serial.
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

import floor

logger = logging.getLogger("workshop")

# A fresh id every time the worker process boots. Every station stamps the boot that did the
# work, so the UI can prove which work happened before and after a crash.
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
SECONDS = {s: secs for s, _, secs in STATIONS}

COLORS = ["red", "green", "blue", "gold", "purple", "silver"]
PERSONALITIES = ["brave", "silly", "curious", "gentle", "sporty", "sleepy"]

LETTERS = [
    {"child": "Maya", "city": "Oakland", "text": "Dear Santa, I want a robot friend who loves space!"},
    {"child": "Leo", "city": "Austin", "text": "Can I have a robot that tells jokes? Thank you Santa."},
    {"child": "Priya", "city": "Seattle", "text": "Please bring a robot that helps me with dinosaurs."},
    {"child": "Sam", "city": "Denver", "text": "I would like a robot buddy for soccer practice!"},
    {"child": "Aiko", "city": "San Jose", "text": "A robot that can sing me to sleep please."},
    {"child": "Mateo", "city": "Phoenix", "text": "Robot that dances!!! and is green maybe."},
]


def decide_spec(child: str) -> dict:
    """The letter agent's decision. Deliberately NON-deterministic, standing in for an LLM call:
    ask twice and you may get a different answer. (No model is called in this demo; swap this
    body for a CrewAI / LLM call and nothing else changes.)"""
    return {"color": random.choice(COLORS), "personality": random.choice(PERSONALITIES),
            "greeting": f"Hi {child}!"}


def firmware_image(serial: str, child: str, spec: dict) -> str:
    blob = json.dumps({"serial": serial, "child": child, "spec": spec}, sort_keys=True)
    return "FW-" + hashlib.sha256(blob.encode()).hexdigest()[:8].upper()


def sleep_station(station):
    time.sleep(SECONDS[station] * SPEED)


# ── Durable station agents (activities) ──────────────────────────────────────

def letter_agent(ctx: WorkflowActivityContext, o: dict) -> dict:
    floor.order_stage(o["key"], "letter")
    sleep_station("letter")
    spec = decide_spec(o["child"])
    floor.record_decision(o["key"], spec, BOOT_ID)
    logger.info(f"[{BOOT_ID}] durable {o['child']}: letter agent decided {spec}")
    return {"spec": spec, "boot": BOOT_ID}


def chassis_bot(ctx: WorkflowActivityContext, o: dict) -> dict:
    floor.ensure_unit(o["serial"], o["shift"], "durable", o["key"], o["child"], BOOT_ID)  # MERGE
    floor.set_station(o["serial"], "chassis", "working", BOOT_ID)
    sleep_station("chassis")
    floor.set_station(o["serial"], "chassis", "done", BOOT_ID)
    return {"boot": BOOT_ID}


def paint_booth(ctx: WorkflowActivityContext, o: dict) -> dict:
    floor.set_station(o["serial"], "paint", "working", BOOT_ID)
    # paint goes on as soon as the spray starts; idempotent: same colour again is a no-op
    lot, _ = floor.paint(o["serial"], o["spec"]["color"], o["shift"], idempotent=True)
    sleep_station("paint")
    floor.set_station(o["serial"], "paint", "done", BOOT_ID)
    return {"boot": BOOT_ID, "lot": lot}


def firmware_flash(ctx: WorkflowActivityContext, o: dict) -> dict:
    """Idempotent: the image depends only on (serial, child, recorded spec), so a flash
    interrupted by a crash is resumed with the identical image."""
    image = firmware_image(o["serial"], o["child"], o["spec"])
    floor.set_station(o["serial"], "firmware", "working", BOOT_ID)
    floor.flash_start(o["serial"], image, o["child"], o["spec"]["personality"])
    sleep_station("firmware")
    floor.flash_finish(o["serial"])
    floor.set_station(o["serial"], "firmware", "done", BOOT_ID)
    return {"boot": BOOT_ID, "image": image}


def qa_voice_check(ctx: WorkflowActivityContext, o: dict) -> dict:
    floor.set_station(o["serial"], "qa", "working", BOOT_ID)
    sleep_station("qa")
    u = floor.get_unit(o["serial"])
    ok = (u.get("fw_child") == o["child"] and (u.get("colors") or [None])[-1] == o["spec"]["color"]
          and u.get("fw_personality") == o["spec"]["personality"])
    if not ok:
        floor.add_defect(o["serial"], "QA: unit does not match the order")
    floor.set_station(o["serial"], "qa", "done", BOOT_ID)
    return {"boot": BOOT_ID, "pass": ok}


def gift_wrap(ctx: WorkflowActivityContext, o: dict) -> dict:
    floor.set_station(o["serial"], "wrap", "working", BOOT_ID)
    sleep_station("wrap")
    floor.set_station(o["serial"], "wrap", "done", BOOT_ID)
    return {"boot": BOOT_ID}


def sleigh_loader(ctx: WorkflowActivityContext, o: dict) -> dict:
    floor.set_station(o["serial"], "sleigh", "working", BOOT_ID)
    sleep_station("sleigh")
    floor.set_station(o["serial"], "sleigh", "done", BOOT_ID)
    floor.set_unit(o["serial"], state="shipped")
    floor.deliver_order(o["key"])
    return {"boot": BOOT_ID}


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
    progress = {"serial": order["serial"], "child": order["child"], "station": "queued", "done": {}}
    ctx.set_custom_status(json.dumps(progress))
    if order.get("delay", 0) > 0:  # stagger onto the conveyor with a durable timer
        yield ctx.create_timer(timedelta(seconds=order["delay"]))

    for station, _label, _secs in STATIONS:
        progress["station"] = station
        ctx.set_custom_status(json.dumps(progress))
        result = yield ctx.call_activity(ACTIVITIES[station], input=order)
        if station == "letter":
            order = {**order, "spec": result["spec"]}
            progress["spec"] = result["spec"]
        progress["done"][station] = result.get("boot")
        ctx.set_custom_status(json.dumps(progress))

    progress["station"] = "delivered"
    ctx.set_custom_status(json.dumps(progress))
    return progress
