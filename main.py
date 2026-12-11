"""Santa's Durable Workshop: API + 3D control room.

Two identical assembly lines run side by side in ONE worker process:
  * durable: every toy is a Diagrid workflow
  * plain:   the same agents in ordinary threads (no durable execution)
Kill the process and watch how each line comes back.

Run locally:   ./run-local.sh   (or: diagrid dev run -f dev.yaml --project santas-workshop --approve)
Run hosted:    uvicorn main:app  (with DAPR_* env vars from a Diagrid App ID, and NEO4J_* for the floor)
"""

import logging
import os
import threading
import time
import uuid

from dapr.ext.workflow import DaprWorkflowClient, WorkflowRuntime
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import floor
import plain
import workshop

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("main")

# Optional: hold the restarted worker down for a few seconds so the outage is visible in the
# demo (Cloud Run restarts a killed container in ~2s). Work is NOT lost while it's down.
BOOT_DELAY = float(os.environ.get("BOOT_DELAY", "0"))
if BOOT_DELAY:
    logger.info(f"Simulating slow restart: booting in {BOOT_DELAY}s")
    time.sleep(BOOT_DELAY)

floor.setup()
floor.record_boot(workshop.BOOT_ID)

runtime = WorkflowRuntime()
runtime.register_workflow(workshop.build_toy)
for fn in workshop.ACTIVITIES.values():
    runtime.register_activity(fn)
runtime.start()
client = DaprWorkflowClient()

# The plain line has no durable execution: it "recovers" the way a typical app does.
threading.Thread(target=plain.recover, daemon=True).start()

logger.info(f"=== Workshop worker booted: boot={workshop.BOOT_ID} host={floor.HOST} ===")

app = FastAPI(title="Santa's Durable Workshop")
STATIC = os.path.join(os.path.dirname(__file__), "static")


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/api/health")
def health():
    return {"boot": workshop.BOOT_ID, "uptime": round(time.time() - workshop.BOOTED_AT, 1),
            "stations": [{"id": s, "label": l} for s, l, _ in workshop.STATIONS]}


class ShiftRequest(BaseModel):
    toys: int = 4


@app.post("/api/shift")
def start_shift(req: ShiftRequest):
    n = max(1, min(req.toys, len(workshop.LETTERS)))
    shift = "shift-" + uuid.uuid4().hex[:6]
    stagger = 6 * workshop.SPEED
    floor.create_shift(shift, workshop.BOOT_ID)
    plain_orders = []
    for i in range(n):
        letter = workshop.LETTERS[i]
        for line in ("durable", "plain"):
            floor.create_order(shift, line, i, letter["child"], letter["text"])
        key = floor.order_key(shift, "durable", i)
        order = {"serial": f"DU-{shift[-4:].upper()}-{i + 1:02d}", "key": key, "shift": shift, "idx": i,
                 "child": letter["child"], "letter": letter["text"], "delay": i * stagger}
        client.schedule_new_workflow(workflow=workshop.build_toy, input=order, instance_id=f"{shift}-toy-{i}")
        plain_orders.append({"key": floor.order_key(shift, "plain", i), "shift": shift, "idx": i,
                             "child": letter["child"], "letter": letter["text"]})
    plain.start(shift, plain_orders, stagger)
    logger.info(f"Started {shift} with {n} toys on each line")
    return {"shift": shift, "toys": n}


@app.get("/api/shift/{shift}")
def shift_status(shift: str):
    return {"shift": shift, "boot": workshop.BOOT_ID, "lines": floor.snapshot(shift), "lots": floor.lots(shift)}


@app.get("/api/shifts")
def shift_history():
    return {"shifts": floor.shifts()}


@app.get("/api/recall")
def recall(lot: str):
    return {"lot": lot, "cypher": floor.RECALL_CYPHER, "units": floor.recall(lot)}


@app.post("/api/kill")
def kill():
    """Simulate a hard worker crash (like SIGKILL / a pod killer). Demo only."""
    logger.warning(f">>> KILL requested: boot {workshop.BOOT_ID} is going down NOW")
    threading.Timer(0.3, lambda: os._exit(1)).start()
    return JSONResponse({"killed": workshop.BOOT_ID})
