"""Search and Question Answering query controller."""
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field
from app.core.errors import handle_errors
from fastapi import APIRouter, HTTPException, Query
from app.services.rag_service import rag_search_and_answer
from app.services.chat_search import Plan, chat as run_chat
from app.services.search_service import search as run_search

router = APIRouter(prefix="/search", tags=["Search & Intelligence"])

MODES = ("keyword", "semantic", "hybrid", "exact")


@router.get("")
@handle_errors
def search(
    q: str = Query("", description="Search query string"),
    mode: str = Query("keyword", description="keyword | semantic | hybrid | exact. Exact matches (id, invoice number, supplier, amount, or field:value such as supplier:Acme total:1200) always come first"),
    limit: int = Query(20, ge=1, le=100),
) -> List[Dict[str, Any]]:
    """Keyword filtering, pgvector semantic search, or both merged (hybrid)."""
    if mode not in MODES:
        raise HTTPException(status_code=422, detail=f"mode must be one of {', '.join(MODES)}")
    return run_search(q, mode, limit)


@router.get("/rag")
@router.get("/answer")
@handle_errors
def search_answer(q: str = Query(..., min_length=1, description="User question for document answer synthesis")):
    """Answers a question from the retrieved semantic context, with citations."""
    return rag_search_and_answer(q, limit=5)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=500)
    previous: Optional[Plan] = None  # the plan returned for the last message, so follow-ups work


@router.post("/chat")
@handle_errors
def search_chat(body: ChatRequest) -> Dict[str, Any]:
    """Chat search: picks exact lookup, filter, calculation, text or meaning search for each message."""
    return run_chat(body.message, body.previous)
