"""Santa's Durable Workshop: API + 3D control room.

Run locally:   uv run diagrid dev run -f dev.yaml --project santas-workshop --approve
Run hosted:    uvicorn main:app  (with DAPR_GRPC_ENDPOINT / DAPR_HTTP_ENDPOINT / DAPR_API_TOKEN / APP_ID set)
"""

import json
import logging
import os
import threading
import time
import uuid

from dapr.ext.workflow import DaprWorkflowClient, WorkflowRuntime
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import workshop

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("main")

# Optional: hold the restarted worker down for a few seconds so the outage is visible in the
# demo (Cloud Run restarts a killed container in ~2s). Work is NOT lost while it's down.
BOOT_DELAY = float(os.environ.get("BOOT_DELAY", "0"))
if BOOT_DELAY:
    logger.info(f"Simulating slow restart: booting in {BOOT_DELAY}s")
    time.sleep(BOOT_DELAY)

runtime = WorkflowRuntime()
runtime.register_workflow(workshop.build_toy)
for fn in workshop.ACTIVITIES.values():
    runtime.register_activity(fn)
runtime.start()
client = DaprWorkflowClient()

logger.info(f"=== Workshop worker booted: boot={workshop.BOOT_ID} ===")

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


def toy_id(shift: str, i: int) -> str:
    return f"{shift}-toy-{i}"


@app.post("/api/shift")
def start_shift(req: ShiftRequest):
    n = max(1, min(req.toys, len(workshop.LETTERS)))
    shift = "shift-" + uuid.uuid4().hex[:6]
    for i in range(n):
        letter = workshop.LETTERS[i]
        order = {"serial": f"RB-{shift[-4:].upper()}-{i + 1:02d}", "child": letter["child"],
                 "city": letter["city"], "letter": letter["text"], "delay": i * 6 * workshop.SPEED}
        client.schedule_new_workflow(workflow=workshop.build_toy, input=order,
                                     instance_id=toy_id(shift, i))
    logger.info(f"Started {shift} with {n} toys")
    return {"shift": shift, "toys": n}


@app.get("/api/shift/{shift}")
def shift_status(shift: str, toys: int = 4):
    out = []
    for i in range(toys):
        iid = toy_id(shift, i)
        try:
            st = client.get_workflow_state(instance_id=iid)
        except Exception as e:  # noqa: BLE001
            out.append({"id": iid, "error": str(e)})
            continue
        if not st:
            out.append({"id": iid, "missing": True})
            continue
        status = st.runtime_status.name if hasattr(st.runtime_status, "name") else str(st.runtime_status)
        custom = json.loads(st.serialized_custom_status) if st.serialized_custom_status else None
        out.append({"id": iid, "runtime": status, "progress": custom})
    return {"shift": shift, "boot": workshop.BOOT_ID, "toys": out}


@app.post("/api/kill")
def kill():
    """Simulate a hard worker crash (like SIGKILL / a pod killer). Demo only."""
    logger.warning(f">>> KILL requested: boot {workshop.BOOT_ID} is going down NOW")
    threading.Timer(0.3, lambda: os._exit(1)).start()
    return JSONResponse({"killed": workshop.BOOT_ID})
