"""Geometry regression in real Qt, using synthetic long labels and cache notes.

falsified_by: 2026-09-06, extracted commit 1a7c8d5: popup at 612 logical px
extended beyond its viewport; tooltip at 360 px overflowed tiles and header.
Both return exit 1 with layout_probe.py; the repaired views return 0.
The September 6 follow-up also checks five clickable provider selectors, icon
containment inside the ring aperture, and metric fonts at least 10 pt with an
11 pt desktop font. Fifteen surface/width/scale combinations are covered.
This checks geometry and interaction, not actual Plasma popup placement,
translations, contrast perception, or human visual acceptance.
"""

import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "plasmoid/org.tatan.aiquota/contents/ui"
PROBE = ROOT / "tests/qml/layout_probe.py"


@pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None,
    reason="Native geometry test requires PySide6 and Plasma QML modules",
)
@pytest.mark.parametrize("scale", ["1", "1.25", "2"])
@pytest.mark.parametrize(
    ("surface", "width"),
    [
        ("popup", 528),
        ("popup", 792),
        ("tooltip", 360),
        ("tooltip", 572),
        ("compact", 216),
    ],
)
def test_text_stays_within_its_column_and_viewport(surface, width, scale):
    env = dict(
        os.environ,
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
        QT_SCALE_FACTOR=scale,
    )
    run = subprocess.run(
        [sys.executable, str(PROBE), str(UI), surface, str(width)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    result = json.loads(run.stdout)
    if surface == "popup":
        assert result["selected_visits"] == [
            "claude",
            "codex",
            "gemini",
            "copilot",
            "deepseek",
        ], result
        assert result["text_count"] >= 25, result
    elif surface == "tooltip":
        assert result["text_count"] >= 12, result
    expected_icons = 1 if surface == "tooltip" else 5
    assert len(result["icons"]) == expected_icons, result
    for icon in result["icons"]:
        assert icon["source"] and icon["width"] > 0, icon
        # El +5 % se aplica hacia adentro. El borde exterior y el recuadro base del
        # icono no cambian: primero se consume parte del pixel de aire que separa
        # el recuadro de los anillos; solo una escala mayor podria forzar el clamp.
        assert icon["ring_scale"] == pytest.approx(1.05), icon
        assert icon["ring_width"] == pytest.approx(
            icon["base_ring_width"] * 1.05
        ), icon
        expected_scale = 1.1025 if icon["provider"] in ("codex", "gemini") else 1.05
        assert icon["icon_scale"] == pytest.approx(expected_scale), icon
        base_aperture = max(
            0,
            icon["ring_outer_edge"]
            - (
                icon["base_ring_width"]
                if icon["single_ring"]
                else 2 * icon["base_ring_width"] + icon["base_ring_gap"]
            )
            - 1,
        )
        expected_gap = icon["base_ring_gap"] * 0.95
        if not icon["single_ring"]:
            expected_gap = max(
                1,
                min(
                    expected_gap,
                    icon["ring_outer_edge"]
                    - 2 * icon["ring_width"]
                    - base_aperture * expected_scale
                    - 0.02,
                ),
            )
        assert icon["ring_gap"] == pytest.approx(expected_gap), icon
        assert icon["content_size"] == pytest.approx(
            base_aperture * math.sqrt(2), abs=0.01
        ), icon
        # Decisión humana 2026-10-29: Codex y Gemini crecen otro 5 % acumulativo;
        # Gemini se desplaza 0,5 px lógicos a la izquierda. Los demás conservan
        # escala y centro geométrico.
        assert icon["width"] == pytest.approx(
            icon["content_size"] * expected_scale
        ), icon
        assert icon["height"] == pytest.approx(icon["width"]), icon
        expected_dx = -0.5 if icon["provider"] == "gemini" else 0
        assert icon["center_dx"] == pytest.approx(expected_dx, abs=0.01), icon
        assert icon["center_dy"] == pytest.approx(0, abs=0.01), icon
        actual_inner_edge = icon["ring_outer_edge"] - (
            icon["ring_width"]
            if icon["single_ring"]
            else 2 * icon["ring_width"] + icon["ring_gap"]
        )
        assert actual_inner_edge > icon["aperture"], icon
        # El recuadro crece dentro del aire que dejó el engrosado de anillos: incluso
        # su esquina más lejana debe quedar antes del borde interno del anillo.
        assert (
            math.hypot(icon["width"], icon["height"]) / 2
            < actual_inner_edge
        ), icon
    if surface != "compact":
        assert result["metric_fonts"] and min(result["metric_fonts"]) >= 10, result
    assert result["overflow"] == [], result
    for error in ("TypeError", "ReferenceError", "Binding loop", "recursive rearrange"):
        assert error not in run.stderr, run.stderr
