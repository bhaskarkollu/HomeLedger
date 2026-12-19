from httpx import AsyncClient


async def test_status_partial(client: AsyncClient) -> None:
    r = await client.get("/ui/partials/status")
    assert r.status_code == 200
    assert "mongodb" in r.text and "postgres" in r.text and "redis" in r.text


async def test_static_assets(client: AsyncClient) -> None:
    assert (await client.get("/static/css/app.css")).status_code == 200
    assert (await client.get("/static/manifest.webmanifest")).status_code == 200
