"""Pure unit tests for A2UI `v0.8`/`v1.0` -> `MicroSurface v1` translation and `FoldASCII` (`UI-2`)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from fleetforge.a2ui_micro import (
    FoldASCII,
    fold_ascii,
    is_a2ui_payload,
    translate_a2ui_to_surface,
)
from fleetforge.surfaces import (
    MAX_BLOCKS,
    MAX_SPARK_POINTS,
    SurfaceValidationError,
    compute_visual_etag,
)


@pytest.mark.unit
def test_fold_ascii_folds_european_diacritics_punctuation_and_controls() -> None:
    assert FoldASCII is fold_ascii
    raw = "Čučoriedky, žltý kôň, ťava, ďateľ, ňuchať, ľad, ä, ř, ě, ů, ö, ü, ß, ł, đ, ø"
    assert (
        fold_ascii(raw)
        == "Cucoriedky, zlty kon, tava, datel, nuchat, lad, a, r, e, u, o, u, ss, l, d, o"
    )
    punct = "\u2018Hello\u2019 \u201cWorld\u201d \u2014 22\u00b0C \u2022 \u20ac10 \u00d7 2 \u2192 \u2713\x00\x07\n\t next"
    assert fold_ascii(punct) == "'Hello' \"World\" - 22 degC * EUR10 x 2 -> [x] next"


@pytest.mark.unit
def test_translate_a2ui_v08_jsonl_with_data_model_and_checkboxes() -> None:
    jsonl = "\n".join(
        [
            json.dumps(
                {
                    "beginRendering": {
                        "surfaceId": "todo-1",
                        "root": "col-root",
                        "title": "Kuchyňa TODO",
                        "refresh_s": 300,
                    }
                }
            ),
            json.dumps(
                {
                    "dataModelUpdate": {
                        "surfaceId": "todo-1",
                        "contents": [
                            {"key": "subtitle", "valueString": "Pondelok — ráno"},
                            {
                                "key": "task1",
                                "valueMap": [
                                    {"key": "label", "valueString": "Kúpiť mlieko"},
                                    {"key": "done", "valueBoolean": False},
                                    {"key": "due", "valueString": "12-09"},
                                ],
                            },
                            {"key": "cpu_val", "valueString": "38%"},
                            {
                                "key": "cpu_spark",
                                "valueList": [
                                    {"valueNumber": 20},
                                    {"valueNumber": 30.6},
                                    {"valueNumber": 38},
                                ],
                            },
                        ],
                    }
                }
            ),
            json.dumps(
                {
                    "surfaceUpdate": {
                        "surfaceId": "todo-1",
                        "components": [
                            {
                                "id": "col-root",
                                "component": {
                                    "Column": {
                                        "children": {
                                            "explicitList": ["sub", "t001", "m_cpu", "btn_bad"]
                                        }
                                    }
                                },
                            },
                            {
                                "id": "sub",
                                "component": {
                                    "Text": {
                                        "text": {"path": "/subtitle"},
                                        "usageHint": "subtitle",
                                    }
                                },
                            },
                            {
                                "id": "t001",
                                "component": {
                                    "CheckBox": {
                                        "label": {"path": "/task1/label"},
                                        "value": {"path": "/task1/done"},
                                        "due": {"path": "/task1/due"},
                                        "verbs": ["done", "snooze", "shell_exec"],
                                    }
                                },
                            },
                            {
                                "id": "m_cpu",
                                "component": {
                                    "MetricTile": {
                                        "label": {"literalString": "CPU záťaž"},
                                        "value": {"path": "/cpu_val"},
                                        "spark": {"path": "/cpu_spark"},
                                    }
                                },
                            },
                            {
                                "id": "btn_bad",
                                "component": {
                                    "Button": {
                                        "label": {"literalString": "Evil"},
                                        "action": {"name": "rm_rf"},
                                    }
                                },
                            },
                        ],
                    }
                }
            ),
        ]
    )

    doc, proto = translate_a2ui_to_surface(jsonl)
    assert proto == "a2ui_v08"
    assert doc.title == "Kuchyna TODO"
    assert doc.subtitle == "Pondelok - rano"
    assert doc.refresh_s == 300
    assert doc.ui_readonly is False
    assert len(doc.blocks) == 2

    row = doc.blocks[0]
    assert row.kind == "row"
    assert row.id == "t001"
    assert row.label == "Kupit mlieko"
    assert row.meta == "12-09"
    assert row.checked is False
    assert row.verbs == ("done", "snooze")

    metric = doc.blocks[1]
    assert metric.kind == "metric"
    assert metric.id == "m_cpu"
    assert metric.label == "CPU zataz"
    assert metric.value == "38%"
    assert metric.spark == (20, 31, 38)


@pytest.mark.unit
def test_translate_a2ui_v10_metric_sparkline_checkbox_button_card_and_template() -> None:
    messages: list[dict[str, Any]] = [
        {
            "createSurface": {
                "surfaceId": "ops-1",
                "root": "root",
                "ui_readonly": True,
                "refresh_s": 60,
            }
        },
        {
            "updateDataModel": {
                "surfaceId": "ops-1",
                "path": "/ops",
                "value": {
                    "title": "Cluster Ops — Živý stav",
                    "p95": "142 ms",
                    "series": [100, 120.4, "1.35e2", 142],
                    "alerts": [
                        {"id": "al-1", "text": "Pod restart", "checked": False},
                        {"id": "al-2", "text": "Backup verified", "checked": True},
                    ],
                },
            }
        },
        {
            "updateComponents": {
                "surfaceId": "ops-1",
                "components": [
                    {
                        "id": "root",
                        "component": "Column",
                        "children": [
                            "hdr",
                            "lat_tile",
                            "alerts_list",
                            "inc_card",
                            "btn_refresh",
                        ],
                    },
                    {
                        "id": "hdr",
                        "component": "Text",
                        "text": {"path": "/ops/title"},
                        "usageHint": "h1",
                    },
                    {
                        "id": "lat_tile",
                        "component": "MetricTile",
                        "label": "API P95",
                        "value": {"path": "/ops/p95"},
                        "meta": "ok",
                        "children": ["lat_spark"],
                    },
                    {
                        "id": "lat_spark",
                        "component": "Sparkline",
                        "values": {"path": "/ops/series"},
                    },
                    {
                        "id": "alerts_list",
                        "component": "List",
                        "children": {
                            "template": {
                                "componentId": "alert_row",
                                "dataBinding": "/ops/alerts",
                            }
                        },
                    },
                    {
                        "id": "alert_row",
                        "component": "CheckBox",
                        "itemId": {"path": "id"},
                        "label": {"path": "text"},
                        "value": {"path": "checked"},
                    },
                    {
                        "id": "inc_card",
                        "component": "Card",
                        "children": ["card_h", "card_b", "card_ack"],
                    },
                    {
                        "id": "card_h",
                        "component": "Text",
                        "text": "Incident #7",
                        "usageHint": "h2",
                    },
                    {
                        "id": "card_b",
                        "component": "Text",
                        "text": "Uptime check spiked briefly",
                    },
                    {
                        "id": "card_ack",
                        "component": "Button",
                        "label": "Acknowledge",
                        "action": {"name": "ack"},
                    },
                    {
                        "id": "btn_refresh",
                        "component": "Button",
                        "label": "Refresh Now",
                        "action": {"name": "refresh"},
                    },
                ],
            }
        },
    ]
    snapshot = copy.deepcopy(messages)
    assert is_a2ui_payload(messages)

    doc, proto = translate_a2ui_to_surface(messages)
    assert messages == snapshot
    assert proto == "a2ui_v10"
    assert doc.title == "Cluster Ops - Zivy stav"
    assert doc.ui_readonly is True
    assert doc.refresh_s == 60
    assert [b.kind for b in doc.blocks] == ["metric", "row", "row", "card", "row"]

    assert doc.blocks[0].id == "lat_tile"
    assert doc.blocks[0].spark == (100, 120, 135, 142)
    assert doc.blocks[1].id == "al-1" and doc.blocks[1].checked is False
    assert doc.blocks[2].id == "al-2" and doc.blocks[2].checked is True
    assert doc.blocks[3].label == "Incident #7"
    assert doc.blocks[3].value == "Uptime check spiked briefly"
    assert doc.blocks[3].verbs == ("ack",)
    assert doc.blocks[4].verbs == ("refresh",)

    doc2, _ = translate_a2ui_to_surface(messages)
    assert compute_visual_etag(doc) == compute_visual_etag(doc2)


@pytest.mark.unit
def test_translate_a2ui_handles_cycles_delete_surface_and_bounds() -> None:
    cyclic: list[dict[str, Any]] = [
        {"createSurface": {"surfaceId": "s", "root": "a", "title": "Old"}},
        {
            "updateComponents": {
                "surfaceId": "s",
                "components": [{"id": "a", "component": "Text", "text": "Gone"}],
            }
        },
        {"deleteSurface": {"surfaceId": "s"}},
        {"createSurface": {"surfaceId": "s", "root": "c1", "title": "After Reset"}},
        {
            "updateComponents": {
                "surfaceId": "s",
                "components": [
                    {
                        "id": "c1",
                        "component": "Column",
                        "children": ["c2", "sp"] + [f"r{i}" for i in range(40)],
                    },
                    {"id": "c2", "component": "Column", "children": ["c1"]},
                    {
                        "id": "sp",
                        "component": "Sparkline",
                        "label": "Long Series",
                        "values": list(range(50)),
                    },
                    *[
                        {
                            "id": f"r{i}",
                            "component": "CheckBox",
                            "label": f"Item {i}",
                            "value": False,
                        }
                        for i in range(40)
                    ],
                ],
            }
        },
    ]
    doc, proto = translate_a2ui_to_surface(cyclic)
    assert proto == "a2ui_v10"
    assert doc.title == "After Reset"
    assert len(doc.blocks) == MAX_BLOCKS
    assert doc.blocks[0].kind == "metric"
    assert len(doc.blocks[0].spark) == MAX_SPARK_POINTS


@pytest.mark.unit
def test_translate_a2ui_rejects_malformed_and_non_finite_payloads() -> None:
    with pytest.raises(SurfaceValidationError):
        translate_a2ui_to_surface("")
    with pytest.raises(SurfaceValidationError):
        translate_a2ui_to_surface('{"unrelated": true}')
    with pytest.raises(SurfaceValidationError):
        translate_a2ui_to_surface("not json\nalso not json")
    with pytest.raises(SurfaceValidationError):
        translate_a2ui_to_surface(
            [
                {"createSurface": {"surfaceId": "s", "root": "sp", "title": "Bad"}},
                {
                    "updateComponents": {
                        "surfaceId": "s",
                        "components": [
                            {"id": "sp", "component": "Sparkline", "values": [1.0, float("nan")]}
                        ],
                    }
                },
            ]
        )
    with pytest.raises(SurfaceValidationError):
        translate_a2ui_to_surface(
            '{"createSurface":{"surfaceId":"s","root":"a","title":"Bad","refresh_s":NaN}}'
        )


@pytest.mark.unit
def test_translate_a2ui_blocks_diamond_dag_dos_unicode_index_and_button_child_text() -> None:
    # Diamond DAG (2^26 paths with zero emitted blocks) must trip traversal budget fast.
    diamond: list[dict[str, Any]] = [
        {"createSurface": {"surfaceId": "s", "root": "c0", "title": "DAG"}},
        {
            "updateComponents": {
                "surfaceId": "s",
                "components": [
                    {"id": f"c{i}", "component": "Column", "children": [f"c{i + 1}", f"c{i + 1}"]}
                    for i in range(25)
                ]
                + [{"id": "c25", "component": "Column", "children": []}],
            }
        },
    ]
    with pytest.raises(SurfaceValidationError, match="traversal budget"):
        translate_a2ui_to_surface(diamond)

    # Unicode superscript digit index (\u00b2) and leading-zero index ("01") must not crash or match;
    # Button with child Text component must inherit child Text label rather than falling back to verb.
    edge_doc, _ = translate_a2ui_to_surface(
        [
            {"createSurface": {"surfaceId": "s", "root": "root", "title": "Edges"}},
            {"updateDataModel": {"surfaceId": "s", "path": "/arr", "value": ["zero", "one"]}},
            {
                "updateComponents": {
                    "surfaceId": "s",
                    "components": [
                        {"id": "root", "component": "Column", "children": ["t_uni", "t_lz", "btn"]},
                        {"id": "t_uni", "component": "Text", "text": {"path": "/arr/\u00b2"}},
                        {"id": "t_lz", "component": "Text", "text": {"path": "/arr/01"}},
                        {
                            "id": "btn",
                            "component": "Button",
                            "child": "btn_txt",
                            "action": {"name": "refresh"},
                        },
                        {"id": "btn_txt", "component": "Text", "text": "Sync Now"},
                    ],
                }
            },
        ]
    )
    assert len(edge_doc.blocks) == 1
    assert edge_doc.blocks[0].label == "Sync Now"
    assert edge_doc.blocks[0].verbs == ("refresh",)


@pytest.mark.unit
def test_translate_a2ui_rejects_excessive_json_and_component_nesting_without_recursion_error() -> (
    None
):
    """FC-4: deeply nested JSON, v0.8 valueMap, and component trees raise SurfaceValidationError."""
    deep_json = ("[" * 10000) + ("]" * 10000)
    with pytest.raises(SurfaceValidationError, match="nesting"):
        translate_a2ui_to_surface(deep_json)

    nested_entry: dict[str, Any] = {"key": "leaf", "valueString": "v"}
    for idx in range(40):
        nested_entry = {"key": f"k{idx}", "valueMap": [nested_entry]}
    with pytest.raises(SurfaceValidationError, match="nesting depth"):
        translate_a2ui_to_surface(
            [
                {"beginRendering": {"surfaceId": "s", "root": "r"}},
                {"dataModelUpdate": {"surfaceId": "s", "path": "/", "contents": [nested_entry]}},
                {
                    "surfaceUpdate": {
                        "surfaceId": "s",
                        "components": [
                            {"id": "r", "component": {"Text": {"text": {"literalString": "hi"}}}}
                        ],
                    }
                },
            ]
        )

    chain = [
        {"id": f"n{i}", "component": "Column", "children": [f"n{i + 1}"]} for i in range(70)
    ] + [{"id": "n70", "component": "Text", "text": "Leaf"}]
    with pytest.raises(SurfaceValidationError, match="nesting depth"):
        translate_a2ui_to_surface(
            [
                {"createSurface": {"surfaceId": "s", "root": "n0", "title": "Deep"}},
                {"updateComponents": {"surfaceId": "s", "components": chain}},
            ]
        )
