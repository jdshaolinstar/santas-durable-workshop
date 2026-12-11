"""
The PLAIN line: the same station agents, WITHOUT durable execution.

Progress lives in the worker's memory (threads). The only thing that survives a crash is the
order queue ("which orders aren't delivered yet") and the physical floor. On restart it does
what a typical, reasonable-looking agent app does:

  * re-runs the letter agent for every unfinished order: a new decision, and tokens paid again
  * grabs work-in-progress units off the floor (LIFO tote stack) instead of tracking ownership
  * resumes an interrupted firmware flash with the NEW image: the bootloader bricks the chip
  * skips flashing a unit that "already has firmware", even if it's someone else's firmware
  * repaints over the old colour, giving a two-tone robot
  * a naive QA check ("does it talk?") ships the mistakes to children

When nothing goes wrong, it produces exactly the same correct toys as the durable line.
"""

import logging
import threading
import time
import uuid

import floor
import workshop as ws

logger = logging.getLogger("plain")


def _serial(shift, idx, n):
    return f"PL-{shift[-4:].upper()}-{idx + 1:02d}" + (f"-R{n}" if n else "")


def _next_serial(shift, idx):
    base = _serial(shift, idx, 0)
    if floor.get_unit(base) is None:
        return base
    return f"{base}-R{uuid.uuid4().hex[:3].upper()}"  # a rebuilt replacement unit


def _station(serial, station, fn=None):
    floor.set_station(serial, station, "working", ws.BOOT_ID)
    ws.sleep_station(station)
    out = fn() if fn else None
    floor.set_station(serial, station, "done", ws.BOOT_ID)
    return out


def _paint(serial, spec, o):
    floor.set_station(serial, "paint", "working", ws.BOOT_ID)
    floor.paint(serial, spec["color"], o["shift"], idempotent=False)  # spray starts immediately
    ws.sleep_station("paint")
    floor.set_station(serial, "paint", "done", ws.BOOT_ID)


def _new_unit(o):
    serial = _next_serial(o["shift"], o["idx"])
    floor.q("""MATCH (o:Order {key:$k})
               CREATE (u:Unit {serial:$serial, shift:$s, line:'plain', order_key:$k, child:$c,
                 station:'chassis', state:'working', colors:[], flash:'none', boots:'{}', defects:[],
                 created:timestamp()/1000.0, updated:timestamp()/1000.0, built_by:$b})
               CREATE (o)-[:BUILT]->(u)""",
            k=o["key"], serial=serial, s=o["shift"], c=o["child"], b=ws.BOOT_ID)
    return serial


def _finish(o, serial, spec, naive_qa=True):
    """Firmware (if needed) → naive QA → wrap → sleigh, then grade what actually shipped."""
    u = floor.get_unit(serial)
    if u.get("flash") == "ok":
        logger.info(f"[{ws.BOOT_ID}] plain {o['child']}: unit {serial} already has firmware, skipping flash")
    else:
        image = ws.firmware_image(serial, o["child"], spec)
        floor.set_station(serial, "firmware", "working", ws.BOOT_ID)
        if not floor.flash_start(serial, image, o["child"], spec["personality"]):
            logger.warning(f"[{ws.BOOT_ID}] plain {o['child']}: {serial} BRICKED, scrapping and rebuilding")
            return False  # caller rebuilds
        ws.sleep_station("firmware")
        floor.flash_finish(serial)
        floor.set_station(serial, "firmware", "done", ws.BOOT_ID)

    _station(serial, "qa")  # naive QA: "does it talk?" yes, ship it
    _station(serial, "wrap")
    _station(serial, "sleigh")

    u = floor.get_unit(serial)
    defects = list(u.get("defects") or [])
    if u.get("fw_child") != o["child"]:
        defects.append(f"wrong name: {o['child']}'s robot says \"Hi {u.get('fw_child')}!\"")
    colors = u.get("colors") or []
    if len(set(colors)) > 1:
        defects.append(f"two-tone paint: {' over '.join(colors)}")
    if colors and colors[-1] != spec["color"]:
        defects.append(f"wrong colour: {colors[-1]}, order says {spec['color']}")
    if u.get("fw_personality") and u.get("fw_personality") != spec["personality"]:
        defects.append(f"personality mismatch: firmware {u.get('fw_personality')}, order {spec['personality']}")
    floor.set_unit(serial, state="shipped", defects=defects)
    floor.deliver_order(o["key"])
    return True


def run_fresh(o, delay):
    time.sleep(delay)
    floor.order_stage(o["key"], "letter")
    ws.sleep_station("letter")
    spec = ws.decide_spec(o["child"])  # decision lives only in this thread's memory
    floor.record_decision(o["key"], spec, ws.BOOT_ID)
    serial = _new_unit(o)
    _station(serial, "chassis")
    _paint(serial, spec, o)
    while not _finish(o, serial, spec):
        floor.set_unit(serial, state="bricked")
        serial = _new_unit(o)
        _station(serial, "chassis")
        _paint(serial, spec, o)


def run_recovered(o, unit, delay):
    """What a typical app does after a restart: start the order over, reusing what's on the floor."""
    time.sleep(delay)
    floor.order_stage(o["key"], "letter")
    ws.sleep_station("letter")
    spec = ws.decide_spec(o["child"])  # re-decided: the old decision died with the process
    floor.record_decision(o["key"], spec, ws.BOOT_ID)
    logger.info(f"[{ws.BOOT_ID}] plain {o['child']}: letter agent re-decided {spec}")

    if unit:
        serial = unit["serial"]
        floor.reassign(serial, o["key"], o["child"])
        if unit.get("flash") == "started":
            # resume the interrupted flash, with the image for the NEW decision
            if not floor.flash_start(serial, ws.firmware_image(serial, o["child"], spec), o["child"], spec["personality"]):
                floor.set_unit(serial, state="bricked")
                unit = None
    if not unit:
        serial = _new_unit(o)
        _station(serial, "chassis")
    _paint(serial, spec, o)
    while not _finish(o, serial, spec):
        floor.set_unit(serial, state="bricked")
        serial = _new_unit(o)
        _station(serial, "chassis")
        _paint(serial, spec, o)


def _spawn(fn, *args):
    def safe():
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001
            logger.exception(f"plain line thread failed: {e}")
    threading.Thread(target=safe, daemon=True).start()


def start(shift, orders, stagger):
    for i, o in enumerate(orders):
        _spawn(run_fresh, o, i * stagger)


def recover():
    """Called once at boot: restart every unfinished plain order, the 'typical' way."""
    try:
        pending = floor.pending_plain_orders()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"plain recovery skipped: {e}")
        return
    by_shift = {}
    for o in pending:
        by_shift.setdefault(o["shift"], []).append(o)
    for shift, orders in by_shift.items():
        wip = [r["u"] for r in floor.wip_plain_units(shift)]  # LIFO: most recently touched first
        logger.warning(f"[{ws.BOOT_ID}] plain line recovering {shift}: {len(orders)} unfinished orders, "
                       f"{len(wip)} WIP units on the floor; restarting orders from the top")
        for i, o in enumerate(orders):
            unit = wip.pop(0) if wip else None
            _spawn(run_recovered, o, unit, i * 1.5)
        for leftover in wip:
            floor.set_unit(leftover["serial"], state="scrapped")
            floor.add_defect(leftover["serial"], "orphaned work-in-progress: scrapped")
