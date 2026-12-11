# 🎄 Santa's Durable Workshop

**Two identical AI-agent assembly lines. One worker process. Kill it, and see which line survives.**

### ▶ Live demo: https://santas-durable-workshop-209671788628.us-central1.run.app
1. Press **▶ Start shift**: 4 children's letters go down **both** lines.
2. When the back line's first robot reaches **QA Voice Check** (~25s), press **☠ Kill worker**. The process really dies (`os._exit(1)`).
3. Cloud Run restarts the container. Watch the scoreboards.

Each child's letter to Santa becomes one personalized robot toy: its own colour, personality, and firmware that
greets the child by name. Seven stations, each an agent:

`Letter Agent → Chassis Bot → Paint Booth → Firmware Flash → QA Voice Check → Gift Wrap → Sleigh Loader`

| | **Front line: durable agents (Diagrid)** | **Back line: plain agents** |
|---|---|---|
| How it runs | Each toy is a **Diagrid / Dapr workflow**; each station is an activity whose result is recorded | Same agents in ordinary threads; only the order queue survives |
| After a crash | Resumes every toy at the exact station it was on | Restarts every unfinished order, the way a typical app does |
| Letter agent | Its decision is **replayed** from history, never re-asked | Re-asked: a new answer, tokens paid again |
| Interrupted firmware flash | Resumed with the **identical** image (idempotent) | Resumed with a different image: the bootloader **bricks** the chip |
| Work in progress | Every unit keeps its owner (stable workflow ID + serial) | Grabs WIP units off the floor, repaints over old paint (**two-tone**), skips "already flashed" units (**wrong personality / wrong name**) |
| Typical result of one kill | **4/4 correct, 4 agent calls, 0 scrap** | **2/4 correct, 8 agent calls, 1 bricked, 2 two-tone robots shipped** |

**The proof is on screen.** Every station chip is coloured by the worker process (boot id) that did it: after a kill,
pre-crash stations keep worker #1's colour (not redone); only the interrupted station onward carries worker #2's.

### About "agents" and inference
**No LLM is called on the assembly line itself.** The Letter Agent's decision (colour + personality) is *simulated* with randomness,
standing in for an LLM's non-determinism; that's exactly what makes re-asking after a crash dangerous. Swapping in a
real model (e.g. a CrewAI agent via `diagrid.agent.crewai.DaprWorkflowAgentRunner`, or Gemini/Claude/OpenAI) changes one
function, `decide_spec()` in `workshop.py`, and nothing else. "Sim. LLM cost" in the UI assumes $0.04 per call.
The **Workshop Foreman** (below) *does* use a real LLM, via Nasiko's LLM router.

## Neo4j: the factory floor's memory
Workflows can be replayed; the physical world can't. Paint that was sprayed stays sprayed. Every physical action from
**both** lines is written to a **Neo4j Aura** genealogy graph:

```
(:Shift)<-[:IN]-(:Order)-[:BUILT]->(:Unit)-[:PAINTED_WITH]->(:Lot)
(:Decision)-[:FOR]->(:Order)        every letter-agent call (each costs tokens)
(:Boot)                             every worker process that ever ran
```

It powers the scoreboards (agent calls, repaints, scrap), the **Run history** tab (every shift is saved and can be
replayed), and the **Recall** tab: *"Paint lot LOT-RED-90A1 was contaminated: which children's toys used it, on which
line, and are they already on the sleigh?"* is one Cypher traversal, and the affected robots light up in 3D.

## Nasiko: the Workshop Foreman (remote-operator agent)
`nasiko-foreman/` is an **A2A agent deployed on Nasiko** (scaffolded with `nasiko new openai`). Chat with it to run the
live factory: *"start a shift"*, *"how are both lines doing?"*, *"kill the worker"*, *"recall the red paint lot"*,
*"show run history"*. Its tools call the workshop's API on Cloud Run; its **LLM calls go through Nasiko's router**, and
every turn is traced in Nasiko's Sessions view. It's the teleop console for an autonomous line: a human operator
supervising agents that keep working through crashes.

```bash
nasiko auth login
nasiko upload nasiko-foreman           # server-side build + deploy
nasiko chat --agent workshop-foreman "Start a shift, then compare both lines"
```

## Architecture

```
Browser (Babylon.js 3D control room)
   │  poll /api/shift/{id}, /api/health, /api/shifts, /api/recall      ☠ POST /api/kill → os._exit(1)
   ▼
Google Cloud Run: ONE Python process (FastAPI), min=max=1 instance, auto-restarted when killed
   ├─ durable line: Dapr WorkflowRuntime, build_toy workflow per toy → 7 activities ─────► Diagrid Catalyst
   │                                                         (workflow engine + history; outlives the process)
   └─ plain line:   threads; on boot, plain.recover() restarts unfinished orders
   both lines ──► Neo4j Aura (factory floor: genealogy graph, decisions, lots, boots)
```

Files: `workshop.py` (durable line), `plain.py` (plain line), `floor.py` (Neo4j), `main.py` (API), `static/index.html` (3D).

## Run it locally

```bash
diagrid login
uv sync
# .env: NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD
./run-local.sh     # supervisor loop: restarts the worker when it dies, like a cloud platform
# open http://localhost:5001
```

Hosted on **Google Cloud Run**: `gcloud run deploy --source .` with `DAPR_API_TOKEN`, `DAPR_GRPC_ENDPOINT`,
`DAPR_HTTP_ENDPOINT` (from `diagrid appid create`), `NEO4J_*`, `INSTANCE_NAME=cloud`, `BOOT_DELAY=8` (keeps the outage
visible for a few seconds), `--min-instances 1 --max-instances 1 --no-cpu-throttling`.

## Roadmap
- **Real LLM letter agent** (CrewAI on Diagrid), so every model call is a checkpoint and never paid twice.
- **Teleop escalation**: when QA fails, the workflow durably waits for a remote human operator's decision, even across crashes.

## Built at
Durable Agents Hack Day, Dec 11 2026, AWS Builder Loft SF. Started from the Diagrid Python workflow quickstart's
patterns (WorkflowRuntime + FastAPI + crash endpoint). Everything else (both lines, the agents, the Neo4j floor graph,
the 3D control room, the Cloud Run deployment) was built during the event.
