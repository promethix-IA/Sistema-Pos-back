from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from assistant.context import build_context, sections_for
from assistant.llm import LLMNotConfigured, LLMUnavailable, complete, system_prompt
from db.session import get_db
from shared.exceptions import RateLimitError
from shared.security.rate_limit import SlidingWindowLimiter
from shared.tenancy import tenant_id_of
from user.domain.entities.user import User
from user.presentation.deps import get_current_user

router = APIRouter(prefix="/assistant", tags=["asistente"])

MAX_MESSAGES = 12
MAX_CHARS = 1000

# Por usuario: protege la cuota del proveedor de IA. Se reinicia con cada instancia.
chat_limiter = SlidingWindowLimiter(max_attempts=20, window_seconds=600)


class ChatMessageIn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class ChatIn(BaseModel):
    messages: list[ChatMessageIn] = Field(min_length=1, max_length=40)


@router.post("/chat")
def chat(
    payload: ChatIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
) -> dict:
    if not sections_for(user.role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tu usuario no tiene datos del negocio para consultar.")

    messages = [
        {"role": item.role, "content": item.content.strip()[:MAX_CHARS]}
        for item in payload.messages[-MAX_MESSAGES:]
        if item.content.strip()
    ]
    if not messages or messages[-1]["role"] != "user":
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Escribe una pregunta.")

    try:
        chat_limiter.check(f"user:{user.id}")
    except RateLimitError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Hiciste muchas preguntas seguidas. Espera unos minutos.",
        )

    context = build_context(session, tenant_id_of(user), user.role, messages[-1]["content"])
    try:
        reply = complete(system_prompt(context), messages)
    except LLMNotConfigured:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="El asistente aún no está configurado.")
    except LLMUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS if exc.rate_limited else status.HTTP_502_BAD_GATEWAY,
            detail="El asistente está ocupado. Intenta de nuevo en un momento.",
        )
    return {"reply": reply}
