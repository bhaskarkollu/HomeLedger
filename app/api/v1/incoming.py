"""Recurring incoming payments, their monthly checks, and email/SMS replies."""

import base64
import hashlib
import hmac
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from xml.sax.saxutils import escape

from fastapi import APIRouter, Body, Request, Response, status
from pydantic import BaseModel, Field

from app.api.v1._common import CRUD_ERRORS, out
from app.core.deps import CtxDep, UserDep
from app.core.errors import Forbidden
from app.services import incoming as svc

router = APIRouter(prefix="/incoming-payments", tags=["Incoming payments"])
inbound = APIRouter(prefix="/inbound", tags=["Inbound replies"])


class PaymentIn(BaseModel):
    kind: Literal["rent", "interest", "fee", "commission", "referral", "other"] = "rent"
    payer: str = Field(description="Who pays you (From)", examples=["Tenant, 12 Oak St #2B"])
    amount: Decimal = Field(gt=0, examples=["2400.00"])
    frequency: Literal["monthly", "quarterly", "yearly"] = "monthly"
    expected_day: int = Field(ge=1, le=31, description="Day of the month it's expected")
    start_date: date | None = None
    until_date: date | None = None
    last_received_date: date | None = None
    alert_email: bool = True
    alert_sms: bool = False
    notes: str | None = None


class PaymentPatch(BaseModel):
    kind: Literal["rent", "interest", "fee", "commission", "referral", "other"] | None = None
    payer: str | None = None
    amount: Decimal | None = Field(default=None, gt=0)
    frequency: Literal["monthly", "quarterly", "yearly"] | None = None
    expected_day: int | None = Field(default=None, ge=1, le=31)
    start_date: date | None = None
    until_date: date | None = None
    last_received_date: date | None = None
    alert_email: bool | None = None
    alert_sms: bool | None = None
    notes: str | None = None
    active: bool | None = None


class ConfirmIn(BaseModel):
    received: bool
    received_on: date | None = None
    amount: Decimal | None = Field(default=None, gt=0)


@router.get("", summary="List incoming payments with their current status")
async def list_payments(user: UserDep, ctx: CtxDep) -> list:
    await svc.refresh(ctx, user.id)
    return out(await svc.list_payments(ctx, user.id))


@router.get("/summary", summary="This month: expected, received, awaiting and overdue")
async def summary(user: UserDep, ctx: CtxDep) -> dict:
    await svc.refresh(ctx, user.id)
    return out(await svc.summary(ctx, user.id))


@router.post("", status_code=status.HTTP_201_CREATED, responses=CRUD_ERRORS)
async def create(body: PaymentIn, user: UserDep, ctx: CtxDep) -> dict:
    return out(await svc.create(ctx, user.id, body.model_dump()))


@router.get("/{payment_id}", responses=CRUD_ERRORS)
async def get(payment_id: str, user: UserDep, ctx: CtxDep) -> dict:
    return out(await svc.get(ctx, user.id, payment_id))


@router.patch("/{payment_id}", responses=CRUD_ERRORS)
async def update(payment_id: str, body: PaymentPatch, user: UserDep, ctx: CtxDep) -> dict:
    data: dict[str, Any] = body.model_dump(exclude_unset=True)
    if "active" in data:
        await ctx.pg.execute(
            "UPDATE incoming_payments SET active=:a WHERE id=CAST(:i AS uuid) AND user_id=:u",
            a=data.pop("active"),
            i=payment_id,
            u=user.id,
        )
    return out(await svc.update(ctx, user.id, payment_id, data))


@router.delete("/{payment_id}", status_code=204, responses=CRUD_ERRORS)
async def delete(payment_id: str, user: UserDep, ctx: CtxDep) -> None:
    await svc.delete(ctx, user.id, payment_id)


@router.get("/{payment_id}/cycles", summary="History of expected dates and confirmations")
async def cycles(payment_id: str, user: UserDep, ctx: CtxDep) -> list:
    return out(await svc.cycles(ctx, user.id, payment_id))


@router.post("/cycles/{cycle_id}/confirm", summary="Confirm received / not received")
async def confirm(cycle_id: str, body: ConfirmIn, user: UserDep, ctx: CtxDep) -> dict:
    return out(
        await svc.confirm(
            ctx, user.id, cycle_id, body.received, "api", body.received_on, body.amount
        )
    )


@router.post("/{payment_id}/received", summary="Mark the current expected payment received")
async def received(
    payment_id: str, user: UserDep, ctx: CtxDep, on: date | None = Body(None, embed=True)
) -> dict:
    return out(await svc.mark_received(ctx, user.id, payment_id, on))


# ----- inbound replies (no login: authenticated by provider signature / shared secret) ----


def twilio_signature(url: str, params: dict[str, str], token: str) -> str:
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


@inbound.post(
    "/sms",
    summary="Twilio incoming-SMS webhook (YES/NO replies)",
    response_class=Response,
    responses={200: {"content": {"application/xml": {}}}, 403: {"description": "Bad signature"}},
)
async def sms(request: Request, ctx: CtxDep) -> Response:
    form = await request.form()
    params = {k: str(v) for k, v in form.items()}
    s = ctx.settings
    token = s.twilio_auth_token.get_secret_value()
    if token:
        url = s.public_base_url.rstrip("/") + "/api/v1/inbound/sms"
        expected = twilio_signature(url, params, token)
        if not hmac.compare_digest(expected, request.headers.get("X-Twilio-Signature", "")):
            raise Forbidden("Invalid Twilio signature")
    elif s.environment == "prod":
        raise Forbidden("SMS replies are disabled until TWILIO_AUTH_TOKEN is set")
    _, message = await svc.handle_reply(ctx, "sms", params.get("From", ""), params.get("Body", ""))
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Message>{escape(message)}</Message></Response>"
    )
    return Response(xml, media_type="application/xml")


class InboundEmail(BaseModel):
    sender: str = Field(alias="from")
    subject: str = ""
    text: str = ""


@inbound.post("/email", summary="Mail-provider inbound webhook (needs X-Inbound-Secret)")
async def email(body: InboundEmail, request: Request, ctx: CtxDep) -> dict:
    secret = ctx.settings.inbound_secret.get_secret_value()
    given = request.headers.get("X-Inbound-Secret", "")
    if not secret or not hmac.compare_digest(secret, given):
        raise Forbidden("Invalid inbound secret")
    ok, message = await svc.handle_reply(ctx, "email", body.sender, body.text, body.subject)
    return {"applied": ok, "message": message}
