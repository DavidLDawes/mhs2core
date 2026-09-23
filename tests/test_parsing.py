"""Unit tests for parsing.py - pure functions, no hardware needed.

Fixtures are real output captured from the bench grblHAL/RP2040 controller during
this project's own hardware verification (scripts/smoke_test.py runs), not invented
examples.
"""

from mhs2core.parsing import (
    parse_alarm_catalog,
    parse_aux_ports,
    parse_bracket_lines,
    parse_coolant_capabilities,
    parse_error_catalog,
    parse_setting_description,
    parse_newopt_flags,
    parse_settings_dump,
    parse_spindles,
)


def test_parse_bracket_lines_real_dollar_i_output():
    lines = [
        "[VER:1.1f.20260908:]",
        "[OPT:VNMSL,100,1024,3,0]",
        "[AXS:3:XYZ]",
        "[NEWOPT:ENUMS,RT+,ES,REBOOT,TC,SED,RTC]",
        "[FIRMWARE:grblHAL]",
        "[SIGNALS:HSEP]",
        "[DRIVER:RP2040@200MHz]",
    ]
    tags = parse_bracket_lines(lines)
    assert tags["VER"] == "1.1f.20260908:"
    assert tags["AXS"] == "3:XYZ"
    assert tags["FIRMWARE"] == "grblHAL"
    assert tags["DRIVER"] == "RP2040@200MHz"
    assert len(tags) == 7


def test_parse_newopt_flags_real_pico_output_includes_reboot():
    tags = parse_bracket_lines(["[NEWOPT:ENUMS,RT+,ES,REBOOT,TC,SED,RTC]"])
    assert parse_newopt_flags(tags) == {"ENUMS", "RT+", "ES", "REBOOT", "TC", "SED", "RTC"}


def test_parse_newopt_flags_real_simulator_output_has_no_reboot():
    # grblHAL/Simulator's $I (91eda77): its driver sets no hal.reboot, so core omits REBOOT.
    tags = parse_bracket_lines(["[NEWOPT:ENUMS,RT+,TC,SED]", "[DRIVER:Simulator]"])
    assert "REBOOT" not in parse_newopt_flags(tags)


def test_parse_newopt_flags_missing_tag():
    assert parse_newopt_flags({}) == set()


def test_parse_bracket_lines_ignores_non_bracket_lines():
    lines = ["ok", "some banner text", "[TAG:value]"]
    assert parse_bracket_lines(lines) == {"TAG": "value"}


def test_parse_bracket_lines_empty_input():
    assert parse_bracket_lines([]) == {}


def test_parse_bracket_lines_repeated_tag_keeps_the_last():
    assert parse_bracket_lines(["[TAG:first]", "[TAG:second]"]) == {"TAG": "second"}


def test_parse_settings_dump_real_dollar_dollar_output():
    lines = ["$0=5.0", "$1=25", "$2=0", "$9=1", "$10=511", "$11=0.010", "$100=250.000"]
    settings = parse_settings_dump(lines)
    assert settings[0] == "5.0"
    assert settings[1] == "25"
    assert settings[100] == "250.000"
    assert len(settings) == 7


def test_parse_settings_dump_ignores_non_setting_lines():
    lines = ["ok", "[VER:1.1f]", "$5=7"]
    assert parse_settings_dump(lines) == {5: "7"}


def test_parse_settings_dump_empty_input():
    assert parse_settings_dump([]) == {}


def test_parse_setting_description_real_dollar_sed_output():
    lines = ["[SETTINGDESCR:100|Travel resolution in steps per millimeter.]"]
    assert parse_setting_description(lines) == "Travel resolution in steps per millimeter."


def test_parse_setting_description_missing_returns_none():
    assert parse_setting_description(["ok"]) is None


def test_parse_setting_description_handles_a_pipe_in_the_text_itself():
    # partition() splits on the FIRST "|" only - a description containing one of its
    # own must not get truncated.
    lines = ["[SETTINGDESCR:5|Value|with|pipes in it]"]
    assert parse_setting_description(lines) == "Value|with|pipes in it"


# Real $PINS output from the bench board.
_DOLLAR_PINS_OUTPUT = [
    "[PIN:19,Feed hold]",
    "[PIN:20,Cycle start]",
    "[PIN:18,Emergency stop]",
    "[PIN:28,Probe]",
    "[PIN:9,X limit min]",
    "[PIN:10,Y limit min]",
    "[PIN:11,Z limit min]",
    "[PIN:22,Aux in 0,P0]",
    "[PIN:21,Aux in 1,P1]",
    "[PIN:PIO2,X step]",
    "[PIN:PIO3,Y step]",
    "[PIN:PIO4,Z step]",
    "[PIN:5,X dir]",
    "[PIN:6,Y dir]",
    "[PIN:7,Z dir]",
    "[PIN:8,Steppers enable]",
    "[PIN:13,Spindle on]",
    "[PIN:14,Spindle direction]",
    "[PIN:15,Spindle PWM]",
    "[PIN:12,Aux out 0,P0]",
    "[PIN:26,Aux out 1,P1]",
    "[PIN:16,Aux out 5,P2]",
    "[PIN:17,Aux out 6,P3]",
    "[PIN:1,RX,UART1]",
    "[PIN:0,TX,UART1]",
]


def test_parse_aux_ports_real_dollar_pins_output():
    aux = parse_aux_ports(_DOLLAR_PINS_OUTPUT)
    assert aux["in"] == [
        {"index": 0, "label": "P0"},
        {"index": 1, "label": "P1"},
    ]
    assert aux["out"] == [
        {"index": 0, "label": "P0"},
        {"index": 1, "label": "P1"},
        {"index": 5, "label": "P2"},
        {"index": 6, "label": "P3"},
    ]


def test_parse_aux_ports_ignores_non_aux_pins():
    aux = parse_aux_ports(["[PIN:19,Feed hold]", "[PIN:9,X limit min]"])
    assert aux == {"in": [], "out": []}


def test_parse_aux_ports_empty_input():
    assert parse_aux_ports([]) == {"in": [], "out": []}


def test_parse_aux_ports_sorts_by_index():
    aux = parse_aux_ports(["[PIN:1,Aux out 2]", "[PIN:2,Aux out 0]", "[PIN:3,Aux out 1]"])
    assert [e["index"] for e in aux["out"]] == [0, 1, 2]


def test_parse_spindles_real_dollar_spindlesh_output():
    spindles = parse_spindles(["[SPINDLE:0|0|0|*DIRV|PWM|0.0,1000.0]"])
    assert len(spindles) == 1
    s = spindles[0]
    assert s["id"] == 0
    assert s["enabled"] is True
    assert s["name"] == "PWM"
    assert s["rpm_min"] == 0.0
    assert s["rpm_max"] == 1000.0
    assert set(s["capabilities"]) == {"direction", "pwm_invert", "rpm_range_locked", "variable"}


def test_parse_spindles_disabled_spindle_has_a_dash_for_num():
    spindles = parse_spindles(["[SPINDLE:1|-|0|S|Laser|]"])
    assert spindles[0]["enabled"] is False


def test_parse_spindles_no_rpm_range_when_omitted():
    spindles = parse_spindles(["[SPINDLE:0|0|0|D|Relay]"])
    assert spindles[0]["rpm_min"] is None
    assert spindles[0]["rpm_max"] is None


def test_parse_spindles_empty_input():
    assert parse_spindles([]) == []


def test_parse_spindles_ignores_non_spindle_lines():
    assert parse_spindles(["ok", "[VER:1.1f]"]) == []


def test_parse_coolant_capabilities_real_opt_with_mist():
    tags = {"OPT": "VNMSL,100,1024,3,0"}
    assert parse_coolant_capabilities(tags) == {"flood": True, "mist": True}


def test_parse_coolant_capabilities_without_mist_letter():
    tags = {"OPT": "VN,15,255,3,7"}
    assert parse_coolant_capabilities(tags) == {"flood": True, "mist": False}


def test_parse_coolant_capabilities_missing_opt_tag():
    assert parse_coolant_capabilities({}) == {"flood": True, "mist": False}


def test_parse_alarm_catalog_real_dollar_ea_output():
    lines = [
        "[ALARMCODE:1||Hard limit has been triggered. Machine position is likely lost due to sudden halt. Re-homing is highly recommended.]",
        "[ALARMCODE:2||Soft limit alarm. G-code motion target exceeds machine travel. Machine position retained. Alarm may be safely unlocked.]",
    ]
    catalog = parse_alarm_catalog(lines)
    assert catalog[1].startswith("Hard limit has been triggered.")
    assert catalog[2].startswith("Soft limit alarm.")
    assert len(catalog) == 2


def test_parse_alarm_catalog_ignores_other_tags():
    assert parse_alarm_catalog(["[ERRORCODE:1||wrong catalog]", "ok"]) == {}


def test_parse_alarm_catalog_empty_input():
    assert parse_alarm_catalog([]) == {}


def test_parse_error_catalog_real_dollar_ee_output():
    lines = [
        "[ERRORCODE:0||]",
        "[ERRORCODE:1||G-code words consist of a letter and a value. Letter was not found.]",
        "[ERRORCODE:3||'$' system command was not recognized or supported.]",
    ]
    catalog = parse_error_catalog(lines)
    assert catalog[0] == ""  # code 0 has an empty description on the wire, kept not dropped
    assert catalog[1] == "G-code words consist of a letter and a value. Letter was not found."
    assert catalog[3] == "'$' system command was not recognized or supported."
    assert len(catalog) == 3


def test_parse_error_catalog_ignores_other_tags():
    assert parse_error_catalog(["[ALARMCODE:1||wrong catalog]"]) == {}


def test_parse_error_catalog_empty_input():
    assert parse_error_catalog([]) == {}
