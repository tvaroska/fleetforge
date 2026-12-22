"""Pure stateless A2UI `v0.8`/`v1.0` -> `MicroSurface v1` translator (`UI-2`).

Zero FastAPI, SQLAlchemy, or network dependencies: converts A2UI JSON/JSONL message streams
(`beginRendering`/`dataModelUpdate`/`surfaceUpdate` and `createSurface`/`updateDataModel`/
`updateComponents`) into bounded, ASCII-folded `SurfaceDocument` values.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fleetforge.a2ui_bindings import (
    FoldASCII as FoldASCII,
)
from fleetforge.a2ui_bindings import (
    apply_v08_data_model_update,
    as_bool,
    as_spark,
    as_str,
    clamp_ascii,
    extract_verb,
    extract_verbs_list,
    get_pointer,
    sanitize_block_id,
    set_pointer,
)
from fleetforge.a2ui_bindings import (
    fold_ascii as fold_ascii,
)
from fleetforge.a2ui_bindings import (
    is_a2ui_payload as is_a2ui_payload,
)
from fleetforge.a2ui_bindings import (
    parse_a2ui_messages as parse_a2ui_messages,
)
from fleetforge.surfaces import (
    DEFAULT_REFRESH_S,
    MAX_BLOCKS,
    MAX_LABEL_LEN,
    MAX_META_LEN,
    MAX_REFRESH_S,
    MAX_SUBTITLE_LEN,
    MAX_TITLE_LEN,
    MAX_VALUE_LEN,
    MIN_REFRESH_S,
    SurfaceBlock,
    SurfaceDocument,
    SurfaceValidationError,
    validate_surface_document,
)


def _normalize_component(raw: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    comp_id = raw.get("id")
    if not isinstance(comp_id, str) or not comp_id.strip():
        raise SurfaceValidationError("A2UI component missing string id")
    comp_field = raw.get("component")
    if isinstance(comp_field, str) and comp_field.strip():
        props = {k: v for k, v in raw.items() if k not in ("id", "component")}
        return comp_id.strip(), comp_field.strip(), props
    if isinstance(comp_field, Mapping) and len(comp_field) == 1:
        comp_type, inner = next(iter(comp_field.items()))
        if isinstance(comp_type, str) and isinstance(inner, Mapping):
            return comp_id.strip(), comp_type.strip(), dict(inner)
    raise SurfaceValidationError(f"A2UI component {comp_id!r} has unsupported shape")


@dataclass
class _A2UISurfaceState:
    root_id: str | None = None
    title: str = ""
    subtitle: str = ""
    refresh_s: int = DEFAULT_REFRESH_S
    ui_readonly: bool = False
    components: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    component_order: list[str] = field(default_factory=list)
    data_model: dict[str, Any] = field(default_factory=dict)
    saw_v08: bool = False
    saw_v10: bool = False


def _ingest_components(state: _A2UISurfaceState, raw_components: Any) -> None:
    if not isinstance(raw_components, list):
        raise SurfaceValidationError("A2UI components must be a list")
    for raw_comp in raw_components:
        if not isinstance(raw_comp, Mapping):
            raise SurfaceValidationError("A2UI component entry must be a JSON object")
        cid, ctype, props = _normalize_component(raw_comp)
        if cid not in state.components:
            state.component_order.append(cid)
        state.components[cid] = (ctype, props)


def _apply_surface_meta(state: _A2UISurfaceState, body: Mapping[str, Any]) -> None:
    if isinstance(body.get("root"), str) and body["root"].strip():
        state.root_id = body["root"].strip()
    if isinstance(body.get("title"), str) and body["title"].strip():
        state.title = body["title"].strip()
    if isinstance(body.get("subtitle"), str) and body["subtitle"].strip():
        state.subtitle = body["subtitle"].strip()
    refresh_raw = body.get("refresh_s")
    if isinstance(refresh_raw, int) and not isinstance(refresh_raw, bool):
        state.refresh_s = max(MIN_REFRESH_S, min(MAX_REFRESH_S, refresh_raw))
    if isinstance(body.get("ui_readonly"), bool):
        state.ui_readonly = body["ui_readonly"]
    elif isinstance(body.get("readOnly"), bool):
        state.ui_readonly = body["readOnly"]


def _child_ids_of(props: Mapping[str, Any]) -> list[str]:
    children = props.get("children")
    if isinstance(children, list):
        return [c for c in children if isinstance(c, str)]
    if isinstance(children, Mapping):
        explicit = children.get("explicitList")
        if isinstance(explicit, list):
            return [c for c in explicit if isinstance(c, str)]
    child = props.get("child")
    return [child] if isinstance(child, str) else []


def _template_binding(props: Mapping[str, Any]) -> tuple[str, str] | None:
    children = props.get("children")
    if not isinstance(children, Mapping):
        return None
    tpl = children.get("template")
    if not isinstance(tpl, Mapping):
        return None
    comp_id = tpl.get("componentId")
    data_binding = tpl.get("dataBinding")
    if isinstance(comp_id, str) and isinstance(data_binding, str):
        return comp_id, data_binding
    return None


def _first_present(*values: Any) -> Any:
    for val in values:
        if val is not None:
            return val
    return None


MAX_COMPONENT_VISITS = 256
MAX_COMPONENT_DEPTH = 64
MAX_TEMPLATE_ITEMS = MAX_BLOCKS * 2


def _collect_card_details(
    state: _A2UISurfaceState,
    child_ids: Sequence[str],
    scope: Any,
) -> tuple[str, str, str, tuple[str, ...], tuple[int, ...]]:
    heading = ""
    body_parts: list[str] = []
    meta = ""
    verbs: list[str] = []
    spark: tuple[int, ...] = ()
    for cid in child_ids:
        entry = state.components.get(cid)
        if entry is None:
            continue
        ctype, props = entry
        if ctype == "Text":
            txt = as_str(
                _first_present(props.get("text"), props.get("value")), state.data_model, scope
            )
            hint = str(props.get("usageHint") or props.get("variant") or "").lower()
            if not heading and hint in ("h1", "h2", "h3", "title", "headline"):
                heading = txt
            elif hint in ("caption", "meta", "badge") and not meta:
                meta = txt
            elif txt:
                if not heading:
                    heading = txt
                else:
                    body_parts.append(txt)
        elif ctype == "Button":
            verb = extract_verb(props, state.data_model, scope)
            if verb and verb not in verbs:
                verbs.append(verb)
        elif ctype == "Sparkline" and not spark:
            spark = as_spark(
                _first_present(props.get("values"), props.get("data"), props.get("spark")),
                state.data_model,
                scope,
            )
    return heading, " ".join(body_parts).strip(), meta, tuple(verbs), spark


def _append_block(blocks: list[SurfaceBlock], block: SurfaceBlock) -> None:
    if len(blocks) < MAX_BLOCKS:
        blocks.append(block)


def _walk_component(
    state: _A2UISurfaceState,
    comp_id: str,
    *,
    scope: Any,
    blocks: list[SurfaceBlock],
    seen_ids: set[str],
    visited: set[str],
    visits: list[int],
    title_slot: list[str],
    subtitle_slot: list[str],
    id_suffix: str = "",
    depth: int = 0,
) -> None:
    if comp_id in visited or len(blocks) >= MAX_BLOCKS:
        return
    if depth > MAX_COMPONENT_DEPTH:
        raise SurfaceValidationError("A2UI component nesting depth exceeds limit")
    visits[0] += 1
    if visits[0] > MAX_COMPONENT_VISITS:
        raise SurfaceValidationError("A2UI component graph exceeds traversal budget")
    entry = state.components.get(comp_id)
    if entry is None:
        return
    visited = visited | {comp_id}
    ctype, props = entry
    raw_id = f"{comp_id}{id_suffix}"

    if ctype in ("Column", "Row", "List"):
        tpl = _template_binding(props)
        if tpl is not None:
            tpl_comp, data_path = tpl
            bound = get_pointer(state.data_model, data_path, scope=scope)
            items: list[tuple[str, Any]] = []
            if isinstance(bound, list):
                items = [(f"_{i}", v) for i, v in enumerate(bound[:MAX_TEMPLATE_ITEMS])]
            elif isinstance(bound, Mapping):
                items = [(f"_{k}", v) for k, v in list(bound.items())[:MAX_TEMPLATE_ITEMS]]
            for item_suffix, item_scope in items:
                _walk_component(
                    state,
                    tpl_comp,
                    scope=item_scope,
                    blocks=blocks,
                    seen_ids=seen_ids,
                    visited=visited,
                    visits=visits,
                    title_slot=title_slot,
                    subtitle_slot=subtitle_slot,
                    id_suffix=f"{id_suffix}{item_suffix}",
                    depth=depth + 1,
                )
        for child_id in _child_ids_of(props):
            _walk_component(
                state,
                child_id,
                scope=scope,
                blocks=blocks,
                seen_ids=seen_ids,
                visited=visited,
                visits=visits,
                title_slot=title_slot,
                subtitle_slot=subtitle_slot,
                id_suffix=id_suffix,
                depth=depth + 1,
            )
        return

    if ctype == "MetricTile":
        label = (
            clamp_ascii(
                as_str(
                    props.get("label") or props.get("title") or comp_id, state.data_model, scope
                ),
                MAX_LABEL_LEN,
            )
            or "Metric"
        )
        value = clamp_ascii(as_str(props.get("value"), state.data_model, scope), MAX_VALUE_LEN)
        meta = clamp_ascii(
            as_str(
                props.get("meta") or props.get("unit") or props.get("delta"),
                state.data_model,
                scope,
            ),
            MAX_META_LEN,
        )
        spark = as_spark(
            props.get("spark") or props.get("values") or props.get("series"),
            state.data_model,
            scope,
        )
        if not spark:
            for cid in _child_ids_of(props):
                sub = state.components.get(cid)
                if sub is not None and sub[0] == "Sparkline":
                    spark = as_spark(
                        sub[1].get("values") or sub[1].get("data") or sub[1].get("spark"),
                        state.data_model,
                        scope,
                    )
                    if spark:
                        break
        _append_block(
            blocks,
            SurfaceBlock(
                kind="metric",
                id=sanitize_block_id(raw_id, len(blocks) + 1, seen_ids),
                label=label,
                value=value,
                meta=meta,
                verbs=extract_verbs_list(props, state.data_model, scope),
                spark=spark,
            ),
        )
        return

    if ctype == "Sparkline":
        label = (
            clamp_ascii(
                as_str(
                    props.get("label") or props.get("title") or comp_id, state.data_model, scope
                ),
                MAX_LABEL_LEN,
            )
            or "Trend"
        )
        _append_block(
            blocks,
            SurfaceBlock(
                kind="metric",
                id=sanitize_block_id(raw_id, len(blocks) + 1, seen_ids),
                label=label,
                value=clamp_ascii(
                    as_str(props.get("value"), state.data_model, scope), MAX_VALUE_LEN
                ),
                meta=clamp_ascii(
                    as_str(props.get("meta") or props.get("unit"), state.data_model, scope),
                    MAX_META_LEN,
                ),
                spark=as_spark(
                    props.get("values") or props.get("data") or props.get("spark"),
                    state.data_model,
                    scope,
                ),
            ),
        )
        return

    if ctype == "CheckBox":
        label = (
            clamp_ascii(
                as_str(props.get("label") or props.get("text") or comp_id, state.data_model, scope),
                MAX_LABEL_LEN,
            )
            or "Item"
        )
        item_id = (
            as_str(props.get("itemId") or props.get("target"), state.data_model, scope) or raw_id
        )
        _append_block(
            blocks,
            SurfaceBlock(
                kind="row",
                id=sanitize_block_id(item_id, len(blocks) + 1, seen_ids),
                label=label,
                meta=clamp_ascii(
                    as_str(props.get("meta") or props.get("due"), state.data_model, scope),
                    MAX_META_LEN,
                ),
                checked=as_bool(
                    props.get("value") if "value" in props else props.get("checked"),
                    state.data_model,
                    scope,
                ),
                verbs=extract_verbs_list(props, state.data_model, scope) or ("done",),
            ),
        )
        return

    if ctype == "Button":
        verb = extract_verb(props, state.data_model, scope)
        if verb is None:
            return
        label = clamp_ascii(
            as_str(_first_present(props.get("label"), props.get("text")), state.data_model, scope),
            MAX_LABEL_LEN,
        )
        if not label:
            for cid in _child_ids_of(props):
                sub = state.components.get(cid)
                if sub is not None and sub[0] == "Text":
                    label = clamp_ascii(
                        as_str(
                            _first_present(sub[1].get("text"), sub[1].get("value")),
                            state.data_model,
                            scope,
                        ),
                        MAX_LABEL_LEN,
                    )
                    if label:
                        break
        target_id = as_str(props.get("target"), state.data_model, scope) or raw_id
        _append_block(
            blocks,
            SurfaceBlock(
                kind="row",
                id=sanitize_block_id(target_id, len(blocks) + 1, seen_ids),
                label=label or verb,
                verbs=(verb,),
            ),
        )
        return

    if ctype == "Card":
        child_ids = _child_ids_of(props)
        if any(
            (sub := state.components.get(cid)) is not None and sub[0] in ("MetricTile", "CheckBox")
            for cid in child_ids
        ):
            for cid in child_ids:
                _walk_component(
                    state,
                    cid,
                    scope=scope,
                    blocks=blocks,
                    seen_ids=seen_ids,
                    visited=visited,
                    visits=visits,
                    title_slot=title_slot,
                    subtitle_slot=subtitle_slot,
                    id_suffix=id_suffix,
                    depth=depth + 1,
                )
            return
        c_heading, c_body, c_meta, c_verbs, c_spark = _collect_card_details(state, child_ids, scope)
        label = (
            clamp_ascii(
                as_str(
                    _first_present(props.get("title"), props.get("label")), state.data_model, scope
                )
                or c_heading
                or comp_id,
                MAX_LABEL_LEN,
            )
            or "Card"
        )
        _append_block(
            blocks,
            SurfaceBlock(
                kind="metric" if c_spark else "card",
                id=sanitize_block_id(raw_id, len(blocks) + 1, seen_ids),
                label=label,
                value=clamp_ascii(
                    as_str(
                        _first_present(props.get("body"), props.get("value")),
                        state.data_model,
                        scope,
                    )
                    or c_body,
                    MAX_VALUE_LEN,
                ),
                meta=clamp_ascii(
                    as_str(
                        _first_present(props.get("meta"), props.get("severity")),
                        state.data_model,
                        scope,
                    )
                    or c_meta,
                    MAX_META_LEN,
                ),
                verbs=extract_verbs_list(props, state.data_model, scope) or c_verbs,
                spark=c_spark,
            ),
        )
        return

    if ctype == "Text":
        text_val = as_str(
            _first_present(props.get("text"), props.get("value")), state.data_model, scope
        )
        hint = str(props.get("usageHint") or props.get("variant") or "").lower()
        if hint in ("h1", "headline", "title") and not title_slot:
            folded_title = clamp_ascii(text_val, MAX_TITLE_LEN)
            if folded_title:
                title_slot.append(folded_title)
                return
        if hint in ("h2", "subtitle", "caption") and not subtitle_slot:
            folded_sub = clamp_ascii(text_val, MAX_SUBTITLE_LEN)
            if folded_sub:
                subtitle_slot.append(folded_sub)
                return
        folded = clamp_ascii(text_val, MAX_LABEL_LEN)
        if folded:
            _append_block(
                blocks,
                SurfaceBlock(
                    kind="card",
                    id=sanitize_block_id(raw_id, len(blocks) + 1, seen_ids),
                    label=folded,
                ),
            )


def translate_a2ui_to_surface(
    raw: str | bytes | Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    default_title: str = "Surface",
    default_refresh_s: int = DEFAULT_REFRESH_S,
    default_readonly: bool = False,
) -> tuple[SurfaceDocument, str]:
    """Translate an A2UI `v0.8` or `v1.0` message stream into `(SurfaceDocument, source_protocol)`."""
    messages = parse_a2ui_messages(raw)
    state = _A2UISurfaceState(
        refresh_s=max(MIN_REFRESH_S, min(MAX_REFRESH_S, default_refresh_s)),
        ui_readonly=default_readonly,
    )
    recognized = 0

    for msg in messages:
        if "deleteSurface" in msg:
            recognized += 1
            state = _A2UISurfaceState(
                refresh_s=max(MIN_REFRESH_S, min(MAX_REFRESH_S, default_refresh_s)),
                ui_readonly=default_readonly,
            )
            continue

        if "beginRendering" in msg:
            body = msg["beginRendering"]
            if not isinstance(body, Mapping):
                raise SurfaceValidationError("beginRendering must be an object")
            state.saw_v08 = True
            recognized += 1
            _apply_surface_meta(state, body)

        if "surfaceUpdate" in msg:
            body = msg["surfaceUpdate"]
            if not isinstance(body, Mapping):
                raise SurfaceValidationError("surfaceUpdate must be an object")
            state.saw_v08 = True
            recognized += 1
            _ingest_components(state, body.get("components", []))

        if "dataModelUpdate" in msg:
            body = msg["dataModelUpdate"]
            if not isinstance(body, Mapping):
                raise SurfaceValidationError("dataModelUpdate must be an object")
            state.saw_v08 = True
            recognized += 1
            state.data_model = apply_v08_data_model_update(state.data_model, body)

        if "createSurface" in msg:
            body = msg["createSurface"]
            if not isinstance(body, Mapping):
                raise SurfaceValidationError("createSurface must be an object")
            state.saw_v10 = True
            recognized += 1
            _apply_surface_meta(state, body)

        if "updateComponents" in msg:
            body = msg["updateComponents"]
            if not isinstance(body, Mapping):
                raise SurfaceValidationError("updateComponents must be an object")
            state.saw_v10 = True
            recognized += 1
            _ingest_components(state, body.get("components", []))

        if "updateDataModel" in msg:
            body = msg["updateDataModel"]
            if not isinstance(body, Mapping):
                raise SurfaceValidationError("updateDataModel must be an object")
            state.saw_v10 = True
            recognized += 1
            path = body.get("path") if isinstance(body.get("path"), str) else ""
            state.data_model = set_pointer(state.data_model, path, body.get("value"))

    if recognized == 0:
        raise SurfaceValidationError("no recognized A2UI v0.8 or v1.0 messages in payload")

    blocks: list[SurfaceBlock] = []
    seen_ids: set[str] = set()
    title_slot: list[str] = []
    subtitle_slot: list[str] = []

    roots: list[str] = []
    if state.root_id and state.root_id in state.components:
        roots = [state.root_id]
    elif "root" in state.components:
        roots = ["root"]
    else:
        referenced: set[str] = set()
        for _, props in state.components.values():
            referenced.update(_child_ids_of(props))
            tpl = _template_binding(props)
            if tpl is not None:
                referenced.add(tpl[0])
        roots = [cid for cid in state.component_order if cid not in referenced]
        if not roots and state.component_order:
            roots = [state.component_order[0]]

    visits = [0]
    for root_id in roots:
        _walk_component(
            state,
            root_id,
            scope=state.data_model,
            blocks=blocks,
            seen_ids=seen_ids,
            visited=set(),
            visits=visits,
            title_slot=title_slot,
            subtitle_slot=subtitle_slot,
        )

    raw_title = (
        state.title
        or (title_slot[0] if title_slot else "")
        or as_str(state.data_model.get("title"), state.data_model)
        or default_title
    )
    title = clamp_ascii(raw_title, MAX_TITLE_LEN) or "Surface"
    raw_subtitle = (
        state.subtitle
        or (subtitle_slot[0] if subtitle_slot else "")
        or as_str(state.data_model.get("subtitle"), state.data_model)
    )
    subtitle = clamp_ascii(raw_subtitle, MAX_SUBTITLE_LEN)

    source_protocol = "a2ui_v10" if state.saw_v10 else "a2ui_v08"
    doc = validate_surface_document(
        {
            "v": 1,
            "title": title,
            "subtitle": subtitle,
            "refresh_s": state.refresh_s,
            "ui_readonly": state.ui_readonly,
            "blocks": [
                {
                    "kind": b.kind,
                    "id": b.id,
                    "label": b.label,
                    "value": b.value,
                    "meta": b.meta,
                    "checked": b.checked,
                    "verbs": list(b.verbs),
                    "spark": list(b.spark),
                }
                for b in blocks
            ],
        }
    )
    return doc, source_protocol
