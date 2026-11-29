import json
import subprocess
import sys

import pytest

from rpkbin.flow import Flow, FlowSession, Parser


def waveform(source, **kwargs):
    from rpkbin.flow import ViewSpec

    return ViewSpec.waveform(
        "rtl", source=source, axis={"field": "tick", "origin": 10**22},
        series={"mode": "long", "id_field": "signal", "value_field": "value",
                "value_type": "bit"}, **kwargs,
    )


def test_views_are_detached_and_digest_is_canonical():
    parser = Parser("rtl", lambda ctx, line: None)
    from rpkbin.flow import ViewSpec

    axis = {"field": "cycle", "fallback": ["seq"]}
    item = {"id": "snr", "field": "snr", "type": "number"}
    spec = ViewSpec.xy_line("tdd", source=parser, axis=axis,
                           series={"mode": "wide", "items": [item]})
    axis["field"] = "wrong"
    item["type"] = "state"
    with pytest.raises(TypeError):
        spec.axis["field"] = "wrong"
    flow = Flow("example", parsers=[parser], views=[spec])
    exported = FlowSession(flow)._snapshot()["views"]
    assert json.loads(json.dumps(exported)) == exported
    assert exported["items"][0]["axis"]["field"] == "cycle"
    assert exported["items"][0]["series"]["items"][0]["type"] == "number"
    assert exported["items"][0]["series"]["defaults"] == []
    assert exported["digest"] == FlowSession(flow)._snapshot()["views"]["digest"]
    assert exported["digest"] != FlowSession(
        Flow("example", parsers=[parser], views=[waveform(parser)])
    )._snapshot()["views"]["digest"]


def test_view_long_fields_max_signals_defaults_and_text_angles():
    from rpkbin.flow import ViewSpec

    parser = Parser("rtl", lambda ctx, line: None)
    base = ViewSpec.waveform(
        "rtl",
        source=parser,
        axis={"field": "tick"},
        series={"mode": "long", "id_field": "sig", "value_field": "val"},
    )
    equivalent = ViewSpec.waveform(
        "rtl",
        source=parser,
        axis={"field": "tick"},
        series={
            "mode": "long",
            "id_field": "sig",
            "value_field": "val",
            "type_field": None,
            "bits_field": None,
            "frac_bits_field": None,
            "signed_field": None,
            "radix_field": None,
            "unit_field": None,
            "label_field": None,
            "max_signals": 4096,
        },
    )
    assert base.to_json() == equivalent.to_json()
    assert base.to_json()["series"]["defaults"] == []
    assert "max_signals" not in equivalent.to_json()["series"]
    assert "type_field" not in equivalent.to_json()["series"]
    assert FlowSession(Flow("a", parsers=[parser], views=[base]))._snapshot()["views"]["digest"] == (
        FlowSession(Flow("a", parsers=[parser], views=[equivalent]))._snapshot()["views"]["digest"]
    )

    custom = ViewSpec.waveform(
        "rtl2",
        title="<RTL>",
        source=parser,
        axis={"field": "tick", "label": "Time <ns>"},
        series={
            "mode": "long",
            "id_field": "sig",
            "value_field": "val",
            "type_field": "t",
            "bits_field": "w",
            "frac_bits_field": "fb",
            "signed_field": "s",
            "radix_field": "r",
            "unit_field": "u",
            "label_field": "lbl",
            "max_signals": 128,
        },
    )
    cjson = custom.to_json()
    assert cjson["title"] == "<RTL>"
    assert cjson["series"]["max_signals"] == 128
    assert cjson["series"]["type_field"] == "t"

    for bad_max in (0, -1, 1_000_001, True, "16"):
        with pytest.raises(ValueError):
            ViewSpec.waveform(
                "bad",
                source=parser,
                axis={"field": "tick"},
                series={"mode": "long", "id_field": "sig", "value_field": "val", "max_signals": bad_max},
            )

    # Scientific charts allow label_field/unit_field/max_signals, but reject bus/type pointers.
    sci_ok = ViewSpec.xy_line(
        "xy",
        source=parser,
        axis={"field": "x"},
        series={
            "mode": "long",
            "id_field": "sig",
            "value_field": "val",
            "label_field": "lbl",
            "unit_field": "u",
            "max_signals": 64,
        },
    )
    assert sci_ok.series["defaults"] == ()
    assert sci_ok.to_json()["series"]["defaults"] == []
    assert sci_ok.series["max_signals"] == 64

    for disallowed in ("type_field", "bits_field", "frac_bits_field", "signed_field", "radix_field"):
        with pytest.raises(ValueError, match="Scientific chart series must be numeric"):
            ViewSpec.xy_line(
                "bad_sci",
                source=parser,
                axis={"field": "x"},
                series={"mode": "long", "id_field": "sig", "value_field": "val", disallowed: "f"},
            )

    with pytest.raises(ValueError, match="__auto__ is reserved"):
        ViewSpec.waveform(
            "__auto__",
            source=parser,
            axis={"field": "tick"},
            series={"mode": "long", "id_field": "sig", "value_field": "val"},
        )

    with pytest.raises(ValueError):
        ViewSpec.waveform(
            "ctrl",
            title="bad\x00title",
            source=parser,
            axis={"field": "tick"},
            series={"mode": "long", "id_field": "sig", "value_field": "val"},
        )


def test_view_rejects_invalid_sources_duplicate_ids_and_executable_options():
    parser = Parser("rtl", lambda ctx, line: None)
    spec = waveform(parser)
    with pytest.raises(ValueError):
        Flow("example", parsers=[Parser("rtl", lambda ctx, line: None)], views=[spec])
    with pytest.raises(ValueError):
        Flow("example", parsers=[parser], views=[spec, spec])
    for options in ({"callback": lambda: None}, {"radix": "<script>"}, {"bins": float("inf")}):
        with pytest.raises((TypeError, ValueError)):
            waveform(parser, options=options)


def test_view_import_is_standalone():
    subprocess.run([sys.executable, "-c", """
import sys
from rpkbin.flow import ViewSpec
assert not any(n.startswith(('rpkbin.wave', 'rpkbin.jobcore')) for n in sys.modules)
"""], check=True)
