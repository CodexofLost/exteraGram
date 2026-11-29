#!/usr/bin/env python3
"""Verify built APKs with aapt2 against ScreenCast or stock exteraGram expectations."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import shutil
import subprocess
import sys

TILE_SERVICE_NAME = "com.exteragram.messenger.screencast.ScreenCastTileService"
INIT_PROVIDER_NAME = "com.exteragram.messenger.screencast.ScreenCastInitProvider"


def run_aapt2(aapt2_bin: str, *args: str) -> str:
    proc = subprocess.run(
        [aapt2_bin, *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def parse_manifest_elements(xmltree_out: str) -> list[tuple[str, dict[str, str], list[str]]]:
    """Parse flat aapt2 dump xmltree blocks for top-level element inspection."""
    blocks: list[tuple[str, dict[str, str], list[str]]] = []
    cur_type: str | None = None
    cur_indent = -1
    cur_attrs: dict[str, str] = {}
    cur_lines: list[str] = []

    for line in xmltree_out.splitlines():
        m_elem = re.match(r"^(\s*)E:\s+(\S+)", line)
        if m_elem:
            indent = len(m_elem.group(1))
            tag = m_elem.group(2)
            if cur_type is not None and indent <= cur_indent:
                blocks.append((cur_type, cur_attrs, cur_lines))
                cur_type = None
            if tag in ("activity", "activity-alias", "service", "provider"):
                if cur_type is not None:
                    blocks.append((cur_type, cur_attrs, cur_lines))
                cur_type = tag
                cur_indent = indent
                cur_attrs = {}
                cur_lines = []
            elif cur_type is not None:
                cur_lines.append(line.strip())
            continue

        if cur_type is not None:
            cur_lines.append(line.strip())
            m_attr = re.match(r"^\s*A:\s+(?:https?://[^:]+:)?([A-Za-z0-9_]+)(?:\([^)]+\))?=(.+)$", line)
            if m_attr:
                attr_name = m_attr.group(1)
                raw_val = m_attr.group(2).strip()
                # Extract quoted string if present, else keep token
                m_q = re.match(r'^"([^"]*)"', raw_val)
                val = m_q.group(1) if m_q else raw_val
                if attr_name not in cur_attrs:
                    cur_attrs[attr_name] = val

    if cur_type is not None:
        blocks.append((cur_type, cur_attrs, cur_lines))
    return blocks


def is_true_attr(val: str | None) -> bool:
    return val in ("true", "-1", "0xffffffff", "(type 0x12)0xffffffff")


def read_expected_version_code(repo_root: Path) -> str | None:
    props = repo_root / "gradle.properties"
    if not props.is_file():
        return None
    for line in props.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*APP_VERSION_CODE\s*=\s*(\d+)\s*$", line)
        if m:
            return str(int(m.group(1)) * 10 + 9)
    return None


def verify_apk(apk_path: Path, hide_app: bool, aapt2_bin: str, expected_vc: str | None) -> None:
    badging = run_aapt2(aapt2_bin, "dump", "badging", str(apk_path))
    xmltree = run_aapt2(aapt2_bin, "dump", "xmltree", str(apk_path), "--file", "AndroidManifest.xml")

    m_vc = re.search(r"versionCode='(\d+)'", badging)
    actual_vc = m_vc.group(1) if m_vc else ""
    if expected_vc is not None:
        assert actual_vc == expected_vc, (
            f"{apk_path.name}: expected versionCode {expected_vc}, got {actual_vc!r}"
        )

    m_label = re.search(r"application:\s+label='([^']*)'", badging)
    label = m_label.group(1) if m_label else ""
    has_launchable = "launchable-activity:" in badging
    has_launcher_cat = (
        "android.intent.category.LAUNCHER" in xmltree
        or "android.intent.category.MULTIWINDOW_LAUNCHER" in xmltree
    )

    elements = parse_manifest_elements(xmltree)
    activities = [(attrs, lines) for tag, attrs, lines in elements if tag == "activity"]
    aliases = [(attrs, lines) for tag, attrs, lines in elements if tag == "activity-alias"]
    services = {attrs.get("name", ""): (attrs, lines) for tag, attrs, lines in elements if tag == "service"}
    providers = {attrs.get("name", ""): (attrs, lines) for tag, attrs, lines in elements if tag == "provider"}

    if hide_app:
        assert label == "ScreenCast", f"{apk_path.name}: expected label 'ScreenCast', got {label!r}"
        assert not has_launchable, f"{apk_path.name}: unexpected launchable-activity in badging"
        assert not has_launcher_cat, f"{apk_path.name}: unexpected LAUNCHER category in manifest"
        assert '"android.intent.action.SEND"' not in xmltree, f"{apk_path.name}: unexpected ACTION_SEND in manifest"
        assert '"android.intent.action.SEND_MULTIPLE"' not in xmltree, (
            f"{apk_path.name}: unexpected ACTION_SEND_MULTIPLE in manifest"
        )
        assert '"android.service.chooser.chooser_target_service"' not in xmltree, (
            f"{apk_path.name}: unexpected chooser_target_service meta-data"
        )
        assert activities, f"{apk_path.name}: no <activity> blocks parsed"

        for attrs, _ in activities:
            name = attrs.get("name", "<unknown>")
            assert is_true_attr(attrs.get("excludeFromRecents")), (
                f"{apk_path.name}: excludeFromRecents != true on {name} (got {attrs.get('excludeFromRecents')})"
            )
            assert is_true_attr(attrs.get("autoRemoveFromRecents")), (
                f"{apk_path.name}: autoRemoveFromRecents != true on {name} (got {attrs.get('autoRemoveFromRecents')})"
            )

        for attrs, _ in aliases:
            name = attrs.get("name", "")
            if name.endswith("Icon"):
                assert not is_true_attr(attrs.get("exported")), (
                    f"{apk_path.name}: icon alias {name} should have exported=false"
                )

        for svc_name, (svc_attrs, _) in services.items():
            if "ChooserTargetService" in svc_name:
                assert not is_true_attr(svc_attrs.get("exported")), (
                    f"{apk_path.name}: {svc_name} should have exported=false"
                )

        assert TILE_SERVICE_NAME in services, f"{apk_path.name}: missing {TILE_SERVICE_NAME}"
        ts_attrs, ts_lines = services[TILE_SERVICE_NAME]
        assert is_true_attr(ts_attrs.get("exported")), f"{apk_path.name}: TileService not exported"
        assert ts_attrs.get("permission") == "android.permission.BIND_QUICK_SETTINGS_TILE"
        assert any("android.service.quicksettings.action.QS_TILE" in l for l in ts_lines), (
            f"{apk_path.name}: missing QS_TILE intent-filter"
        )
        assert INIT_PROVIDER_NAME in providers, f"{apk_path.name}: missing {INIT_PROVIDER_NAME}"
        print(
            f"[verify_apk] PASS (hidden ScreenCast): {apk_path.name} "
            f"| versionCode={actual_vc} | label={label} | activities={len(activities)} (all recents-excluded)"
        )
    else:
        assert label == "exteraGram", f"{apk_path.name}: expected label 'exteraGram', got {label!r}"
        assert has_launchable and has_launcher_cat, f"{apk_path.name}: launcher activity missing in stock mode"
        assert TILE_SERVICE_NAME not in services, f"{apk_path.name}: unexpected TileService in stock mode"
        print(f"[verify_apk] PASS (stock): {apk_path.name} | versionCode={actual_vc} | label={label}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify built APKs with aapt2.")
    parser.add_argument("--apk", type=Path, action="append", required=True)
    parser.add_argument("--hide-app-from-launcher", choices=("true", "false"), required=True)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--aapt2", default=shutil.which("aapt2") or "aapt2")
    args = parser.parse_args()

    expected_vc = read_expected_version_code(args.repo_root.resolve())
    hide_app = args.hide_app_from_launcher == "true"
    for apk in args.apk:
        if not apk.is_file():
            raise FileNotFoundError(f"APK not found: {apk}")
        verify_apk(apk, hide_app, args.aapt2, expected_vc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
