"""HTTP API, SSE change stream and static page. Blocking analytics run in a threadpool."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import tomllib
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .analytics import (
    agent_compare, plan_value, project_label, projects, runaways, session_rows,
    session_turns, turn_rows,
)
from .limits import limit_cards
from .pricing import price_for

AGENTS = ("claude", "codex", "antigravity")
STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_PRICES_PATH = Path(__file__).resolve().parents[2] / "prices.toml"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_FAR = datetime(9999, 1, 1, tzinfo=timezone.utc)


class BadRequest(Exception):
    pass


def _jsonable(o):
    """ISO-8601 UTC datetimes, floats rounded to 4 dp, None stays null."""
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        o = {f.name: getattr(o, f.name) for f in dataclasses.fields(o)}
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, (set, frozenset)):
        return sorted(_jsonable(v) for v in o)
    if isinstance(o, datetime):
        return o.astimezone(timezone.utc).isoformat() if o.tzinfo else o.isoformat()
    if isinstance(o, date):
        return o.isoformat()
    if isinstance(o, float):
        return round(o, 4)
    return o


def _json(o, status: int = 200) -> Response:
    return JSONResponse(_jsonable(o), status_code=status)


def _date(req: Request, name: str) -> date | None:
    raw = req.query_params.get(name)
    if raw is None or raw == "":
        return None
    try:
        if len(raw) != 10:
            raise ValueError(raw)
        return date.fromisoformat(raw)
    except ValueError:
        raise BadRequest(f"'{name}' must be YYYY-MM-DD") from None


def _range(req: Request) -> tuple[datetime, datetime]:
    f, t = _date(req, "from"), _date(req, "to")
    since = datetime(f.year, f.month, f.day, tzinfo=timezone.utc) if f else _EPOCH
    until = (datetime(t.year, t.month, t.day, tzinfo=timezone.utc) + timedelta(days=1)
             if t else _FAR)
    if until <= since:
        raise BadRequest("'to' must not be before 'from'")
    return since, until


def _days(req: Request, default: int) -> int:
    raw = req.query_params.get("days")
    if raw is None:
        return default
    try:
        n = int(raw)
    except ValueError:
        raise BadRequest("'days' must be a positive integer") from None
    if n <= 0 or n > 36500:
        raise BadRequest("'days' must be a positive integer")
    return n


def _agent_param(raw: str | None) -> str | None:
    if raw in (None, ""):
        return None
    if raw not in AGENTS:
        raise BadRequest(f"agent must be one of {', '.join(AGENTS)}")
    return raw


def create_app(store, ingestor, prices, config, *, ping_interval: float = 15.0,
               prices_path: Path | None = None, rules: dict | None = None) -> Starlette:
    clients: set[asyncio.Queue] = set()
    state = {"loop": None, "closing": False}
    multiplier = float(config.get("runaway_multiplier", 3.0))
    default_days = int(config.get("default_days", 30))
    plan_price = dict(config.get("plan_price", {}))

    try:
        raw = tomllib.loads(Path(prices_path or DEFAULT_PRICES_PATH).read_text())
        prices_checked = {k: v["checked"] for k, v in raw.items()
                          if isinstance(v, dict) and "checked" in v}
    except (OSError, tomllib.TOMLDecodeError):
        prices_checked = {}

    def _broadcast(agents: list[str]) -> None:
        for q in list(clients):
            q.put_nowait(agents)

    def notify(agents: set[str]) -> None:
        """Thread-safe: schedule a change broadcast on the server's event loop."""
        loop = state["loop"]
        if loop is None or not agents:
            return
        try:
            loop.call_soon_threadsafe(_broadcast, sorted(agents))
        except RuntimeError:  # loop already closed (watcher outliving shutdown)
            pass

    def _end_streams() -> None:
        state["closing"] = True
        for q in list(clients):
            q.put_nowait(None)  # sentinel: end the SSE generator

    def begin_shutdown() -> None:
        """Thread-safe: end every open SSE stream (call before the server waits on connections)."""
        loop = state["loop"]
        state["closing"] = True
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(_end_streams)
        except RuntimeError:
            pass

    @asynccontextmanager
    async def lifespan(app):
        state["loop"] = asyncio.get_running_loop()
        state["closing"] = False
        try:
            yield
        finally:
            _end_streams()
            state["loop"] = None

    def sub_stats(rows_pairs):
        stats: dict[tuple, list[int]] = {}
        for t, v in rows_pairs:
            if t.is_subagent:
                s = stats.setdefault((t.agent, t.session_id), [0, 0])
                s[0] += 1
                s[1] += v is not None
        return stats

    def _rows(since, until, **kw):
        rows = session_rows(store, prices, since, until, **kw)
        stats = sub_stats(turn_rows(store, prices, since, until, kw.get("agent")))
        return rows, stats

    def row_json(r, stats, ratio=None):
        n, priced = stats.get((r.agent, r.session_id), (0, 0))
        d = {"agent": r.agent, "session_id": r.session_id, "project": r.project,
             "label": project_label(r.project), "started": r.started, "ended": r.ended,
             "tokens": r.tokens, "value": r.value, "partial": r.partial, "turns": r.turns,
             "subagent_value": None if (n and not priced) else r.subagent_value}
        if ratio is not None:
            d["ratio"] = ratio
        return d

    def _recent(days):
        until = datetime.now(timezone.utc)
        return until - timedelta(days=days), until

    def _status():
        agents = {}
        for a, st in ingestor.status.items():
            agents[a] = {"state": st.state, "last_seen": st.last_seen,
                         "fields": sorted(st.fields), "done": st.done, "total": st.total,
                         "last_error": st.last_error, "error_count": st.error_count}
        conn = store.reader()
        try:
            models = [m for (m,) in conn.execute(
                "SELECT DISTINCT model FROM turns WHERE model IS NOT NULL ORDER BY model")]
        finally:
            conn.close()
        unpriced = [m for m in models if m != "<synthetic>" and price_for(m, prices) is None]
        return {"agents": agents, "unpriced_models": unpriced,
                "prices_checked": prices_checked}

    async def status(req):
        return _json(await run_in_threadpool(_status))

    async def limits(req):
        cards = await run_in_threadpool(
            lambda: limit_cards(store, prices, datetime.now(timezone.utc), rules))
        return _json(cards)

    async def compare(req):
        since, until = _recent(_days(req, default_days))
        rows = await run_in_threadpool(lambda: session_rows(store, prices, since, until))
        comp = agent_compare(rows)
        empty = {"median_value": None, "sessions": 0, "daily": [], "partial": False}
        out = {}
        for a in AGENTS:
            c = dict(comp.get(a, empty))
            c["daily"] = [{"date": d, "value": v} for d, v in c["daily"]]
            out[a] = c
        return _json(out)

    async def runaway_route(req):
        since, until = _recent(_days(req, default_days))
        rows, stats = await run_in_threadpool(lambda: _rows(since, until))
        flagged = runaways(rows, multiplier)
        meds: dict[str, float | None] = {a: None for a in AGENTS}
        for a, c in agent_compare(rows).items():
            meds[a] = c["median_value"]
        return _json({"multiplier": multiplier, "medians": meds,
                      "sessions": [row_json(r, stats, ratio) for r, ratio in flagged]})

    async def projects_route(req):
        since, until = _range(req)
        rows = await run_in_threadpool(lambda: session_rows(store, prices, since, until))
        agents_seen: dict[str, set] = {}
        partial: dict[str, bool] = {}
        for r in rows:
            k = r.project or "unknown"
            agents_seen.setdefault(k, set()).add(r.agent)
            partial[k] = partial.get(k, False) or r.partial
        out = []
        for key, vals in projects(rows):
            values = {a: vals.get(a) for a in AGENTS if a in agents_seen.get(key, ())}
            out.append({"label": project_label(None if key == "unknown" else key),
                        "path": None if key == "unknown" else key,
                        "values": values,
                        "partial": partial.get(key, False) or any(
                            v is None for v in values.values())})
        return _json(out)

    async def plan_value_route(req):
        raw = req.query_params.get("month")
        if raw is None:
            n = datetime.now(timezone.utc)
            month = date(n.year, n.month, 1)
        else:
            try:
                month = datetime.strptime(raw, "%Y-%m").date()
            except ValueError:
                raise BadRequest("'month' must be YYYY-MM") from None
        return _json(await run_in_threadpool(
            lambda: plan_value(store, prices, month, plan_price)))

    async def sessions(req):
        agent = _agent_param(req.query_params.get("agent"))
        project = req.query_params.get("project") or None
        since, until = _range(req)
        sort = req.query_params.get("sort", "started")
        if sort not in ("value", "started"):
            raise BadRequest("'sort' must be value or started")
        try:
            limit = int(req.query_params.get("limit", 200))
        except ValueError:
            raise BadRequest("'limit' must be a positive integer") from None
        if limit <= 0:
            raise BadRequest("'limit' must be a positive integer")
        rows, stats = await run_in_threadpool(
            lambda: _rows(since, until, agent=agent, project=project))
        if sort == "value":
            rows.sort(key=lambda r: (r.value is None, -(r.value or 0.0)))
        else:
            rows.sort(key=lambda r: r.started, reverse=True)
        return _json([row_json(r, stats) for r in rows[:limit]])

    async def turns(req):
        agent = _agent_param(req.path_params["agent"])
        if agent is None:
            raise BadRequest(f"agent must be one of {', '.join(AGENTS)}")
        sid = req.path_params["session_id"]
        return _json(await run_in_threadpool(lambda: session_turns(store, prices, agent, sid)))

    async def calibration(req):
        ctype = req.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json":  # blocks cross-site simple (text/plain) POSTs
            return _json({"error": "Content-Type must be application/json"}, 415)
        try:
            body = await req.json()
        except ValueError:
            raise BadRequest("body must be JSON") from None
        if not isinstance(body, dict):
            raise BadRequest("body must be a JSON object")
        agent, window, pct = body.get("agent"), body.get("window"), body.get("percent")
        if agent not in AGENTS:
            raise BadRequest(f"agent must be one of {', '.join(AGENTS)}")
        if window not in ("5h", "week"):
            raise BadRequest("window must be '5h' or 'week'")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 < pct <= 100:
            raise BadRequest("percent must be a number with 0 < percent <= 100")
        await run_in_threadpool(
            store.add_calibration, agent, window, datetime.now(timezone.utc), float(pct))
        notify({agent})
        return _json({"ok": True}, 201)

    async def events(req):
        if state["loop"] is None and not state["closing"]:
            state["loop"] = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        clients.add(q)
        if state["closing"]:
            q.put_nowait(None)

        async def stream():
            try:
                yield ": connected\n\n"
                while True:
                    try:
                        agents = await asyncio.wait_for(q.get(), ping_interval)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if agents is None:
                        return
                    yield f"event: change\ndata: {json.dumps({'agents': agents})}\n\n"
            finally:
                clients.discard(q)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    async def index(req):
        return FileResponse(STATIC_DIR / "index.html")

    def guard(fn):
        async def wrapper(req):
            try:
                return await fn(req)
            except BadRequest as e:
                return _json({"error": str(e)}, 400)
        return wrapper

    routes = [
        Route("/api/status", guard(status)),
        Route("/api/limits", guard(limits)),
        Route("/api/compare", guard(compare)),
        Route("/api/runaways", guard(runaway_route)),
        Route("/api/projects", guard(projects_route)),
        Route("/api/plan-value", guard(plan_value_route)),
        Route("/api/sessions", guard(sessions)),
        Route("/api/sessions/{agent}/{session_id}/turns", guard(turns)),
        Route("/api/calibration", guard(calibration), methods=["POST"]),
        Route("/events", events),
        Route("/", index),
        Mount("/static", StaticFiles(directory=STATIC_DIR), name="static"),
    ]
    # Reject foreign Host headers (DNS rebinding); the port is ignored by the middleware.
    app = Starlette(routes=routes, lifespan=lifespan, middleware=[
        Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])])
    app.state.notify = notify
    app.state.begin_shutdown = begin_shutdown
    app.state.clients = clients
    return app
