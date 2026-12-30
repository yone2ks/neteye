"""DENY_COMMAND_REGEXPS: the shipped defaults and how the rules are read."""
import glob
import os
import tomllib
from pathlib import Path

import ntc_templates
import pytest
import yaml

from neteye.lib.deny_command_regexps import (
    DeniedCommandError,
    DenyCommandRegexps,
    base_device_type,
)
from neteye.lib.import_command_mapper.import_command_mapper import ImportCommandMapper
from neteye.lib.ntc_template_utils.ntc_template_utils import NtcTemplateUtils

SETTINGS_TOML = Path(__file__).resolve().parents[2] / "settings.toml"
# Read the shipped defaults directly, so a developer's settings.local.toml
# cannot change what is tested here.
with open(SETTINGS_TOML, "rb") as settings_file:
    SHIPPED_REGEXPS = tomllib.load(settings_file)["default"]["DENY_COMMAND_REGEXPS"]

# Fixed commands sent by the buttons on the node page (neteye/node/routes.py).
BUTTON_COMMANDS = [
    "show run",
    "show inventory",
    "show version",
    "show ip int brief",
    "show int desc",
    "show ip arp",
    "show ip route",
]


@pytest.fixture(scope="module")
def shipped():
    return DenyCommandRegexps(SHIPPED_REGEXPS)


def _denied(rules, command, device_type="cisco_ios"):
    try:
        rules.validate(command, device_type)
    except DeniedCommandError:
        return True
    return False


class TestShippedDefaults:
    @pytest.mark.parametrize(
        "command",
        [
            "reload",
            "rel",
            "RELOAD in 5",
            "conf t",
            "configure terminal",
            "config system interface",
            "erase startup-config",
            "write erase",
            "wr er",
            "show version ; reload",
        ],
    )
    def test_denied(self, shipped, command):
        assert _denied(shipped, command)

    @pytest.mark.parametrize(
        "command",
        [
            "show version",
            "show run | include err|reload",
            "show logging | include config",
            "show interfaces description",
            "show running-config | section interface",
            "show configuration",
            "write terminal",
        ],
    )
    def test_accepted(self, shipped, command):
        assert not _denied(shipped, command)

    def test_no_rule_for_a_single_device_type(self):
        assert set(SHIPPED_REGEXPS) == {"all"}

    @pytest.mark.parametrize("command", BUTTON_COMMANDS)
    def test_button_commands_accepted(self, shipped, command):
        assert not _denied(shipped, command)

    @pytest.mark.parametrize(
        "path",
        sorted(glob.glob(os.path.join(ImportCommandMapper.MAPPING_DIR, "*.yml"))),
        ids=os.path.basename,
    )
    def test_import_commands_accepted(self, shipped, path):
        device_type = Path(path).stem
        with open(path) as mapping_yaml:
            mapping = yaml.safe_load(mapping_yaml)
        commands = [entry["command"] for entries in mapping.values() for entry in entries]
        assert commands
        assert [c for c in commands if _denied(shipped, c, device_type)] == []

    def test_suggested_commands_accepted(self, shipped, monkeypatch):
        # The command field on the node page suggests ntc-templates commands.
        monkeypatch.setenv(
            "NET_TEXTFSM", str(Path(ntc_templates.__file__).parent / "templates")
        )
        utils = NtcTemplateUtils()
        platforms = set(utils.ntc_template_index_df["Platform"].str.strip())
        assert platforms
        denied = [
            (platform, command)
            for platform in platforms
            for command in utils.get_command_list(platform)
            if _denied(shipped, command, platform)
        ]
        assert denied == []


class TestReadingRules:
    def test_empty_table_denies_nothing(self):
        assert not _denied(DenyCommandRegexps({}), "reload")

    def test_key_is_case_insensitive(self):
        rules = DenyCommandRegexps({"ALL": ["^foo"], "Cisco_NXOS": ["^bar"]})
        assert _denied(rules, "foo", "cisco_ios")
        assert _denied(rules, "bar", "cisco_nxos")

    def test_rule_for_another_device_type_does_not_apply(self):
        rules = DenyCommandRegexps({"cisco_nxos": ["^install"]})
        assert not _denied(rules, "install all", "cisco_ios")
        assert _denied(rules, "install all", "cisco_nxos")

    def test_transport_suffix_is_ignored(self):
        rules = DenyCommandRegexps({"fortinet": ["^execute reboot"]})
        assert _denied(rules, "execute reboot", "fortinet_ssh")

    def test_unknown_device_type_gets_all_only(self):
        rules = DenyCommandRegexps({"all": ["^foo"], "cisco_nxos": ["^bar"]})
        assert _denied(rules, "foo", None)
        assert not _denied(rules, "bar", "")

    def test_message_names_setting_and_regexp(self):
        with pytest.raises(DeniedCommandError, match=r"DENY_COMMAND_REGEXPS: '\^foo'"):
            DenyCommandRegexps({"all": ["^foo"]}).validate("foo", "cisco_ios")

    @pytest.mark.parametrize(
        "value, message",
        [
            (["^foo"], "must be a table"),
            ({"cisco_ios_telnet": ["^foo"]}, "unknown device type 'cisco_ios_telnet'"),
            ({"cisco_iosx": ["^foo"]}, "unknown device type"),
            ({"all": "^foo"}, "must be a list of strings"),
            ({"all": [1]}, "must be a list of strings"),
            ({"all": ["("]}, r"invalid regexp '\('"),
        ],
    )
    def test_invalid_setting_is_refused(self, value, message):
        with pytest.raises(ValueError, match=message):
            DenyCommandRegexps(value)


@pytest.mark.parametrize(
    "device_type, expected",
    [
        ("cisco_ios", "cisco_ios"),
        ("cisco_ios_telnet", "cisco_ios"),
        ("cisco_ios_serial", "cisco_ios"),
        ("fortinet_ssh", "fortinet"),
    ],
)
def test_base_device_type(device_type, expected):
    assert base_device_type(device_type) == expected
