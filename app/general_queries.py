"""Routes for the General Queries screen.

    GET    /general-queries                  the list, with a count for each status
    GET    /general-queries/assignees        who a query can be given to      (admin, manager)
    GET    /general-queries/{id}
    PATCH  /general-queries/{id}             move it along
    POST   /general-queries/{id}/remarks
    POST   /general-queries/{id}/assign      give it to somebody else         (admin, manager)
    DELETE /general-queries/{id}                                              (admin)

Queries arrive through `POST /website/submissions` and nowhere else. A staff
member reaches only their own: somebody else's is a 404, the same as one that
was never there. Admins and managers reach all of them.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from app.api.routes import _staff_scope, require_admin, require_page, users
from app.db import general_queries as store
from app.db.users import STAFF_ROLE
from app.logging_config import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/general-queries", tags=["general-queries"])

queries_user = require_page("general-queries")


def queries_manager(user: dict = Depends(queries_user)) -> dict:
    if user.get("role") == STAFF_ROLE:
        raise HTTPException(status_code=403, detail="Only an admin or a manager can reassign a query")
    return user


class StatusChange(BaseModel):
    status: str


class NewRemark(BaseModel):
    text: str = Field(max_length=2000)


class NewOwner(BaseModel):
    staff_id: str


def _json(query: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not query:
        raise HTTPException(status_code=404, detail="Query not found")
    return jsonable_encoder({k: v for k, v in query.items() if k not in ("_id", "idempotency_key")})


@router.get("")
def list_general_queries(
    status: Optional[str] = Query(default=None),
    query_type: Optional[str] = Query(default=None, alias="type"),
    staff_id: Optional[str] = Query(default=None),
    limit: int = Query(default=500, ge=1, le=2000),
    user: dict = Depends(queries_user),
) -> dict:
    mine = _staff_scope(user)
    owner = mine or staff_id
    items = store.list_queries(staff_id=owner, status=status, query_type=query_type, limit=limit)
    return {
        "items": [_json(query) for query in items],
        "counts": store.status_counts(owner),
        "statuses": list(store.STATUSES),
        "types": list(store.QUERY_TYPES),
        "scope": "mine" if mine else "all",
    }


@router.get("/assignees")
def list_assignees(_user: dict = Depends(queries_manager)) -> dict:
    return {"items": [{"id": member.id, "name": member.name} for member in users.list_assignable_staff()]}


@router.get("/{query_id}")
def get_general_query(query_id: str, user: dict = Depends(queries_user)) -> dict:
    return _json(store.get_query(query_id, _staff_scope(user)))


@router.patch("/{query_id}")
def update_general_query(query_id: str, payload: StatusChange, user: dict = Depends(queries_user)) -> dict:
    try:
        query = store.set_status(query_id, payload.status, _staff_scope(user))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    body = _json(query)
    store.publish_change(query, users=users)
    return body


@router.post("/{query_id}/remarks", status_code=201)
def add_general_query_remark(query_id: str, payload: NewRemark, user: dict = Depends(queries_user)) -> dict:
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Write something in the remark first")
    query = store.add_remark(query_id, text, user, _staff_scope(user))
    body = _json(query)
    store.publish_change(query, users=users)
    return body


@router.post("/{query_id}/assign")
def assign_general_query(query_id: str, payload: NewOwner, user: dict = Depends(queries_manager)) -> dict:
    before = store.get_query(query_id)
    if not before:
        raise HTTPException(status_code=404, detail="Query not found")
    member = next((m for m in users.list_assignable_staff() if m.id == payload.staff_id), None)
    if not member:
        raise HTTPException(status_code=422, detail="Choose an active staff member")
    query = store.assign_query(query_id, member)
    body = _json(query)
    if before.get("assigned_staff_id") != member.id:
        store.announce(query, f"{store.describe(query)} was given to you by {user.get('name') or 'an admin'}.",
                       users=users, previous=before.get("assigned_staff_id"))
        log.info("General query %s given to %s by %s", query_id, member.id, user["id"])
    return body


@router.delete("/{query_id}")
def delete_general_query(query_id: str, user: dict = Depends(require_admin)) -> dict:
    query = store.get_query(query_id)
    if not query or not store.delete_query(query_id):
        raise HTTPException(status_code=404, detail="Query not found")
    store.publish_change(query, users=users)
    log.info("General query %s deleted by %s", query_id, user["id"])
    return {"status": "deleted", "id": query_id}
