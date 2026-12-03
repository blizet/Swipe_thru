"""Library graphs, graph schema, nodes, edges, triples, active graph.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from fastapi import APIRouter
from starlette.background import BackgroundTask

from api.deps import (
    AgentRegistry,
    Any,
    ApiError,
    AuthedUser,
    Depends,
    JSONResponse,
    ONTOLOGY_EDGES,
    ONTOLOGY_ENTITIES,
    Request,
    SelectedGraphError,
    ZEP_EDGE_FACT_MAX,
    ZEP_NODE_SUMMARY_MAX,
    Zep,
    add_fact_triple,
    agents_using_graph,
    asyncio,
    config_status,
    create_and_provision_graph,
    dataclass,
    delete_user_graph,
    directive_from_hours,
    get_active_graph_id,
    get_current_user,
    get_session_graph_payload,
    get_user_graph,
    is_user_session_graph,
    list_user_graphs,
    logger,
    parse_relative_directive,
    put_session_graph_payload,
    refresh_from_zep,
    resolve_selected_graph,
    resolve_temporal_directive,
    set_active_graph_id,
    time,
    zep,
    zep_delete_edge,
    zep_delete_node,
    zep_update_edge,
    zep_update_node,
)

router = APIRouter()

@router.get("/api/graph")
def graph(
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Return a Zep graph snapshot.

    With ``?graph_id=`` (or the user's active memory graph), fetch from the
    memory project (``ZEP_API_KEY``).
    """
    if not config_status.ready:
        return JSONResponse({
            "has_graph": False, "node_count": 0, "edge_count": 0,
            "nodes": [], "edges": [], "error": "API keys are not configured.",
        })

    graph_id = str(request.query_params.get("graph_id") or "").strip()
    if not graph_id:
        graph_id = get_active_graph_id(user.user_id)
    try:
        # Personal "My graph" is no longer created or selected automatically.
        if is_user_session_graph(graph_id):
            return JSONResponse({
                "has_graph": False, "node_count": 0, "edge_count": 0,
                "nodes": [], "edges": [],
                "error": "Create or select a memory graph first.",
            })

        if zep is not None and graph_id and not is_user_session_graph(graph_id):
            try:
                selected = resolve_selected_graph(
                    user_id=user.user_id,
                    graph_id=graph_id,
                    memory_zep=zep,
                    required=True,
                )
            except SelectedGraphError as exc:
                return JSONResponse({
                    "has_graph": False, "node_count": 0, "edge_count": 0,
                    "nodes": [], "edges": [], "error": str(exc),
                    "graph_id": graph_id or None,
                })
            if selected is not None and selected.zep_user_id:
                payload = get_session_graph_payload(selected.zep_user_id)
                if payload is None:
                    try:
                        payload = refresh_from_zep(zep, selected.zep_user_id)
                    except Exception as exc:
                        # A transient Zep hiccup (e.g. rate limiting) shouldn't
                        # blank out a graph we've already loaded successfully.
                        stale = get_session_graph_payload(selected.zep_user_id)
                        if stale is None:
                            return JSONResponse({
                                "has_graph": False, "node_count": 0, "edge_count": 0,
                                "nodes": [], "edges": [], "error": str(exc),
                                "graph_id": selected.graph_id,
                            })
                        payload = dict(stale)
                        payload["graph_error"] = str(exc)
                payload = dict(payload)
                payload["graph_id"] = selected.graph_id
                payload["graph_name"] = selected.name
                payload["kind"] = "library"
                return JSONResponse(payload)

        return JSONResponse({
            "has_graph": False, "node_count": 0, "edge_count": 0,
            "nodes": [], "edges": [],
            "error": "Create or select a memory graph first.",
        })
    except Exception as exc:
        return JSONResponse({
            "has_graph": False, "node_count": 0, "edge_count": 0,
            "nodes": [], "edges": [], "error": str(exc),
        })


@dataclass(frozen=True)
class _MutableGraph:
    """Target Zep graph for node/edge mutations from the session UI."""

    client: Zep
    zep_user_id: str
    graph_id: str
    kind: str  # user | library
    graph_name: str = ""


def _ontology_for_graph_kind(kind: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the custom Zep schema for the graph project being mutated.

    One ontology now: every mutable graph is a library graph in ZEP_API_KEY.
    The parameter stays so call sites keep reading as "schema for this graph".
    """
    return ONTOLOGY_ENTITIES, ONTOLOGY_EDGES


def _request_param(request: Request, body: dict[str, Any] | None, key: str) -> str:
    if isinstance(body, dict):
        value = str(body.get(key) or "").strip()
        if value:
            return value
    return str(request.query_params.get(key) or "").strip()


def _annotate_graph_payload(payload: dict[str, Any] | None, target: _MutableGraph) -> dict[str, Any]:
    out = dict(payload or {
        "has_graph": False,
        "node_count": 0,
        "edge_count": 0,
        "nodes": [],
        "edges": [],
    })
    out["graph_id"] = target.graph_id
    out["kind"] = target.kind
    if target.graph_name:
        out["graph_name"] = target.graph_name
    return out


def _resolve_mutable_graph(
    user: AuthedUser,
    *,
    request: Request,
    body: dict[str, Any] | None = None,
) -> tuple[_MutableGraph | None, JSONResponse | None]:
    """Resolve which Zep project/user a graph mutation should target.

    Session UI may edit an explicitly selected reusable memory graph
    (``ZEP_API_KEY``). Membership checks and refreshes must use the same target.
    """
    graph_id = _request_param(request, body, "graph_id") or get_active_graph_id(user.user_id)

    if is_user_session_graph(graph_id):
        return None, JSONResponse(
            {"error": "Personal My graph is not available. Create a memory graph first."},
            status_code=400,
        )

    if zep is not None and graph_id and not is_user_session_graph(graph_id):
        try:
            selected = resolve_selected_graph(
                user_id=user.user_id,
                graph_id=graph_id,
                memory_zep=zep,
                required=True,
            )
        except SelectedGraphError as exc:
            return None, JSONResponse({"error": str(exc)}, status_code=404)
        if selected is None or not selected.zep_user_id:
            return None, JSONResponse({"error": "Graph is not provisioned"}, status_code=404)
        return (
            _MutableGraph(
                client=zep,
                zep_user_id=selected.zep_user_id,
                graph_id=selected.graph_id,
                kind="library",
                graph_name=str(selected.name or selected.graph_id),
            ),
            None,
        )

    return None, JSONResponse(
        {"error": "Select or create a memory graph first."},
        status_code=400,
    )


def _mutable_graph_payload(target: _MutableGraph, refresh: bool = False) -> dict[str, Any]:
    if refresh:
        payload = refresh_from_zep(target.client, target.zep_user_id)
    else:
        payload = get_session_graph_payload(target.zep_user_id)
        if payload is None:
            payload = refresh_from_zep(target.client, target.zep_user_id)
    return _annotate_graph_payload(payload, target)


def _node_in_mutable_graph(target: _MutableGraph, uuid: str) -> bool:
    graph = _mutable_graph_payload(target)
    return any(str(n.get("id") or "") == uuid for n in (graph.get("nodes") or []))


def _edge_in_mutable_graph(target: _MutableGraph, uuid: str) -> bool:
    graph = _mutable_graph_payload(target)
    return any(str(e.get("id") or "") == uuid for e in (graph.get("edges") or []))


def _find_edge_in_mutable_graph(target: _MutableGraph, uuid: str) -> dict[str, Any] | None:
    graph = _mutable_graph_payload(target)
    return next(
        (e for e in (graph.get("edges") or []) if str(e.get("id") or "") == uuid),
        None,
    )


def _find_node_in_mutable_graph(target: _MutableGraph, uuid: str) -> dict[str, Any] | None:
    graph = _mutable_graph_payload(target)
    return next(
        (n for n in (graph.get("nodes") or []) if str(n.get("id") or "") == uuid),
        None,
    )


def _normalize_edge_type(raw: Any) -> str:
    return str(raw or "").strip().upper().replace(" ", "_")


def _zep_api_error_message(exc: ApiError) -> str:
    """Extract a short user-facing message from a Zep ApiError."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        for key in ("message", "error", "detail"):
            value = body.get(key)
            if value:
                return str(value)
    if isinstance(body, str) and body.strip():
        return body.strip()
    text = str(exc)
    # Avoid dumping headers / full response objects into the UI.
    if "status_code" in text and len(text) > 180:
        return "Zep rejected the update. Please try again."
    return text or "Zep request failed"


def _merge_entity_into_graph(
    payload: dict[str, Any],
    entity: dict[str, Any],
    *,
    kind: str,
) -> dict[str, Any]:
    """Overlay a just-updated node/edge onto a refreshed graph snapshot.

    Zep list reads can lag the update RPC; keep the mutation response authoritative.
    """
    out = dict(payload or {})
    key = "edges" if kind == "edge" else "nodes"
    entity_id = str(entity.get("id") or "").strip()
    if not entity_id:
        return out
    items = list(out.get(key) or [])
    merged = False
    for idx, item in enumerate(items):
        if str(item.get("id") or "") != entity_id:
            continue
        next_item = dict(item)
        next_item.update(entity)
        if kind == "node":
            labels = list(next_item.get("labels") or item.get("labels") or [])
            next_item["labels"] = labels
            next_item["label"] = (
                next_item.get("label")
                or (labels[0] if labels else None)
                or item.get("label")
                or "Entity"
            )
        items[idx] = next_item
        merged = True
        break
    if not merged:
        items.append(entity)
    out[key] = items
    out["node_count"] = len(out.get("nodes") or [])
    out["edge_count"] = len(out.get("edges") or [])
    out["has_graph"] = bool(out.get("nodes"))
    out["fetched_at"] = int(time.time() * 1000)
    return out


def _normalize_attr_map(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("attributes must be an object")
    out: dict[str, Any] = {}
    for key, value in raw.items():
        k = str(key).strip()
        if not k:
            continue
        if value is None or value == "":
            out[k] = None
        elif isinstance(value, (str, int, float, bool)):
            out[k] = value
        else:
            raise ValueError(f"attribute '{k}' must be a scalar (string, number, boolean, or null)")
    return out


def _single_label(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        label = raw.strip()
        return [label] if label else None
    if isinstance(raw, list):
        labels = [str(x).strip() for x in raw if str(x).strip()]
        return labels[:1] if labels else None
    raise ValueError("labels must be a string or list")


def _resolve_temporal_body(body: dict[str, Any]):
    """Resolve an optional time directive from a graph triple/edge request body.

    Structured ``effective_in_hours`` / ``expires_in_hours`` take precedence
    over a free-text ``directive`` when both are present. Returns ``None``
    when the body names no time factor at all — callers must treat that as
    "fall back to plain Zep behavior," not an error.
    """
    effective_in_hours = body.get("effective_in_hours")
    expires_in_hours = body.get("expires_in_hours")
    if effective_in_hours is not None or expires_in_hours is not None:
        try:
            directive = directive_from_hours(
                activate_in_hours=float(effective_in_hours) if effective_in_hours is not None else None,
                deactivate_in_hours=float(expires_in_hours) if expires_in_hours is not None else None,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("effective_in_hours/expires_in_hours must be numbers") from exc
    else:
        directive_text = str(body.get("directive") or "").strip()
        directive = parse_relative_directive(directive_text) if directive_text else None

    if directive is None:
        return None
    return resolve_temporal_directive(directive)


@router.get("/api/graph/schema")
def graph_schema(
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    target, err = _resolve_mutable_graph(user, request=request)
    if err is not None and _request_param(request, None, "agent_id"):
        return err
    entities, edges = _ontology_for_graph_kind(target.kind if target is not None else "library")
    return JSONResponse({
        "entity_types": sorted(entities.keys()),
        "edge_types": sorted(edges.keys()),
    })


@router.patch("/api/graph/nodes/{uuid}")
async def patch_graph_node(
    uuid: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    if not config_status.ready:
        return JSONResponse({"error": "API keys are not configured."}, status_code=503)
    uuid = str(uuid or "").strip()
    if not uuid:
        return JSONResponse({"error": "uuid required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    target, err = _resolve_mutable_graph(user, request=request, body=body)
    if err is not None or target is None:
        return err or JSONResponse({"error": "Unknown graph"}, status_code=404)
    if not _node_in_mutable_graph(target, uuid):
        return JSONResponse({"error": "Unknown node"}, status_code=404)

    try:
        attributes = _normalize_attr_map(body.get("attributes")) if "attributes" in body else None
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    name = body.get("name")
    summary = body.get("summary")
    if name is not None:
        name = str(name).strip()
        if not name:
            return JSONResponse({"error": "name cannot be empty"}, status_code=400)
    if summary is not None:
        # Zep rejects summaries over 500 chars — truncate so Save never hard-fails.
        summary = str(summary)[:ZEP_NODE_SUMMARY_MAX]

    try:
        updated = await asyncio.to_thread(
            zep_update_node,
            target.client,
            uuid,
            name=name,
            summary=summary,
            attributes=attributes,
        )
        payload = await asyncio.to_thread(_mutable_graph_payload, target, True)
    except ApiError as exc:
        status = 400 if getattr(exc, "status_code", None) == 400 else 502
        return JSONResponse({"error": _zep_api_error_message(exc)}, status_code=status)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=502)

    labels = list(getattr(updated, "labels", None) or [])
    node_out = {
        "id": getattr(updated, "uuid_", uuid),
        "name": getattr(updated, "name", name),
        "summary": getattr(updated, "summary", summary) or "",
        "labels": labels,
        "label": labels[0] if labels else "Entity",
        "attributes": getattr(updated, "attributes", None) or {},
    }
    # Prefer fields we just wrote when the update RPC omits them.
    if name is not None:
        node_out["name"] = name
    if summary is not None:
        node_out["summary"] = summary
    if attributes is not None:
        merged_attrs = dict(node_out.get("attributes") or {})
        for key, value in attributes.items():
            if value is None:
                merged_attrs.pop(key, None)
            else:
                merged_attrs[key] = value
        node_out["attributes"] = merged_attrs
    payload = _merge_entity_into_graph(payload, node_out, kind="node")
    put_session_graph_payload(target.zep_user_id, {
        "has_graph": payload.get("has_graph"),
        "node_count": payload.get("node_count"),
        "edge_count": payload.get("edge_count"),
        "nodes": payload.get("nodes") or [],
        "edges": payload.get("edges") or [],
        "fetched_at": payload.get("fetched_at"),
    })

    return JSONResponse({
        "ok": True,
        "node": node_out,
        "graph": payload,
    })


@router.patch("/api/graph/edges/{uuid}")
async def patch_graph_edge(
    uuid: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    if not config_status.ready:
        return JSONResponse({"error": "API keys are not configured."}, status_code=503)
    uuid = str(uuid or "").strip()
    if not uuid:
        return JSONResponse({"error": "uuid required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    target, err = _resolve_mutable_graph(user, request=request, body=body)
    if err is not None or target is None:
        return err or JSONResponse({"error": "Unknown graph"}, status_code=404)
    existing = _find_edge_in_mutable_graph(target, uuid)
    if existing is None:
        return JSONResponse({"error": "Unknown edge"}, status_code=404)

    try:
        attributes = _normalize_attr_map(body.get("attributes")) if "attributes" in body else None
        resolved_time = _resolve_temporal_body(body)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    name = body.get("name")
    fact = body.get("fact")
    if name is not None:
        name = _normalize_edge_type(name)
        if not name:
            return JSONResponse({"error": "name cannot be empty"}, status_code=400)
        existing_name = _normalize_edge_type(existing.get("name"))
        # Keep Zep-extracted custom types (e.g. VALIDATED_BY); only constrain renames.
        _, edge_types = _ontology_for_graph_kind(target.kind)
        if name not in edge_types and name != existing_name:
            return JSONResponse({"error": f"Unknown edge type: {name}"}, status_code=400)
    if fact is not None:
        fact = str(fact).strip()
        if len(fact) > ZEP_EDGE_FACT_MAX:
            return JSONResponse(
                {
                    "error": (
                        f"Fact must be {ZEP_EDGE_FACT_MAX} characters or fewer "
                        f"(currently {len(fact)})."
                    )
                },
                status_code=400,
            )

    try:
        updated = await asyncio.to_thread(
            zep_update_edge,
            target.client,
            uuid,
            name=name,
            fact=fact,
            attributes=attributes,
            valid_at=resolved_time.valid_at if resolved_time else None,
            invalid_at=resolved_time.invalid_at if resolved_time else None,
            expired_at=resolved_time.expired_at if resolved_time else None,
        )
        payload = await asyncio.to_thread(_mutable_graph_payload, target, True)
    except ApiError as exc:
        status = 400 if getattr(exc, "status_code", None) == 400 else 502
        return JSONResponse({"error": _zep_api_error_message(exc)}, status_code=status)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=502)

    edge_out = {
        "id": getattr(updated, "uuid_", uuid),
        "name": getattr(updated, "name", name) or existing.get("name") or "",
        "fact": getattr(updated, "fact", fact) or "",
        "source": getattr(updated, "source_node_uuid", None) or existing.get("source"),
        "target": getattr(updated, "target_node_uuid", None) or existing.get("target"),
        "attributes": getattr(updated, "attributes", None) or {},
    }
    if name is not None:
        edge_out["name"] = name
    if fact is not None:
        edge_out["fact"] = fact
    if attributes is not None:
        merged_attrs = dict(edge_out.get("attributes") or {})
        for key, value in attributes.items():
            if value is None:
                merged_attrs.pop(key, None)
            else:
                merged_attrs[key] = value
        # Keep attributes.fact aligned with the primary fact field when present.
        if fact is not None and "fact" in merged_attrs:
            merged_attrs["fact"] = fact
        edge_out["attributes"] = merged_attrs
    elif fact is not None:
        attrs = dict(edge_out.get("attributes") or {})
        if "fact" in attrs:
            attrs["fact"] = fact
            edge_out["attributes"] = attrs

    payload = _merge_entity_into_graph(payload, edge_out, kind="edge")
    put_session_graph_payload(target.zep_user_id, {
        "has_graph": payload.get("has_graph"),
        "node_count": payload.get("node_count"),
        "edge_count": payload.get("edge_count"),
        "nodes": payload.get("nodes") or [],
        "edges": payload.get("edges") or [],
        "fetched_at": payload.get("fetched_at"),
    })

    return JSONResponse({
        "ok": True,
        "edge": edge_out,
        "graph": payload,
    })


@router.delete("/api/graph/nodes/{uuid}")
async def delete_graph_node(
    uuid: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    if not config_status.ready:
        return JSONResponse({"error": "API keys are not configured."}, status_code=503)
    uuid = str(uuid or "").strip()
    if not uuid:
        return JSONResponse({"error": "uuid required"}, status_code=400)

    target, err = _resolve_mutable_graph(user, request=request, body=None)
    if err is not None or target is None:
        return err or JSONResponse({"error": "Unknown graph"}, status_code=404)
    if not _node_in_mutable_graph(target, uuid):
        return JSONResponse({"error": "Unknown node"}, status_code=404)

    try:
        await asyncio.to_thread(zep_delete_node, target.client, uuid)
        payload = await asyncio.to_thread(_mutable_graph_payload, target, True)
    except ApiError as exc:
        if exc.status_code == 404:
            payload = await asyncio.to_thread(_mutable_graph_payload, target, True)
            return JSONResponse({"ok": True, "graph": payload})
        return JSONResponse({"error": str(exc)}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=502)

    return JSONResponse({"ok": True, "graph": payload})


@router.delete("/api/graph/edges/{uuid}")
async def delete_graph_edge(
    uuid: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    if not config_status.ready:
        return JSONResponse({"error": "API keys are not configured."}, status_code=503)
    uuid = str(uuid or "").strip()
    if not uuid:
        return JSONResponse({"error": "uuid required"}, status_code=400)

    target, err = _resolve_mutable_graph(user, request=request, body=None)
    if err is not None or target is None:
        return err or JSONResponse({"error": "Unknown graph"}, status_code=404)
    if not _edge_in_mutable_graph(target, uuid):
        return JSONResponse({"error": "Unknown edge"}, status_code=404)

    try:
        await asyncio.to_thread(zep_delete_edge, target.client, uuid)
        payload = await asyncio.to_thread(_mutable_graph_payload, target, True)
    except ApiError as exc:
        if exc.status_code == 404:
            payload = await asyncio.to_thread(_mutable_graph_payload, target, True)
            return JSONResponse({"ok": True, "graph": payload})
        return JSONResponse({"error": str(exc)}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=502)

    return JSONResponse({"ok": True, "graph": payload})


@router.post("/api/graph/triples")
async def create_graph_triple(
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    if not config_status.ready:
        return JSONResponse({"error": "API keys are not configured."}, status_code=503)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)

    target, err = _resolve_mutable_graph(user, request=request, body=body)
    if err is not None or target is None:
        return err or JSONResponse({"error": "Unknown graph"}, status_code=404)

    fact = str(body.get("fact") or "").strip()
    fact_name = _normalize_edge_type(body.get("fact_name") or body.get("name"))
    source_node_name = str(body.get("source_node_name") or "").strip() or None
    target_node_name = str(body.get("target_node_name") or "").strip() or None
    source_node_uuid = str(body.get("source_node_uuid") or "").strip() or None
    target_node_uuid = str(body.get("target_node_uuid") or "").strip() or None

    if not fact:
        return JSONResponse({"error": "fact required"}, status_code=400)
    if len(fact) > 250:
        return JSONResponse({"error": "fact must be <= 250 characters"}, status_code=400)
    if not fact_name:
        return JSONResponse({"error": "fact_name required"}, status_code=400)
    entity_types, edge_types = _ontology_for_graph_kind(target.kind)
    if fact_name not in edge_types:
        return JSONResponse({"error": f"Unknown edge type: {fact_name}"}, status_code=400)
    if not source_node_uuid and not source_node_name:
        return JSONResponse({"error": "source_node_uuid or source_node_name required"}, status_code=400)
    if not target_node_uuid and not target_node_name:
        return JSONResponse({"error": "target_node_uuid or target_node_name required"}, status_code=400)

    if source_node_uuid and not _node_in_mutable_graph(target, source_node_uuid):
        return JSONResponse({"error": "Unknown source node"}, status_code=404)
    if target_node_uuid and not _node_in_mutable_graph(target, target_node_uuid):
        return JSONResponse({"error": "Unknown target node"}, status_code=404)

    try:
        source_labels = _single_label(body.get("source_node_labels") or body.get("source_label"))
        target_labels = _single_label(body.get("target_node_labels") or body.get("target_label"))
        edge_attributes = _normalize_attr_map(body.get("edge_attributes") or body.get("attributes"))
        source_node_attributes = _normalize_attr_map(body.get("source_node_attributes"))
        target_node_attributes = _normalize_attr_map(body.get("target_node_attributes"))
        resolved_time = _resolve_temporal_body(body)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    if source_labels and source_labels[0] not in entity_types:
        return JSONResponse({"error": f"Unknown source entity type: {source_labels[0]}"}, status_code=400)
    if target_labels and target_labels[0] not in entity_types:
        return JSONResponse({"error": f"Unknown target entity type: {target_labels[0]}"}, status_code=400)

    # Resolve names from existing nodes when only UUIDs are provided.
    if source_node_uuid and not source_node_name:
        match = _find_node_in_mutable_graph(target, source_node_uuid)
        if match:
            source_node_name = str(match.get("name") or "")[:50] or None
    if target_node_uuid and not target_node_name:
        match = _find_node_in_mutable_graph(target, target_node_uuid)
        if match:
            target_node_name = str(match.get("name") or "")[:50] or None

    if source_node_name:
        source_node_name = source_node_name[:50]
    if target_node_name:
        target_node_name = target_node_name[:50]

    try:
        result = await asyncio.to_thread(
            add_fact_triple,
            target.client,
            target.zep_user_id,
            fact=fact,
            fact_name=fact_name,
            source_node_name=source_node_name,
            target_node_name=target_node_name,
            source_node_uuid=source_node_uuid,
            target_node_uuid=target_node_uuid,
            source_node_labels=source_labels,
            target_node_labels=target_labels,
            source_node_attributes=source_node_attributes,
            target_node_attributes=target_node_attributes,
            edge_attributes=edge_attributes,
            created_at=resolved_time.created_at if resolved_time else None,
            valid_at=resolved_time.valid_at if resolved_time else None,
            invalid_at=resolved_time.invalid_at if resolved_time else None,
            expired_at=resolved_time.expired_at if resolved_time else None,
            poll_seconds=8.0,
        )
        payload = await asyncio.to_thread(_mutable_graph_payload, target, True)
    except ApiError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=502)

    return JSONResponse({"ok": True, "triple": result, "graph": payload})


@router.get("/api/graphs")
def graphs_list(user: AuthedUser = Depends(get_current_user)):
    """List knowledge graphs saved for this user.

    Returns only reusable memory graphs explicitly created by the user.
    """
    try:
        rows = list_user_graphs(user.user_id)
        graphs: list[dict[str, Any]] = []
        for row in rows:
            item = row.to_api_dict()
            item["kind"] = "library"
            graphs.append(item)
        active = get_active_graph_id(user.user_id) or None
        if active and get_user_graph(user.user_id, active) is None:
            active = None
        return JSONResponse({
            "graphs": graphs,
            "active_graph_id": active,
        })
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=502)


@router.post("/api/graphs")
async def graphs_create(request: Request, user: AuthedUser = Depends(get_current_user)):
    """Create a named reusable memory graph in the memory Zep project."""
    if not config_status.ready or zep is None:
        return JSONResponse(
            {"error": "Memory graph is not configured (ZEP_API_KEY)."},
            status_code=503,
        )
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)

    name = str(body.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "Graph name is required."}, status_code=400)
    description = str(body.get("description") or "").strip()

    # The v2 schema FKs graphs.user_id to user_profiles; make sure the profile
    # row exists before the insert so graph creation never dies on the FK.
    from storage.user_profile_store import ensure_user_profile

    ensure_user_profile(user)

    try:
        graph = create_and_provision_graph(
            memory_zep=zep,
            user_id=user.user_id,
            name=name,
            description=description,
            owner_first_name=user.first_name,
            owner_last_name=user.last_name,
            owner_email=user.email,
        )
        set_active_graph_id(user.user_id, graph.graph_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("graph create failed")
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse({"graph": graph.to_api_dict()}, status_code=201)


@router.put("/api/graphs/active")
async def graphs_set_active(
    request: Request, user: AuthedUser = Depends(get_current_user)
):
    """Remember which library graph Session/Brainstorm should use."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    graph_id = str(body.get("graph_id") or "").strip()
    if not graph_id:
        return JSONResponse({"error": "graph_id is required"}, status_code=400)
    if is_user_session_graph(graph_id):
        return JSONResponse(
            {"error": "Personal My graph is not available. Create a memory graph first."},
            status_code=400,
        )
    graph = get_user_graph(user.user_id, graph_id)
    if graph is None:
        return JSONResponse({"error": "graph not found"}, status_code=404)
    if zep is not None:
        try:
            from graph.store import ensure_graph_provisioned

            graph = ensure_graph_provisioned(
                memory_zep=zep,
                graph=graph,
                owner_first_name=user.first_name,
                owner_last_name=user.last_name,
                owner_email=user.email,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("active graph provision failed: %s", exc)
    item = graph.to_api_dict()
    item["kind"] = "library"
    set_active_graph_id(user.user_id, graph.graph_id)
    warm = None
    if zep is not None and graph.zep_user_id:
        from graph.zep_client import warm_user

        # Switching graphs is when a search against this one becomes likely.
        warm = BackgroundTask(warm_user, zep, graph.zep_user_id)
    return JSONResponse(
        {"graph": item, "active_graph_id": graph.graph_id}, background=warm
    )


@router.get("/api/graphs/{graph_id}")
def graphs_get(graph_id: str, user: AuthedUser = Depends(get_current_user)):
    """Fetch one library graph; optionally include Zep node/edge snapshot."""
    graph = get_user_graph(user.user_id, graph_id)
    if graph is None:
        return JSONResponse({"error": "graph not found"}, status_code=404)
    payload: dict = {"graph": graph.to_api_dict()}
    if zep is not None and graph.zep_user_id:
        try:
            from graph.graph_snapshot import fetch_user_graph

            snapshot = fetch_user_graph(zep, graph.zep_user_id)
            payload.update(snapshot if isinstance(snapshot, dict) else {})
        except Exception as exc:  # noqa: BLE001
            payload["graph_error"] = str(exc)
    return JSONResponse(payload)


@router.delete("/api/graphs/{graph_id}")
def graphs_delete(graph_id: str, user: AuthedUser = Depends(get_current_user)):
    """Delete a library graph when no agent is bound to it."""
    graph = get_user_graph(user.user_id, graph_id)
    if graph is None:
        return JSONResponse({"error": "graph not found"}, status_code=404)
    in_use = agents_using_graph(user.user_id, graph_id)
    if in_use:
        return JSONResponse(
            {
                "error": "Graph is still attached to one or more agents.",
                "agent_ids": in_use,
            },
            status_code=409,
        )
    if not delete_user_graph(user.user_id, graph_id):
        return JSONResponse({"error": "failed to delete graph"}, status_code=502)
    return JSONResponse({"action": "graph_deleted", "graph_id": graph_id})


