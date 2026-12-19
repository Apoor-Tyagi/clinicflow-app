"""Assistant endpoints. The browser keeps the conversation and sends it with each
message, so no chat text is stored on the server."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator

from app import services
from app.assistant import tools
from app.assistant.agent import run_turn
from app.assistant.llm import ModelUnavailable, get_model_client
from app.auth import current_clinic
from app.db import clinic_session

router = APIRouter(prefix="/api/v1/assistant", tags=["assistant"])

MAX_TURNS = 20


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=2000)


class ChatIn(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=MAX_TURNS)

    @model_validator(mode="after")
    def alternates_and_ends_with_the_user(self):
        roles = [m.role for m in self.messages]
        if roles[0] != "user" or roles[-1] != "user":
            raise ValueError("the conversation must start and end with a user message")
        if any(a == b for a, b in zip(roles, roles[1:])):
            raise ValueError("user and assistant messages must alternate")
        return self


class ProposalOut(BaseModel):
    id: UUID
    kind: str
    summary: str
    status: str
    expires_at: datetime


class ChatOut(BaseModel):
    reply: str
    proposals: list[ProposalOut]


class DecisionOut(BaseModel):
    proposal: ProposalOut
    result_id: UUID | None = None


PROPOSAL_COLUMNS = "id, kind, summary, status, expires_at"


def model_client():
    client = get_model_client()
    if client is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "the assistant is not enabled")
    return client


@router.post("/messages", response_model=ChatOut)
def send_message(body: ChatIn, clinic_id: UUID = Depends(current_clinic),
                 model=Depends(model_client)):
    try:
        result = run_turn(model, clinic_id, [m.model_dump() for m in body.messages])
    except ModelUnavailable:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "the assistant is unavailable, try again")
    proposals = []
    if result.proposal_ids:
        with clinic_session(clinic_id) as conn:
            proposals = conn.execute(
                f"SELECT {PROPOSAL_COLUMNS} FROM assistant_actions WHERE id = ANY(%s::uuid[]) "
                "ORDER BY created_at", (result.proposal_ids,),
            ).fetchall()
    reply = result.reply or (
        "I could not finish that. Please try asking in a simpler way." if not proposals else "")
    return {"reply": reply, "proposals": proposals}


def _decide(clinic_id, proposal_id, confirm):
    try:
        with clinic_session(clinic_id) as conn:
            result_id = None
            if confirm:
                _, result = tools.confirm_action(conn, clinic_id, proposal_id)
                result_id = result["id"]
            else:
                tools.dismiss_action(conn, proposal_id)
            proposal = conn.execute(
                f"SELECT {PROPOSAL_COLUMNS} FROM assistant_actions WHERE id = %s", (proposal_id,)
            ).fetchone()
    except services.NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except tools.ActionGone as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))
    except services.Invalid as exc:
        raise HTTPException(422, str(exc))
    return {"proposal": proposal, "result_id": result_id}


@router.post("/proposals/{proposal_id}/confirm", response_model=DecisionOut)
def confirm(proposal_id: UUID, clinic_id: UUID = Depends(current_clinic)):
    """Carry out a proposal. This is the only way an assistant suggestion changes data."""
    return _decide(clinic_id, proposal_id, confirm=True)


@router.post("/proposals/{proposal_id}/dismiss", response_model=DecisionOut)
def dismiss(proposal_id: UUID, clinic_id: UUID = Depends(current_clinic)):
    return _decide(clinic_id, proposal_id, confirm=False)
