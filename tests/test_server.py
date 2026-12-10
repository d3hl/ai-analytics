import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from ai_analytics.ingest import Ingestor
from ai_analytics.models import ParseResult, SessionMeta, Turn
from ai_analytics.pricing import Price
from ai_analytics.server import create_app
from ai_analytics.store import Store

NOW = datetime.now(timezone.utc).replace(microsecond=0)
PRICES = {"m": Price(1e6, 1e6, 1e6, 1e6, 1e6)}
BASE = "http://127.0.0.1:8765"
CONFIG = {"runaway_multiplier": 3.0, "default_days": 30,
          "plan_price": {"claude": 20, "codex": 20, "antigravity": 20}}


def mk(sid, key, ts=None, output=10, model="m", sub=False, agent="claude"):
    return Turn(agent, sid, key, "f", ts or NOW - timedelta(hours=1), model, 0, output, 0,
                None, None, None, sub)


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "d.db")
    ing = Ingestor(store, {"claude": tmp_path / "c", "codex": tmp_path / "x"})

    def add(turns, metas=()):
        store.add(ParseResult(list(turns), list(metas), [], [], 0, [], frozenset()))

    app = create_app(store, ing, PRICES, CONFIG, ping_interval=0.05,
                     prices_path=tmp_path / "none.toml")
    return store, ing, add, app


def test_status_lists_unpriced_model(env):
    store, ing, add, app = env
    add([mk("s", "a"), mk("s", "b", model="future-model-x"), mk("s", "c", model="<synthetic>"),
         mk("s", "d", model=None)])
    c = TestClient(app, base_url=BASE)
    st = c.get("/api/status").json()
    assert st["unpriced_models"] == ["future-model-x"]
    assert set(st["agents"]) == {"claude", "codex"}
    assert st["agents"]["claude"]["state"] == "idle"
    assert c.get("/api/compare").json()["claude"]["partial"] is True


def test_prices_checked_from_prices_toml(env, tmp_path):
    store, ing, add, _ = env
    p = tmp_path / "prices.toml"
    p.write_text('[anthropic]\nchecked = "2026-12-10"\n[openai]\nchecked = "2026-12-09"\n')
    app = create_app(store, ing, PRICES, CONFIG, prices_path=p)
    assert TestClient(app, base_url=BASE).get("/api/status").json()["prices_checked"] == {
        "anthropic": "2026-12-10", "openai": "2026-12-09"}


def test_calibration_validation(env):
    env[2]([mk("s", "a", NOW - timedelta(minutes=30), 10)])  # a reading needs usage in-window
    c = TestClient(env[3], base_url=BASE)

    def post(**kw):
        return c.post("/api/calibration", json={"agent": "claude", "window": "5h",
                                                "percent": 42, **kw})
    assert post(percent=0).status_code == 400
    assert post(percent=101).status_code == 400
    assert post(percent=True).status_code == 400
    assert post(percent="42").status_code == 400
    assert post(agent="nope").status_code == 400
    assert post(window="day").status_code == 400
    assert c.post("/api/calibration", content="x",
                  headers={"content-type": "application/json"}).status_code == 400
    assert c.get("/api/limits").status_code == 200
    assert post().status_code == 201
    cards = c.get("/api/limits").json()
    card = [k for k in cards if k["agent"] == "claude" and k["window"] == "5h"][0]
    assert card["ceiling"]["n_readings"] == 1


def test_sessions_filter_and_sort(env):
    store, ing, add, app = env
    t = NOW - timedelta(hours=5)
    add([mk("a", "1", t, 5), mk("b", "2", t + timedelta(hours=1), 50),
         mk("c", "3", t + timedelta(hours=2), 20, agent="codex"),
         mk("d", "4", t + timedelta(hours=3), 1, model="zzz")],
        [SessionMeta("claude", "a", "/h/proj-a", t), SessionMeta("claude", "b", "/h/proj-b", t)])
    c = TestClient(app, base_url=BASE)
    by_value = c.get("/api/sessions?sort=value").json()
    assert [r["session_id"] for r in by_value] == ["b", "c", "a", "d"]
    assert by_value[-1]["value"] is None
    assert by_value[0]["label"] == "proj-b"
    assert [r["session_id"] for r in c.get("/api/sessions").json()] == ["d", "c", "b", "a"]
    assert [r["session_id"] for r in c.get("/api/sessions?agent=codex").json()] == ["c"]
    assert [r["session_id"] for r in c.get("/api/sessions?project=/h/proj-a").json()] == ["a"]
    assert len(c.get("/api/sessions?limit=2").json()) == 2
    assert c.get("/api/sessions?from=2001-01-01&to=2001-01-02").json() == []


def test_bad_params(env):
    c = TestClient(env[3], base_url=BASE)
    for u in ["/api/sessions?from=nope", "/api/projects?to=2026-13-01", "/api/sessions?sort=x",
              "/api/compare?days=0", "/api/plan-value?month=2026", "/api/sessions?agent=zz",
              "/api/sessions?limit=abc", "/api/sessions/zz/s/turns"]:
        r = c.get(u)
        assert r.status_code == 400 and r.json()["error"], u


def test_to_is_inclusive_day(env):
    store, ing, add, app = env
    add([mk("a", "1", datetime(2026, 3, 1, 23, 30, tzinfo=timezone.utc))])
    c = TestClient(app, base_url=BASE)
    assert len(c.get("/api/sessions?from=2026-03-01&to=2026-03-01").json()) == 1
    assert c.get("/api/sessions?from=2026-03-02&to=2026-03-02").json() == []


def test_unpriced_serialize_null(env):
    store, ing, add, app = env
    add([mk("a", "1", model="zzz"), mk("a", "2", model="zzz", sub=True),
         mk("b", "3", output=7)],
        [SessionMeta("claude", "a", "/h/un", NOW), SessionMeta("claude", "b", "/h/ok", NOW)])
    c = TestClient(app, base_url=BASE)
    rows = {r["session_id"]: r for r in c.get("/api/sessions").json()}
    assert rows["a"]["value"] is None and rows["a"]["subagent_value"] is None
    assert rows["b"]["value"] == 7 and rows["b"]["subagent_value"] == 0
    proj = {p["label"]: p for p in c.get("/api/projects").json()}
    assert proj["un"]["values"] == {"claude": None} and proj["un"]["partial"] is True
    assert proj["ok"]["values"] == {"claude": 7} and proj["ok"]["partial"] is False
    assert proj["ok"]["path"] == "/h/ok"


def test_runaways_with_median(env):
    store, ing, add, app = env
    add([mk(f"s{i}", str(i), output=1) for i in range(5)] + [mk("big", "x", output=10)])
    out = TestClient(app, base_url=BASE).get("/api/runaways?days=30").json()
    assert out["medians"]["claude"] == 1 and out["medians"]["codex"] is None
    assert [(s["session_id"], s["ratio"]) for s in out["sessions"]] == [("big", 10.0)]


def test_plan_value_and_turns(env):
    store, ing, add, app = env
    add([mk("a", "1", output=3), mk("a", "2", output=4)])
    c = TestClient(app, base_url=BASE)
    month = NOW.strftime("%Y-%m")
    pv = c.get(f"/api/plan-value?month={month}").json()
    assert pv["claude"]["price"] == 20 and pv["claude"]["value"] == 7
    t = c.get("/api/sessions/claude/a/turns").json()
    assert [x["tokens"] for x in t] == [3, 4] and t[0]["ts"].endswith("+00:00")
    assert c.get("/api/sessions/claude/zzz/turns").json() == []


def test_static_index(env):
    c = TestClient(env[3], base_url=BASE)
    assert "<html" in c.get("/").text
    assert c.get("/static/index.html").status_code == 200


def _scope(path):
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [(b"host", b"127.0.0.1:8765")], "server": ("t", 80), "client": ("c", 1), "scheme": "http",
            "root_path": ""}


def test_events_stream_emits_on_change_and_cleans_up(env):
    app = env[3]

    async def run():
        async with app.router.lifespan_context(app):  # captures the loop like startup does
            chunks: list[bytes] = []
            disconnect = asyncio.Event()
            started = asyncio.Event()

            async def receive():
                await disconnect.wait()
                return {"type": "http.disconnect"}

            async def send(msg):
                if msg["type"] == "http.response.body":
                    chunks.append(msg.get("body", b""))
                    started.set()

            task = asyncio.create_task(app(_scope("/events"), receive, send))
            await asyncio.wait_for(started.wait(), 2)
            assert len(app.state.clients) == 1
            threading.Thread(target=app.state.notify, args=({"claude"},)).start()
            for _ in range(100):
                if b"event: change" in b"".join(chunks):
                    break
                await asyncio.sleep(0.02)
            body = b"".join(chunks).decode()
            assert 'event: change\ndata: {"agents": ["claude"]}\n\n' in body
            for _ in range(100):  # ping interval is 50 ms
                if ": ping" in b"".join(chunks).decode():
                    break
                await asyncio.sleep(0.02)
            assert ": ping\n\n" in b"".join(chunks).decode()
            disconnect.set()
            await asyncio.wait_for(task, 2)
            assert len(app.state.clients) == 0

    asyncio.run(asyncio.wait_for(run(), 10))


def test_notify_before_startup_is_noop(env):
    env[3].state.notify({"claude"})


def test_calibration_requires_json_content_type(env):
    c = TestClient(env[3], base_url=BASE)
    body = '{"agent": "claude", "window": "5h", "percent": 42}'
    r = c.post("/api/calibration", content=body, headers={"content-type": "text/plain"})
    assert r.status_code == 415
    r = c.post("/api/calibration", content=body)
    assert r.status_code == 415
    r = c.post("/api/calibration", content=body,
               headers={"content-type": "application/json; charset=utf-8"})
    assert r.status_code == 201


def test_sse_ends_on_shutdown_and_notify_after_is_noop(env):
    app = env[3]

    async def run():
        async with app.router.lifespan_context(app):
            disconnect = asyncio.Event()
            started = asyncio.Event()

            async def receive():
                await disconnect.wait()
                return {"type": "http.disconnect"}

            async def send(msg):
                if msg["type"] == "http.response.body":
                    started.set()

            task = asyncio.create_task(app(_scope("/events"), receive, send))
            await asyncio.wait_for(started.wait(), 2)
        # lifespan exited without any client disconnect: the stream must end by itself
        await asyncio.wait_for(task, 2)
        assert len(app.state.clients) == 0

    asyncio.run(asyncio.wait_for(run(), 10))
    app.state.notify({"claude"})  # loop is closed now: must not raise
    assert app.state.notify is not None


def test_begin_shutdown_ends_open_streams_while_lifespan_active(env):
    import threading
    app = env[3]

    async def run():
        async with app.router.lifespan_context(app):
            disconnect = asyncio.Event()
            started = asyncio.Event()

            async def receive():
                await disconnect.wait()
                return {"type": "http.disconnect"}

            async def send(msg):
                if msg["type"] == "http.response.body":
                    started.set()

            task = asyncio.create_task(app(_scope("/events"), receive, send))
            await asyncio.wait_for(started.wait(), 2)
            threading.Thread(target=app.state.begin_shutdown).start()
            await asyncio.wait_for(task, 2)  # ended without disconnect or lifespan exit
            assert len(app.state.clients) == 0

    asyncio.run(asyncio.wait_for(run(), 10))


def test_foreign_host_header_rejected(env):
    app = env[3]
    c = TestClient(app, base_url="http://127.0.0.1:8765")
    assert c.get("/api/status").status_code == 200
    assert c.get("/api/status", headers={"Host": "evil.example"}).status_code == 400
    assert c.get("/api/status", headers={"Host": "localhost:8765"}).status_code == 200
