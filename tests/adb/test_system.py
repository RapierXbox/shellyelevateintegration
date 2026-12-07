"""System install: route detection, gen1 commands and the gen2 payload (adb/system.py)."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from custom_components.shellyelevateintegration.adb import system

GEN2 = (
    "sdk=30\ndebuggable=0\nshell_uid=2000\ngen2_script=/system/bin/check_stargate_update.sh\n"
    "stock=package:/system/priv-app/Stargate/Stargate.apk\nstock_disabled=0\nstock_version=2.8.5-b566114e7\n"
    "display_id=20261108-215335/2.8.5-b566114e7\nincremental=eng.1\napp=package:/data/app/x/base.apk\n"
    "priv_app=\nowner=0\n"
)
GEN1 = "sdk=24\ndebuggable=1\nshell_uid=2000\ngen2_script=\nstock=package:/system/priv-app/Stargate.apk\nowner=0\n"
MANIFEST = {"name": "WallDisplayV2", "version": "2.8.5", "build_id": "20261108-215335/2.8.5-b566114e7"}


def _zip(files: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def test_parse_route_gen2() -> None:
    """Newer models refuse adb root and have the stock update script."""
    route = system.parse_route(GEN2)
    assert route.method == "gen2"
    assert route.sdk == 30
    assert route.stock_version == "2.8.5-b566114e7"
    assert route.build_id_hint == "20261108-215335/2.8.5-b566114e7"
    assert route.app_installed
    assert not route.priv_app
    assert not route.device_owner
    assert route.incremental == "eng.1"
    assert route.as_dict()["method"] == "gen2"


def test_parse_route_gen1_and_none() -> None:
    """adb root wins; a hidden or disabled stock app leaves no route on the newer models."""
    route = system.parse_route(GEN1)
    assert route.method == "gen1"
    assert route.build_id_hint is None
    assert system.parse_route(GEN1 + "priv_app=/system/priv-app/ShellyElevateV2\n").priv_app
    assert system.parse_route(GEN2.replace("stock_disabled=0", "stock_disabled=1")).method is None
    assert system.parse_route(GEN2.replace("stock=package:", "stock=")).method is None
    assert system.parse_route("garbage").method is None
    assert system.parse_route(GEN2.replace("owner=0", "owner=1")).device_owner
    assert system.parse_route(GEN2.replace("shell_uid=2000", "shell_uid=0")).method == "gen1"


@pytest.mark.parametrize(
    ("home", "other"),
    [
        ("l.l/l.l.MainActivity", True),
        ("cloud.shelly.stargate/.MainActivity", False),
        ("android/com.android.internal.app.ResolverActivity", False),
        ("No activity found", False),
        ("", False),
    ],
)
def test_other_home(home: str, other: bool) -> None:
    """Only another app as the default home app counts (the older models then disable the stock app)."""
    assert system.parse_route(GEN1 + f"home={home}\n").other_home is other


@pytest.mark.parametrize(
    ("official", "installed", "match"),
    [
        ("2.8.5", "2.8.5-b566114e7", "same"),
        ("2.8.5", "2.8.5", "same"),
        ("2.8.5", "2.8.2-7bb488885", "newer"),
        ("2.8.2", "2.8.5-b566114e7", "older"),
        ("2.10.0", "2.9.9", "newer"),
        ("2.8.5", None, "unknown"),
        ("", "2.8.5", "unknown"),
    ],
)
def test_compare_firmware(official: str, installed: str | None, match: str) -> None:
    """A lost race installs the official zip: only the same or (allowed) a newer one."""
    assert system.compare_firmware(official, installed) == match


def test_payload_manifest() -> None:
    """A genuine manifest of the installed version is used as it is, otherwise one is built."""
    route = system.parse_route(GEN2)
    raw = json.dumps(MANIFEST)
    assert system.payload_manifest(raw, route) == raw
    older = json.dumps(MANIFEST | {"version": "2.8.2", "build_id": "old"})
    built = json.loads(system.payload_manifest(older, route))
    assert built == {"name": "WallDisplayV2", "version": "2.8.5-b566114e7", "build_id": MANIFEST["build_id"]}
    assert json.loads(system.payload_manifest(None, route))["name"] == "WallDisplayV2"
    # no prop with the build id shape: ro.build.version.incremental, like install.py
    plain = system.parse_route(GEN2.replace("display_id=20261108-215335/2.8.5-b566114e7", "display_id=x"))
    assert json.loads(system.payload_manifest(older, plain))["build_id"] == "eng.1"


def test_payload_script() -> None:
    """Install, install with the owner swap, and restore."""
    manifest = json.dumps(MANIFEST)
    plain = system.payload_script(manifest, "install")
    assert 'pm install -r -g -d "/data/local/tmp/ShellyElevateV2.apk"' in plain
    assert "device owner files ready" not in plain
    assert f"VERSION='{MANIFEST['build_id']}'" in plain
    assert "\r" not in plain
    for marker in ("TMPDIR", "PKGNAME", "ADMINCOMP", "OWNERFILES", "STOCKRE", "PORTNUM", "VERSIONLINE"):
        assert marker not in plain
    owner = system.payload_script(manifest, "install", device_owner=True)
    assert "device owner files ready: 1" in owner
    # the owner files get the full form like android writes it and dpm gets the short one
    assert "se_full=me.rapierxbox.shellyelevatev2/me.rapierxbox.shellyelevatev2.ShellyDeviceAdminReceiver" in owner
    assert 'dpm set-active-admin --user 0 "$se_admin"' in owner
    assert "se_admin=me.rapierxbox.shellyelevatev2/.ShellyDeviceAdminReceiver" in owner
    assert r"s#cloud\.shelly\.stargate/" in owner
    # only the owner file and the stock admins leftover are swapped and locked
    assert "for se_f in /data/system/device_owner_2.xml /data/system/device_admins.xml; do" in owner
    assert "device_policies.xml" not in owner
    # dpm runs once the owner files are locked
    assert owner.index("locked $se_f") < owner.index("dpm set-active-admin")
    for marker in ("SWAPFILES", "ADMINFULL", "PKGRE", "POLICYFILE"):
        assert marker not in owner
    restore = system.payload_script(manifest, "restore")
    assert "pm install" not in restore
    assert ".sestock" in restore
    # every file an older run may have locked is unlocked and our admin record leaves device_policies.xml
    assert "/data/system/device_policies.xml /data/system/users/0/device_policies.xml; do" in restore
    assert "se_p=/data/system/device_policies.xml" in restore
    assert r"me\.rapierxbox\.shellyelevatev2\/[^\"]*ShellyDeviceAdminReceiver" in restore
    assert r"<\/admin>" in restore
    assert system.ADMIN_REMOVE_FAILED in restore
    for marker in ("OWNERFILES", "PKGRE", "POLICYFILE"):
        assert marker not in restore
    # a build id the shell could misread is left out
    assert "VERSION=" not in system.payload_script(json.dumps(MANIFEST | {"build_id": "a'b"}), "install")


def test_payload_trusts_adb_key() -> None:
    """The install payload adds the key to adb_keys as root and only logs a failure."""
    # a key that looks like placeholders stays as it is
    key = "TMPDIRPKGNAME+/= homeassistant@x"
    script = system.payload_script(json.dumps(MANIFEST), "install", adb_key=key)
    line = next(line for line in script.splitlines() if "adb_keys" in line)
    assert line.strip().startswith("if mkdir -p /data/misc/adb")
    assert "'TMPDIRPKGNAME+/= homeassistant@x' >> /data/misc/adb/adb_keys" in line
    assert "chmod 0640 /data/misc/adb/adb_keys" in line
    assert 'else echo "warn: could not trust the adb key"; fi' in line
    assert "ADBKEYLINE" not in script
    # the key comes before the owner swap and the end of the payload
    assert script.index("adb_keys") < script.index("payload done")
    assert "adb_keys" not in system.payload_script(json.dumps(MANIFEST), "install")
    assert "adb_keys" not in system.payload_script(json.dumps(MANIFEST), "restore", adb_key=key)


def test_build_payload() -> None:
    """The zip carries the manifest and the script the stock updater sources."""
    data = system.build_payload(json.dumps(MANIFEST), "install", device_owner=True)
    assert system.read_zip_manifest(data) == json.dumps(MANIFEST)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert "ShellyDeviceAdminReceiver" in zf.read("META-INF/com/google/android/updater-script").decode()
    assert system.read_zip_manifest(b"not a zip") is None
    assert system.read_zip_manifest(_zip({"other.txt": "x"})) is None
    assert system.parse_manifest("[1]") == {}
    assert system.parse_manifest("{") == {}


def test_watcher_and_arm() -> None:
    """The watcher only swaps after the arm marker of this run."""
    script = system.watcher_script("SE_ARM_abc").decode()
    assert '*"SE_ARM_abc"*)' in script
    assert "mv /data/local/tmp/payload.zip /data/local/tmp/official.zip" in script
    assert "logcat -s ShellyWallDisplay" in script
    assert system.arm_command("SE_ARM_abc").startswith("log -p E -t ShellyWallDisplay SE_ARM_abc")


def test_watcher_detached() -> None:
    """The watcher runs in its own session and holds no part of the shell stream.

    A plain background job inside sh -c dies when the python ADB client closes the stream.
    """
    command = system.START_WATCHER
    assert "setsid /system/bin/sh -c '/data/local/tmp/watcher.sh'" in command
    # the job is sent to the background outside the quotes with all three streams redirected
    outside = command.split("'")[-1]
    assert "</dev/null" in outside
    assert f">{system.WATCHER_OUT} 2>&1" in outside
    assert outside.rstrip().endswith("& sleep 1")
    assert system.WATCHER_OUT in system.CLEANUP


def test_apk_has_admin_receiver() -> None:
    """Only app versions with the receiver can be the device owner."""
    assert system.apk_has_admin_receiver(_zip({"classes.dex": b"..LShellyDeviceAdminReceiver;.."}))
    assert system.apk_has_admin_receiver(_zip({"classes.dex": b"x", "classes2.dex": b"ShellyDeviceAdminReceiver"}))
    assert not system.apk_has_admin_receiver(_zip({"classes.dex": b"other", "res/x": b"ShellyDeviceAdminReceiver"}))
    assert not system.apk_has_admin_receiver(b"junk")


def test_owner_status() -> None:
    """Owner and enabled admin as dumpsys device_policy reports them."""
    dump = (
        "Current Device Policy Manager state:\n"
        "  Device Owner:\n"
        "    admin=ComponentInfo{me.rapierxbox.shellyelevatev2/"
        "me.rapierxbox.shellyelevatev2.ShellyDeviceAdminReceiver}\n"
        "  Enabled Device Admins (User 0, provisioningState: 3):\n"
        "    me.rapierxbox.shellyelevatev2/.ShellyDeviceAdminReceiver:\n"
        "      uid=10080\n"
        "  Other:\n"
        "    me.rapierxbox.shellyelevatev2/.Something\n"
    )
    assert system.owner_status(dump) == (True, True)
    stock = dump.replace("me.rapierxbox.shellyelevatev2", "cloud.shelly.stargate")
    assert system.owner_status(stock) == (False, False)
    # how the stock firmware runs: an owner with no active admin
    owner_only = dump.split("  Enabled")[0] + "  Enabled Device Admins (User 0, provisioningState: 0):\n  \n"
    assert system.owner_status(owner_only) == (True, False)
    assert system.owner_status("") == (False, False)


def test_gen1_commands() -> None:
    """The APK is labelled, the touch rc written and /system made read-only again."""
    commands = dict(system.gen1_finish_commands())
    assert list(commands) == ["priv_app", "init_rc", "remount_ro", "adb_tcp_persist"]
    # with a key it is trusted for good, as root without su (adbd runs as root)
    keyed = dict(system.gen1_finish_commands("QUFBQQ== homeassistant@x"))
    assert list(keyed)[-1] == "adb_key_root"
    assert "QUFBQQ== homeassistant@x" in keyed["adb_key_root"]
    assert "chown system:shell /data/misc/adb/adb_keys" in keyed["adb_key_root"]
    assert not keyed["adb_key_root"].startswith("su ")
    assert (
        "chcon u:object_r:system_file:s0 /system/priv-app/ShellyElevateV2/ShellyElevateV2.apk" in commands["priv_app"]
    )
    assert "chmod 0664 /dev/input/event15" in commands["init_rc"]
    assert "echo ready" in system.GEN1_PREPARE
