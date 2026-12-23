"""Unit tests for capabilities.py's build_capabilities()/_describe_machine() - the pure part
of device://{id}/capabilities, driven with real captured controller output (the bench
Pico's $$ and $I) rather than a link. Importing mhs2core.server doesn't open a port.
"""

from mhs2core.limits import LimitsConfig
from mhs2core.parsing import parse_bracket_lines
from mhs2core.capabilities import build_capabilities, setting_bit0

# The bench Pico's relevant $$ values (captured 2026-09-22): homing, hard and soft
# limits all off; 3 axes; max rate 500 mm/min, accel 10 mm/sec^2, travel 200 mm.
PICO_SETTINGS = {
    20: "0", 21: "0", 22: "0",
    100: "250.00000", 101: "250.00000", 102: "250.00000",
    110: "500.000", 111: "500.000", 112: "500.000",
    120: "10.000", 121: "10.000", 122: "10.000",
    130: "200.000", 131: "200.000", 132: "200.000",
}
PICO_INFO = parse_bracket_lines([
    "[VER:1.1f.20260908:]",
    "[OPT:VNMSL,100,1024,3,0]",
    "[NEWOPT:ENUMS,RT+,ES,REBOOT,TC,SED,RTC]",
    "[DRIVER:RP2040@200MHz]",
])
SIM_INFO = parse_bracket_lines([
    "[VER:1.1f.20260923:]",
    "[OPT:VNML+,100,1024,3,0]",
    "[NEWOPT:ENUMS,RT+,TC,SED]",
    "[DRIVER:Simulator]",
])
NO_PORTS = {"in": [], "out": []}
NO_LIMITS = LimitsConfig(axes={})
X_LIMITED = LimitsConfig.from_dict(
    {"X": {"min": 0, "max": 20, "max_velocity": 200, "max_acceleration": 5}}
)


def build(settings=PICO_SETTINGS, info=PICO_INFO, limits=NO_LIMITS) -> dict:
    return build_capabilities("pico1", settings, NO_PORTS, [], info, limits)


def test_axes_carry_controller_ceilings():
    caps = build()
    assert [a["name"] for a in caps["axes"]] == ["X", "Y", "Z"]
    x = caps["axes"][0]
    assert (x["max_travel"], x["max_rate"], x["acceleration"]) == (200.0, 500.0, 10.0)
    assert x["mhs_limits"] is None


def test_axes_carry_mhs_limits_when_configured():
    caps = build(limits=X_LIMITED)
    assert caps["axes"][0]["mhs_limits"] == {
        "min": 0.0, "max": 20.0, "max_velocity": 200.0, "max_acceleration": 5.0,
    }
    assert caps["axes"][1]["mhs_limits"] is None
    assert caps["safety"]["mhs_limits_configured"] is True


def test_safety_flags_from_pico_settings_are_all_off():
    assert build()["safety"] == {
        "homing_enabled": False,
        "hard_limits_enabled": False,
        "soft_limits_enabled": False,
        "mhs_limits_configured": False,
    }


def test_setting_bit0_reads_only_the_enable_bit():
    # $22 = 3 is homing enabled + single-axis commands; $22 = 2 is NOT enabled.
    assert setting_bit0({22: "3"}, 22) is True
    assert setting_bit0({22: "2"}, 22) is False
    assert setting_bit0({}, 22) is None


def test_reboot_supported_distinguishes_pico_from_simulator():
    assert build(info=PICO_INFO)["reboot_supported"] is True
    assert build(info=SIM_INFO)["reboot_supported"] is False


def test_firmware_and_driver_from_dollar_i():
    caps = build()
    assert caps["firmware"] == "1.1f.20260908"
    assert caps["driver"] == "RP2040@200MHz"


def test_description_for_the_bench_pico_says_what_is_off():
    text = build()["description"]
    assert text.startswith("3-axis grblHAL 1.1f.20260908 controller on RP2040@200MHz (X, Y, Z).")
    assert "Homing is disabled ($22)" in text
    assert "hard limit switches off ($21), soft limits off ($20)" in text
    assert "not enforcing any position or speed limits (MHS_LIMITS_CONFIG is not set)" in text
    assert "max rate is 500 mm/min per axis" in text
    assert "can reboot on request" in text


def test_description_with_limits_names_restricted_and_unrestricted_axes():
    text = build(limits=X_LIMITED)["description"]
    assert "mhs2core enforces X in [0, 20] mm at <= 200 mm/min; Y, Z are unrestricted by mhs2core." in text


def test_description_with_homing_enabled():
    settings = {**PICO_SETTINGS, 22: "1"}
    text = build(settings=settings)["description"]
    assert "Homing is enabled ($22)." in text
    assert "power-up" not in text


def test_description_on_the_simulator_says_it_cannot_reboot():
    text = build(info=SIM_INFO)["description"]
    assert "on Simulator" in text
    assert "cannot reboot on request" in text


def test_description_with_config_covering_no_present_axis():
    a_only = LimitsConfig.from_dict(
        {"A": {"min": 0, "max": 90, "max_velocity": 100, "max_acceleration": 5}}
    )
    text = build(limits=a_only)["description"]
    assert "covers none of these axes" in text
