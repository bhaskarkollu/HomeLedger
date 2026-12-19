"""Route catalogue for integrators.

Built from the generated OpenAPI schema, so it lists exactly what Swagger shows
(and works regardless of how routers are nested).
"""

from fastapi import APIRouter, Request
from pydantic import BaseModel

router = APIRouter(prefix="/meta", tags=["Meta"])

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}


class RouteInfo(BaseModel):
    method: str
    path: str
    name: str
    tags: list[str]
    summary: str | None = None


class RouteList(BaseModel):
    count: int
    routes: list[RouteInfo]


@router.get(
    "/routes",
    response_model=RouteList,
    summary="List API routes",
    description="Flat list of every API route with method, path, tags and summary. "
    "Full schemas are at /openapi.json; interactive docs at /docs.",
)
async def list_routes(request: Request) -> RouteList:
    spec = request.app.openapi()
    routes = [
        RouteInfo(
            method=method.upper(),
            path=path,
            name=op.get("operationId", ""),
            tags=op.get("tags", []),
            summary=op.get("summary"),
        )
        for path, ops in spec.get("paths", {}).items()
        for method, op in ops.items()
        if method in HTTP_METHODS
    ]
    routes.sort(key=lambda r: (r.path, r.method))
    return RouteList(count=len(routes), routes=routes)
