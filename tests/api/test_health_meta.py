from httpx import AsyncClient


async def test_live(client: AsyncClient) -> None:
    r = await client.get("/api/v1/health/live")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    assert r.headers.get("X-Request-ID")


async def test_ready_all_up(client: AsyncClient) -> None:
    r = await client.get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert {d["name"] for d in body["dependencies"]} == {"mongodb", "postgres", "redis"}
    assert all(d["ok"] for d in body["dependencies"])


async def test_ready_degraded_returns_503(degraded_client: AsyncClient) -> None:
    r = await degraded_client.get("/api/v1/health")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "degraded"
    pg = next(d for d in body["dependencies"] if d["name"] == "postgres")
    assert pg["ok"] is False and pg["error"] == "ConnectionError"


async def test_request_id_is_echoed(client: AsyncClient) -> None:
    r = await client.get("/api/v1/health/live", headers={"X-Request-ID": "abc123"})
    assert r.headers["X-Request-ID"] == "abc123"


async def test_meta_routes_lists_api_only(client: AsyncClient) -> None:
    r = await client.get("/api/v1/meta/routes")
    assert r.status_code == 200
    body = r.json()
    paths = {(x["method"], x["path"]) for x in body["routes"]}
    assert ("GET", "/api/v1/health") in paths
    assert ("GET", "/api/v1/health/live") in paths
    assert ("GET", "/api/v1/meta/routes") in paths
    assert body["count"] == len(body["routes"])
    assert all(p.startswith("/api/v1") for _, p in paths)


async def test_openapi_and_swagger(client: AsyncClient) -> None:
    spec = (await client.get("/openapi.json")).json()
    assert spec["info"]["title"] == "HomeLedger API"
    assert "/api/v1/meta/routes" in spec["paths"]
    assert any(t["name"] == "Meta" for t in spec["tags"])
    docs = await client.get("/docs")
    assert docs.status_code == 200 and "swagger" in docs.text.lower()


async def test_unknown_route_is_problem_json(client: AsyncClient) -> None:
    r = await client.get("/api/v1/nope")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["status"] == 404
