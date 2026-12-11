# 🎄 Santa's Durable Workshop

**An autonomous toy assembly line where every station is an agent, and the line survives a crash.**

### ▶ Live demo: https://santas-durable-workshop-209671788628.us-central1.run.app
Press **Start shift**, wait until a robot is in **Firmware Flash**, then press **☠ Kill worker**. The process really dies; Cloud Run restarts it and Diagrid resumes the line.

Each child's letter to Santa becomes one personalized robot toy: their own colour, personality, and a
firmware image that greets them by name. Every toy is a **durable Diagrid (Dapr) workflow**, and each of
the 7 stations is an agent activity:

`Letter Agent → Chassis Bot → Paint Booth → Firmware Flash → QA Voice Check → Gift Wrap → Sleigh Loader`

A live **Babylon.js 3D control room** shows the line. Press **☠ Kill worker** and the server process really
dies (`os._exit(1)`, like a pod killer). The line freezes, the stalled stations turn red, the platform
restarts the worker, and **Diagrid resumes every toy at the exact station it was on.**

## Why this matters: the failure modes of an agent-run line

| If a station agent dies and you just restart… | What Diagrid does |
|---|---|
| **The line stalls**: every toy in flight is stuck | The new worker picks up every in-flight workflow automatically |
| **Finished work is redone**: chassis rebuilt, parts and tokens burned twice | Completed activities are replayed from history, never re-executed |
| **Decisions change**: the letter agent re-decides, so the toy is painted *blue* but flashed with a *red* config | The agent's recorded decision is replayed, so spec, paint and firmware always agree |
| **Wrong config to the wrong unit**: a naive queue shifts, and Maya's robot says "Hi Leo!" | Each toy is its own workflow instance with a stable ID; firmware is derived only from (serial, recorded spec), so a retried flash is idempotent |

**The proof is on screen:** every station chip is coloured by the worker process (boot id) that did it.
After a kill you'll see pre-crash stations keep worker #1's colour (not redone), and only the
interrupted station and later ones carry worker #2's colour.

## Architecture

```
Browser (Babylon.js control room)
   │  poll /api/shift/{id}, /api/health      ☠ POST /api/kill → os._exit(1)
   ▼
FastAPI + Dapr WorkflowRuntime (one Python process, hosted on Render, auto-restarted on crash)
   │  build_toy workflow per toy: durable timer (stagger) → 7 station activities
   │  ctx.set_custom_status(...) after every step → live progress, stored durably
   ▼
Diagrid Catalyst (managed Dapr workflow engine + state): the source of truth that outlives the process
```

## Run it

```bash
diagrid login
uv sync
./run-local.sh   # or: diagrid dev run -f dev.yaml --project santas-workshop --approve
# open http://localhost:5001 → Start shift → Kill worker during Firmware Flash → re-run the command
```

Hosted on **Google Cloud Run** (min/max 1 instance, always-on CPU): set `APP_ID`, `DAPR_API_TOKEN`, `DAPR_GRPC_ENDPOINT`, `DAPR_HTTP_ENDPOINT` from your Diagrid
App ID and run `uvicorn main:app` (see `Dockerfile`). Cloud Run restarts the container when it is killed,
so the hosted demo recovers on its own.

## Roadmap
- **Neo4j Relate**: product genealogy graph (Child → Unit → Parts/Lot → Firmware → Decision → Crash events), with a
  "recall" query: *paint lot P-17 was bad: which children's toys are affected, and are they on the sleigh yet?*
- **CrewAI**: an LLM letter-reader agent via `diagrid.agent.crewai.DaprWorkflowAgentRunner`, so each LLM call is a checkpoint.
- **Nasiko**: host the worker with traces per station and automatic restarts.
- **Teleop escalation**: when QA fails, the workflow durably waits for a remote human operator's decision, even across crashes.

## Built at
Durable Agents Hack Day, Dec 11 2026, AWS Builder Loft SF. Started from the Diagrid Python workflow quickstart's
patterns (WorkflowRuntime + FastAPI + crash endpoint); the workshop line, agents and 3D control room were built during the event.
