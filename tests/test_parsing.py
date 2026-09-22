"""Unit tests for parsing.py - pure functions, no hardware needed.

Fixtures are real output captured from the bench grblHAL/RP2040 controller during
this project's own hardware verification (scripts/smoke_test.py runs), not invented
examples.
"""

from mhs2core.parsing import (
    parse_bracket_lines,
    parse_setting_description,
    parse_settings_dump,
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
