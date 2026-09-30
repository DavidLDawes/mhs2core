"""registry.py (bench/boards.json) and scripts/mcp_config.py's config building."""

import importlib.util
from pathlib import Path

import pytest

from mhs2core.registry import RegistryError, parse

ROOT = Path(__file__).resolve().parent.parent


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BENCH = {
    "format": 1,
    "devices": [
        {"id": "cnc", "kind": "grblhal", "board": "pico", "chip": "rp2040", "role": "cnc",
         "usb_serial": None, "limits": "limits/cnc.json"},
        {"id": "cnc-2", "kind": "grblhal", "board": "pico2", "chip": "rp2350", "chip_rev": "A2",
         "role": "cnc", "usb_serial": "04A8F0064465D11", "limits": "limits/cnc.json"},
        {"id": "3d-camera", "kind": "revopoint", "model": "POP 2", "role": "3d-camera", "usb_serial": None},
    ],
}


def test_parse_the_bench_file(tmp_path):
    devices = parse(BENCH, base=tmp_path)
    assert [d.id for d in devices] == ["cnc", "cnc-2", "3d-camera"]
    cnc2 = devices[1]
    assert (cnc2.expected_driver, cnc2.chip_rev, cnc2.usb_serial) == ("RP2350", "A2", "04A8F0064465D11")
    assert cnc2.limits == (tmp_path / "limits" / "cnc.json").resolve()
    assert devices[0].expected_driver == "RP2040"
    assert devices[2].expected_driver is None and devices[2].limits is None


def test_the_real_registry_parses():
    real = ROOT.parent / "bench" / "boards.json"
    if not real.is_file():
        pytest.skip("not in the Controller layout")
    from mhs2core.registry import load
    assert {d.id for d in load(real)} >= {"cnc", "cnc-2"}


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r.update(format=2), "format"),
    (lambda r: r["devices"][1].update(id="CNC-2"), "invalid device id"),
    (lambda r: r["devices"][1].update(id="cnc"), "appears twice"),
    (lambda r: r["devices"][0].update(usb_serial="04A8F0064465D11"), "same usb_serial"),
    (lambda r: r["devices"][0].update(kind="plotter"), "kind must be"),
    (lambda r: r["devices"][0].update(chip="esp32"), "chip must be"),
])
def test_registry_mistakes_are_refused(tmp_path, mutate, message):
    import copy
    raw = copy.deepcopy(BENCH)
    mutate(raw)
    with pytest.raises(RegistryError, match=message):
        parse(raw, base=tmp_path)


def test_mcp_config_one_server_per_selectable_device(tmp_path):
    mcp_config = load_script("mcp_config")
    config, notes = mcp_config.build(parse(BENCH, base=tmp_path), "PY", None)
    servers = config["mcpServers"]
    assert list(servers) == ["cnc-2"]
    env = servers["cnc-2"]["env"]
    assert env["MHS_SERIAL_PORT"] == "hwgrep://SER=04A8F0064465D11"
    assert env["MHS_DEVICE_ID"] == "cnc-2"
    assert env["MHS_EXPECT_DRIVER"] == "RP2350"
    assert env["MHS_LIMITS_CONFIG"].endswith("cnc.json")
    assert servers["cnc-2"]["args"] == ["-m", "mhs2core.server"]
    assert any("cnc: left out" in n for n in notes)
    assert any("3d-camera: left out" in n for n in notes)


def test_mcp_config_includes_the_camera_when_told_where_things_are(tmp_path):
    mcp_config = load_script("mcp_config")
    raw = {**BENCH, "devices": [dict(BENCH["devices"][2], usb_serial="POP2X")]}
    revo = {"python": "RPY", "bridge": "revo-bridge.exe", "bridge_path": "C:/Qt/bin", "scan_dir": "C:/scans"}
    config, _ = mcp_config.build(parse(raw, base=tmp_path), "PY", revo)
    cam = config["mcpServers"]["3d-camera"]
    assert cam["command"] == "RPY" and cam["args"] == ["-m", "mhs2revo.server"]
    assert cam["env"]["MHS_DEVICE_ID"] == "3d-camera"
    assert cam["env"]["MHS_REVO_BRIDGE_PATH"] == "C:/Qt/bin"
