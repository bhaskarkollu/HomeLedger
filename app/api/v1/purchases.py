"""Purchases, receipts, card statements and spend."""

from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, Body, File, Form, Query, Response, UploadFile, status
from pydantic import BaseModel, Field

from app.api.v1._common import CRUD_ERRORS, out
from app.core.deps import CtxDep, UserDep
from app.services import dashboard
from app.services import purchases as svc
from app.services import receipts as receipts_svc
from app.services import statements as statements_svc
from app.services.app_config import get_config

router = APIRouter(prefix="/purchases", tags=["Purchases"])
receipts = APIRouter(prefix="/receipts", tags=["Receipts"])
statements = APIRouter(tags=["Statements"])

PURCHASE_EXAMPLE = {
    "store": "Target",
    "location": "Atlanta, GA",
    "purchased_at": "2026-12-03",
    "payment_mode": "card",
    "card_last4": "4417",
    "owner_member_id": "household",
    "items": [
        {
            "name": "Dyson V12 Detect",
            "sku": "072-04-1188",
            "qty": 1,
            "unit_price": "649.99",
            "discount": "20.00",
            "category": "electronics",
            "url": "https://www.target.com/p/dyson-v12",
        }
    ],
    "tax": "57.86",
}


class Page(BaseModel):
    items: list[dict[str, Any]]
    total: int
    limit: int
    skip: int


@router.get("", response_model=Page, summary="List purchases (newest first)", responses=CRUD_ERRORS)
async def list_purchases(
    user: UserDep,
    ctx: CtxDep,
    member: str | None = Query(None, description="member_id, 'me' or 'household'"),
    category: str | None = None,
    store: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = Query(50, ge=1, le=200),
    skip: int = Query(0, ge=0),
) -> Page:
    items, total = await svc.list_purchases(
        ctx.db,
        user.id,
        member=member,
        category=category,
        store=store,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        skip=skip,
    )
    return Page(items=out(items), total=total, limit=limit, skip=skip)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Record a purchase",
    description="Retail (`items[]`) or food (`food_items[]`). Totals, return window "
    "and categories are computed when omitted. Items with a `url` are price-tracked "
    "during the return window.",
    responses=CRUD_ERRORS,
)
async def create(
    user: UserDep, ctx: CtxDep, body: dict[str, Any] = Body(examples=[PURCHASE_EXAMPLE])
) -> dict:
    config = await get_config(ctx.db)
    return out(await svc.create(ctx.db, ctx.pg, user.id, body, config, user.member_ids()))


@router.get("/returns", summary="Open return windows, soonest first", responses=CRUD_ERRORS)
async def returns(user: UserDep, ctx: CtxDep, within: int = Query(90, ge=1, le=365)) -> list:
    return out(await svc.open_returns(ctx.db, ctx.pg, user.id, within))


@router.get("/{purchase_id}", summary="Get a purchase", responses=CRUD_ERRORS)
async def get(purchase_id: str, user: UserDep, ctx: CtxDep) -> dict:
    return out(await svc.get(ctx.db, user.id, purchase_id))


@router.put("/{purchase_id}", summary="Update a purchase (partial)", responses=CRUD_ERRORS)
async def update(
    purchase_id: str,
    user: UserDep,
    ctx: CtxDep,
    body: dict[str, Any] = Body(examples=[{"kept": True}]),
) -> dict:
    config = await get_config(ctx.db)
    return out(
        await svc.update(ctx.db, ctx.pg, user.id, purchase_id, body, config, user.member_ids())
    )


@router.delete(
    "/{purchase_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a purchase",
    responses=CRUD_ERRORS,
)
async def delete(purchase_id: str, user: UserDep, ctx: CtxDep) -> None:
    await svc.delete(ctx.db, ctx.pg, user.id, purchase_id)


@router.post(
    "/{purchase_id}/kept", summary="Mark kept (stops return reminders)", responses=CRUD_ERRORS
)
async def kept(purchase_id: str, user: UserDep, ctx: CtxDep, kept: bool = True) -> dict:
    return out(await svc.mark_kept(ctx.db, ctx.pg, user.id, purchase_id, kept))


# ----- receipts ---------------------------------------------------------------


class LinkIn(BaseModel):
    url: str = Field(examples=["https://example.com/order/123/receipt"])
    member_id: str | None = None


@receipts.post(
    "/upload",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload a receipt image or PDF",
    description="JPG, PNG, HEIC, WEBP or PDF up to 20 MB. Parsing runs in the OCR "
    "worker; poll `GET /receipts/{id}` until status is `parsed`.",
    responses=CRUD_ERRORS,
)
async def upload(
    user: UserDep, ctx: CtxDep, file: UploadFile = File(...), member_id: str | None = Form(None)
) -> dict:
    data = await file.read(ctx.settings.max_upload_mb * 1024 * 1024 + 1)
    return out(
        await receipts_svc.upload(
            ctx, user.id, data, file.filename or "receipt", file.content_type, member_id
        )
    )


@receipts.post(
    "/link",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Add a receipt link",
    description="The isolated crawler sandbox fetches the page; the app never does.",
    responses=CRUD_ERRORS,
)
async def link(body: LinkIn, user: UserDep, ctx: CtxDep) -> dict:
    return out(await receipts_svc.from_link(ctx, user.id, body.url, body.member_id))


@receipts.get("", summary="Recent receipts", responses=CRUD_ERRORS)
async def list_receipts(user: UserDep, ctx: CtxDep) -> list:
    return out(await receipts_svc.list_recent(ctx, user.id))


@receipts.get("/{receipt_id}", summary="Receipt status and parsed fields", responses=CRUD_ERRORS)
async def get_receipt(receipt_id: str, user: UserDep, ctx: CtxDep) -> dict:
    data = await receipts_svc.get(ctx, user.id, receipt_id)
    data.pop("raw_text", None)
    return out(data)


@receipts.get(
    "/{receipt_id}/file",
    summary="Download the original file",
    response_class=Response,
    responses=CRUD_ERRORS,
)
async def receipt_file(receipt_id: str, user: UserDep, ctx: CtxDep) -> Response:
    data, filename, ctype = await receipts_svc.file(ctx, user.id, receipt_id)
    return Response(
        data,
        media_type=ctype,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


@receipts.post(
    "/{receipt_id}/confirm",
    status_code=status.HTTP_201_CREATED,
    summary="Confirm a parsed receipt into a purchase",
    description="Body overrides any parsed field (store, items, owner_member_id…).",
    responses=CRUD_ERRORS,
)
async def confirm(
    receipt_id: str, user: UserDep, ctx: CtxDep, body: dict[str, Any] = Body(default_factory=dict)
) -> dict:
    return out(await receipts_svc.confirm(ctx, user, receipt_id, body))


@receipts.delete(
    "/{receipt_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a receipt and its file",
    responses=CRUD_ERRORS,
)
async def delete_receipt(receipt_id: str, user: UserDep, ctx: CtxDep) -> None:
    await receipts_svc.delete(ctx, user.id, receipt_id)


# ----- statements & spend -------------------------------------------------------


@statements.post(
    "/statements/upload",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Import a card statement (CSV or PDF)",
    responses=CRUD_ERRORS,
)
async def upload_statement(
    user: UserDep,
    ctx: CtxDep,
    file: UploadFile = File(...),
    nickname: str | None = Form(None),
    card_last4: str | None = Form(None),
) -> dict:
    data = await file.read(ctx.settings.max_upload_mb * 1024 * 1024 + 1)
    return out(
        await statements_svc.upload(
            ctx, user.id, data, file.filename or "statement", nickname, card_last4
        )
    )


@statements.get("/statements", summary="Imported statements", responses=CRUD_ERRORS)
async def list_statements(user: UserDep, ctx: CtxDep) -> list:
    return out(await statements_svc.list_statements(ctx, user.id))


@statements.get("/statements/transactions", summary="Card transactions", responses=CRUD_ERRORS)
async def transactions(user: UserDep, ctx: CtxDep, limit: int = Query(100, le=500)) -> list:
    return out(await statements_svc.transactions(ctx, user.id, limit))


class RecategorizeIn(BaseModel):
    category: str
    remember: bool = True


@statements.put(
    "/statements/transactions/{txn_id}",
    summary="Recategorise a transaction",
    description="With `remember`, future imports use the same category for this merchant.",
    responses=CRUD_ERRORS,
)
async def recategorize(txn_id: str, body: RecategorizeIn, user: UserDep, ctx: CtxDep) -> dict:
    await statements_svc.recategorize(ctx, user.id, txn_id, body.category, body.remember)
    return {"ok": True}


@statements.get("/spend/cards", summary="Spend by card and category", responses=CRUD_ERRORS)
async def spend_cards(
    user: UserDep, ctx: CtxDep, period: Literal["month", "quarter", "year"] = "month"
) -> list:
    start, end = dashboard.period_range(period)
    return out(await statements_svc.spend_by_card(ctx, user.id, start, end))
