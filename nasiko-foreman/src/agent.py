"""Workshop Foreman: a remote-operator agent for Santa's Durable Workshop, hosted on Nasiko.

Chat with it to run the live factory: start a shift, ask how each line is doing, run a Neo4j
paint-lot recall, browse run history, or kill the worker to test crash recovery. It talks to the
workshop's HTTP API (Google Cloud Run), and its LLM calls go through Nasiko's router, traced.
"""

import json
import os
from collections.abc import AsyncIterator

import httpx
from agents import Agent, Runner, function_tool
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import AsyncOpenAI
# [nasiko:imports]

WORKSHOP = os.getenv("WORKSHOP_URL", "https://santas-durable-workshop-209671788628.us-central1.run.app").rstrip("/")
_last_shift = {"id": None}


class WorkerDown(Exception):
    pass


def _get(path: str):
    try:
        r = httpx.get(WORKSHOP + path, timeout=20.0)
        r.raise_for_status()
        return r.json()
    except Exception as e:  # noqa: BLE001
        raise WorkerDown(f"The factory worker is not answering ({e.__class__.__name__}). It is probably restarting "
                         "after a crash; Diagrid keeps the durable line's progress. Try again in ~15 seconds.") from e


def _post(path: str, body: dict | None = None):
    return httpx.post(WORKSHOP + path, json=body or {}, timeout=20.0).json()


def _summarize(snap: dict) -> str:
    out = []
    for line in ("durable", "plain"):
        L = snap["lines"][line]
        s = L["score"]
        out.append(f"{line.upper()} line: {s['delivered_ok']}/{s['orders']} correct, {s['delivered_bad']} shipped with defects, "
                   f"{s['scrapped']} scrapped, {s['units_built']} units built, {s['agent_calls']} letter-agent calls "
                   f"({s['wasted_calls']} wasted re-asks), {s['repaints']} repaints.")
        for u in L["units"]:
            where = u["state"] if u["state"] in ("shipped", "bricked", "scrapped") else f"at {u['station']}"
            d = ("; defects: " + "; ".join(u["defects"])) if u.get("defects") else ""
            out.append(f"  - {u['child']}'s robot {u['serial']}: {where}, paint {'/'.join(u.get('colors') or []) or 'none'}{d}")
    return "\n".join(out)


@function_tool(failure_error_function=lambda ctx, err: str(err))
def start_shift() -> str:
    """Start a new production shift: 4 children's letters go down BOTH the durable (Diagrid) line and the plain line."""
    r = _post("/api/shift", {"toys": 4})
    _last_shift["id"] = r["shift"]
    return f"Started {r['shift']} with {r['toys']} toys on each line."


@function_tool(failure_error_function=lambda ctx, err: str(err))
def line_status(shift_id: str = "") -> str:
    """Get the live status and scoreboard of both assembly lines for a shift (defaults to the latest shift)."""
    sid = shift_id or _last_shift["id"]
    if not sid:
        hist = _get("/api/shifts")["shifts"]
        if not hist:
            return "No shifts have run yet."
        sid = hist[0]["id"]
    health = _get("/api/health")
    return f"Worker boot {health['boot']} (up {health['uptime']}s). Shift {sid}:\n" + _summarize(_get(f"/api/shift/{sid}"))


@function_tool(failure_error_function=lambda ctx, err: str(err))
def kill_worker() -> str:
    """Hard-kill the factory worker process (simulates a crash / pod kill). It auto-restarts; Diagrid resumes the durable line."""
    try:
        r = _post("/api/kill")
        return f"Killed worker {r.get('killed')}. It will restart in a few seconds; check line_status after ~15s."
    except Exception as e:  # noqa: BLE001
        return f"Kill sent (connection dropped as the process died: {e})."


@function_tool(failure_error_function=lambda ctx, err: str(err))
def paint_lots(shift_id: str = "") -> str:
    """List the paint lots used in a shift (from the Neo4j factory-floor graph)."""
    sid = shift_id or _last_shift["id"] or (_get("/api/shifts")["shifts"] or [{}])[0].get("id")
    return json.dumps(_get(f"/api/shift/{sid}")["lots"])


@function_tool(failure_error_function=lambda ctx, err: str(err))
def recall_lot(lot_id: str) -> str:
    """Run a Neo4j genealogy recall for a paint lot: which children's toys used it, on which line, and whether they shipped."""
    r = _get(f"/api/recall?lot={lot_id}")
    rows = [f"{u['child']} ({u['line']} line, {u['serial']}): {u['state']}" for u in r["units"]]
    return f"Recall {lot_id}: {len(rows)} unit(s)\n" + "\n".join(rows) + f"\nCypher used:\n{r['cypher']}"


@function_tool(failure_error_function=lambda ctx, err: str(err))
def run_history() -> str:
    """List recent saved shifts (run history) with how many orders were delivered."""
    return json.dumps(_get("/api/shifts")["shifts"])


class ResearchAgent:
    SUPPORTED_CONTENT_TYPES = ["text", "text/plain"]

    def __init__(self):
        self._client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"), base_url=os.getenv("OPENAI_BASE_URL"))
        self._model_name = os.getenv("MODEL", "deepseek-v4-flash")
        model = OpenAIChatCompletionsModel(model=self._model_name, openai_client=self._client)
        self._agent = Agent(
            name="Workshop Foreman",
            instructions=(
                "You are the remote operator (foreman) of Santa's Durable Workshop, an autonomous robot-toy factory with two "
                "identical agent assembly lines: a DURABLE line where every toy is a Diagrid workflow, and a PLAIN line with no "
                "durable execution. Use your tools to start shifts, report status, run Neo4j paint-lot recalls, show history, "
                "and kill the worker to demonstrate crash recovery. When comparing lines after a crash, point out wasted agent "
                "calls, scrapped/bricked units and defective toys on the plain line versus the durable line. Be concise and concrete."
            ),
            tools=[start_shift, line_status, kill_worker, paint_lots, recall_lot, run_history,
                   # [nasiko:tools]
                   ],
            model=model,
        )

    async def invoke(self, query: str, context_id: str) -> str:
        result = await Runner.run(self._agent, query, max_turns=6)
        return result.final_output

    async def invoke_streaming(self, query: str, context_id: str) -> AsyncIterator[str]:
        result = await Runner.run(self._agent, query, max_turns=6)
        yield str(result.final_output)
