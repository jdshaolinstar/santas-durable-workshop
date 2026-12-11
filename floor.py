"""The factory floor: physical reality, recorded in Neo4j.

Workflows can be replayed; the physical world cannot. A chassis that was welded stays
welded, paint that was sprayed stays sprayed, and a firmware flash that was interrupted
leaves a half-written chip. This module records every physical action both lines take as
a genealogy graph in Neo4j (Aura), which is also what powers the recall query:

  (:Shift)<-[:IN]-(:Order)-[:BUILT]->(:Unit)-[:PAINTED_WITH]->(:Lot)
  (:Decision)-[:FOR]->(:Order)      every letter-agent call (each one costs tokens)
  (:Boot)                           every worker process that ever ran
"""

import json
import logging
import os
import time

from neo4j import GraphDatabase

logger = logging.getLogger("floor")

_driver = None
HOST = os.environ.get("INSTANCE_NAME", "local")


def _load_dotenv():
    path = os.path.join(os.path.dirname(__file__), ".env")
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        if line.startswith("NEO4J_") and "=" in line:
            k, v = line.strip().split("=", 1)
            os.environ.setdefault(k, v)


def driver():
    global _driver
    if _driver is None:
        _load_dotenv()
        _driver = GraphDatabase.driver(
            os.environ["NEO4J_URI"],
            auth=(os.environ.get("NEO4J_USERNAME", "neo4j"), os.environ["NEO4J_PASSWORD"]),
        )
    return _driver


def q(cypher: str, **params):
    records, _, _ = driver().execute_query(cypher, params, database_=os.environ.get("NEO4J_DATABASE", "neo4j"))
    return [r.data() for r in records]


def setup():
    for stmt in [
        "CREATE CONSTRAINT unit_serial IF NOT EXISTS FOR (u:Unit) REQUIRE u.serial IS UNIQUE",
        "CREATE CONSTRAINT order_key IF NOT EXISTS FOR (o:Order) REQUIRE o.key IS UNIQUE",
        "CREATE CONSTRAINT shift_id IF NOT EXISTS FOR (s:Shift) REQUIRE s.id IS UNIQUE",
    ]:
        try:
            q(stmt)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"constraint: {e}")


def record_boot(boot: str):
    q("CREATE (:Boot {id:$b, host:$h, at:$t})", b=boot, h=HOST, t=time.time())


# ── shifts & orders ──────────────────────────────────────────────────────────

def create_shift(shift: str, boot: str):
    q("MERGE (s:Shift {id:$s}) ON CREATE SET s.started=$t, s.boot=$b, s.host=$h",
      s=shift, t=time.time(), b=boot, h=HOST)


def order_key(shift, line, idx):
    return f"{shift}:{line}:{idx}"


def create_order(shift, line, idx, child, letter):
    q("""MATCH (s:Shift {id:$s})
         MERGE (o:Order {key:$k}) ON CREATE SET o.shift=$s, o.line=$l, o.idx=$i, o.child=$c,
               o.letter=$letter, o.status='pending'
         MERGE (o)-[:IN]->(s)""",
      s=shift, k=order_key(shift, line, idx), l=line, i=idx, c=child, letter=letter)


def order_stage(key, stage):
    q("MATCH (o:Order {key:$k}) SET o.stage=$st", k=key, st=stage)


def deliver_order(key):
    q("MATCH (o:Order {key:$k}) SET o.status='delivered'", k=key)


def record_decision(key, spec, boot):
    q("""MATCH (o:Order {key:$k})
         CREATE (d:Decision {color:$c, personality:$p, boot:$b, at:$t})-[:FOR]->(o)""",
      k=key, c=spec["color"], p=spec["personality"], b=boot, t=time.time())


# ── units (physical robots) ──────────────────────────────────────────────────

UNIT_FIELDS = ("serial", "line", "shift", "order_key", "child", "station", "state", "colors",
               "fw_child", "fw_personality", "fw_image", "flash", "boots", "defects", "updated")


def ensure_unit(serial, shift, line, key, child, boot):
    """MERGE: calling it twice for the same serial is a no-op (idempotent)."""
    q("""MATCH (o:Order {key:$k})
         MERGE (u:Unit {serial:$serial})
         ON CREATE SET u.shift=$s, u.line=$l, u.order_key=$k, u.child=$c, u.station='chassis',
             u.state='working', u.colors=[], u.flash='none', u.boots='{}', u.defects=[],
             u.created=$t, u.updated=$t, u.built_by=$b
         MERGE (o)-[:BUILT]->(u)""",
      serial=serial, s=shift, l=line, k=key, c=child, t=time.time(), b=boot)


def get_unit(serial):
    r = q("MATCH (u:Unit {serial:$s}) RETURN u", s=serial)
    return r[0]["u"] if r else None


def set_station(serial, station, state, boot):
    u = get_unit(serial)
    boots = json.loads(u.get("boots") or "{}") if u else {}
    if state == "done":
        boots[station] = boot
    q("MATCH (u:Unit {serial:$s}) SET u.station=$st, u.state=$state, u.boots=$b, u.updated=$t",
      s=serial, st=station, state=state, b=json.dumps(boots), t=time.time())


def paint(serial, color, shift, idempotent: bool):
    lot = f"LOT-{color.upper()}-{shift[-4:].upper()}"
    u = get_unit(serial)
    colors = list(u.get("colors") or [])
    if idempotent and colors and colors[-1] == color:
        pass  # already painted this colour: nothing to do
    else:
        colors.append(color)
    q("""MATCH (u:Unit {serial:$s}) SET u.colors=$c, u.updated=$t
         MERGE (l:Lot {id:$lot}) ON CREATE SET l.color=$color, l.shift=$shift
         MERGE (u)-[:PAINTED_WITH]->(l)""",
      s=serial, c=colors, t=time.time(), lot=lot, color=color, shift=shift)
    return lot, colors


def flash_start(serial, image, child, personality):
    """The bootloader records the image hash when a flash starts. Resuming an interrupted
    flash only works with the SAME image; a different image bricks the chip."""
    u = get_unit(serial)
    if u and u.get("flash") == "started" and u.get("fw_image") != image:
        q("MATCH (u:Unit {serial:$s}) SET u.flash='bricked', u.state='bricked', u.updated=$t, "
          "u.defects = u.defects + ['bricked: interrupted flash resumed with a different image']",
          s=serial, t=time.time())
        return False
    q("""MATCH (u:Unit {serial:$s}) SET u.flash='started', u.fw_image=$img, u.fw_child=$c,
         u.fw_personality=$p, u.updated=$t""", s=serial, img=image, c=child, p=personality, t=time.time())
    return True


def flash_finish(serial):
    q("MATCH (u:Unit {serial:$s}) SET u.flash='ok', u.updated=$t", s=serial, t=time.time())


def set_unit(serial, **props):
    sets = ", ".join(f"u.{k}=${k}" for k in props)
    q(f"MATCH (u:Unit {{serial:$serial}}) SET {sets}, u.updated=$t", serial=serial, t=time.time(), **props)


def add_defect(serial, text):
    q("MATCH (u:Unit {serial:$s}) SET u.defects = u.defects + [$d]", s=serial, d=text)


def reassign(serial, key, child):
    q("""MATCH (u:Unit {serial:$s}) OPTIONAL MATCH (:Order)-[r:BUILT]->(u) DELETE r
         WITH u MATCH (o:Order {key:$k}) MERGE (o)-[:BUILT]->(u) SET u.order_key=$k, u.child=$c""",
      s=serial, k=key, c=child)


# ── queries for recovery, UI, history, recall ────────────────────────────────

def pending_plain_orders(max_age_s=1800):
    return q("""MATCH (o:Order {line:'plain', status:'pending'})-[:IN]->(s:Shift)
                WHERE s.host=$h AND s.started > $since
                RETURN o.key AS key, o.shift AS shift, o.idx AS idx, o.child AS child, o.letter AS letter
                ORDER BY o.shift, o.idx""", h=HOST, since=time.time() - max_age_s)


def wip_plain_units(shift):
    return q("""MATCH (u:Unit {line:'plain', shift:$s})
                WHERE NOT u.state IN ['shipped','scrapped','bricked']
                RETURN u ORDER BY u.updated DESC""", s=shift)


def snapshot(shift):
    units = [r["u"] for r in q("MATCH (u:Unit {shift:$s}) RETURN u ORDER BY u.created", s=shift)]
    orders = q("""MATCH (o:Order {shift:$s}) OPTIONAL MATCH (d:Decision)-[:FOR]->(o)
                  WITH o, d ORDER BY d.at
                  RETURN o.key AS key, o.line AS line, o.idx AS idx, o.child AS child, o.status AS status, o.stage AS stage,
                         collect({color:d.color, personality:d.personality, boot:d.boot}) AS decisions
                  ORDER BY o.idx""", s=shift)
    lines = {}
    for line in ("durable", "plain"):
        lu = [u for u in units if u["line"] == line]
        lo = [o for o in orders if o["line"] == line]
        for u in lu:
            u["boots"] = json.loads(u.get("boots") or "{}")
        calls = sum(len([d for d in o["decisions"] if d.get("color")]) for o in lo)
        shipped = [u for u in lu if u["state"] == "shipped"]
        lines[line] = {
            "orders": lo,
            "units": lu,
            "score": {
                "orders": len(lo),
                "delivered_ok": len([u for u in shipped if not u.get("defects")]),
                "delivered_bad": len([u for u in shipped if u.get("defects")]),
                "scrapped": len([u for u in lu if u["state"] in ("scrapped", "bricked")]),
                "units_built": len(lu),
                "agent_calls": calls,
                "wasted_calls": max(0, calls - len(lo)),
                "repaints": sum(max(0, len(u.get("colors") or []) - 1) for u in lu),
            },
        }
    return lines


def shifts(limit=12):
    return q("""MATCH (s:Shift) WHERE s.host=$h
                OPTIONAL MATCH (o:Order)-[:IN]->(s)
                WITH s, count(o) AS orders, sum(CASE WHEN o.status='delivered' THEN 1 ELSE 0 END) AS delivered
                RETURN s.id AS id, s.started AS started, orders, delivered
                ORDER BY s.started DESC LIMIT $n""", h=HOST, n=limit)


RECALL_CYPHER = """MATCH (l:Lot {id:$lot})<-[:PAINTED_WITH]-(u:Unit)
OPTIONAL MATCH (o:Order)-[:BUILT]->(u)
RETURN u.serial AS serial, u.line AS line, coalesce(o.child, u.child) AS child, u.state AS state
ORDER BY line, child"""


def lots(shift):
    return q("MATCH (l:Lot {shift:$s})<-[:PAINTED_WITH]-(u:Unit) RETURN l.id AS id, l.color AS color, count(u) AS units ORDER BY id", s=shift)


def recall(lot):
    return q(RECALL_CYPHER, lot=lot)
