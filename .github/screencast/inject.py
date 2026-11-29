#!/usr/bin/env python3
"""Apply ScreenCast stealth customization overlay onto a clean exteraGram checkout.

Designed to run ephemerally in CI (or local verification) without modifying
upstream-tracked files in git so fork syncing stays conflict-free.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import shutil
import sys
import xml.etree.ElementTree as ET

ANDROID_NS = "http://schemas.android.com/apk/res/android"
TOOLS_NS = "http://schemas.android.com/tools"
A_NAME = f"{{{ANDROID_NS}}}name"
A_ICON = f"{{{ANDROID_NS}}}icon"
A_ROUND_ICON = f"{{{ANDROID_NS}}}roundIcon"
A_LABEL = f"{{{ANDROID_NS}}}label"
A_PERMISSION = f"{{{ANDROID_NS}}}permission"
A_EXPORTED = f"{{{ANDROID_NS}}}exported"
A_AUTHORITIES = f"{{{ANDROID_NS}}}authorities"
A_EXCLUDE_RECENTS = f"{{{ANDROID_NS}}}excludeFromRecents"
A_AUTO_REMOVE_RECENTS = f"{{{ANDROID_NS}}}autoRemoveFromRecents"

LAUNCHER_CATEGORIES = {
    "android.intent.category.LAUNCHER",
    "android.intent.category.MULTIWINDOW_LAUNCHER",
}
SHARE_ACTIONS = {
    "android.intent.action.SEND",
    "android.intent.action.SEND_MULTIPLE",
}
CHOOSER_META_NAME = "android.service.chooser.chooser_target_service"

TILE_SERVICE_NAME = "com.exteragram.messenger.screencast.ScreenCastTileService"
INIT_PROVIDER_NAME = "com.exteragram.messenger.screencast.ScreenCastInitProvider"
APP_NAME = "ScreenCast"
ICON_BG_HEX = "#0A7FFB"
GRADLE_HOOK_LINE = 'apply from: "$projectDir/gradle/screencast-recents.gradle"'

ET.register_namespace("android", ANDROID_NS)
ET.register_namespace("tools", TOOLS_NS)


def parse_xml(path: Path) -> ET.ElementTree:
    if not path.is_file():
        raise FileNotFoundError(f"Expected XML file missing: {path}")
    return ET.parse(path)


def write_xml(tree: ET.ElementTree, path: Path) -> None:
    ET.indent(tree, space="    ")
    tree.write(path, encoding="utf-8", xml_declaration=True)


def upsert_component(
    app_elem: ET.Element, tag: str, component_name: str, attrs: dict[str, str]
) -> ET.Element:
    for elem in app_elem.findall(tag):
        if elem.get(A_NAME) == component_name:
            for k, v in attrs.items():
                elem.set(k, v)
            return elem
    elem = ET.SubElement(app_elem, tag)
    elem.set(A_NAME, component_name)
    for k, v in attrs.items():
        elem.set(k, v)
    return elem


def patch_main_manifest(manifest_path: Path) -> tuple[int, int, int, bool]:
    tree = parse_xml(manifest_path)
    root = tree.getroot()
    app = root.find("application")
    if app is None:
        raise RuntimeError(f"Missing <application> in {manifest_path}")

    already_injected = any(
        s.get(A_NAME) == TILE_SERVICE_NAME for s in app.findall("service")
    )

    # Strip any accidental launcher categories if upstream ever adds one to main manifest
    for cat in list(app.iter("category")):
        if cat.get(A_NAME) in LAUNCHER_CATEGORIES:
            raise RuntimeError(
                f"Unexpected launcher category found in {manifest_path}: {cat.get(A_NAME)}"
            )

    activities = app.findall("activity")
    if not activities:
        raise RuntimeError(f"No <activity> elements found in {manifest_path}")

    removed_share_filters = 0
    removed_chooser_meta = 0

    for activity in activities:
        activity.set(A_EXCLUDE_RECENTS, "true")
        activity.set(A_AUTO_REMOVE_RECENTS, "true")

    for target_tag in ("activity", "activity-alias"):
        for comp in app.findall(target_tag):
            for intent_filter in list(comp.findall("intent-filter")):
                actions = {a.get(A_NAME) for a in intent_filter.findall("action")}
                if actions & SHARE_ACTIONS:
                    comp.remove(intent_filter)
                    removed_share_filters += 1
            for meta in list(comp.findall("meta-data")):
                if meta.get(A_NAME) == CHOOSER_META_NAME:
                    comp.remove(meta)
                    removed_chooser_meta += 1

    if not already_injected and removed_share_filters == 0:
        raise RuntimeError(f"Expected SEND/SEND_MULTIPLE filters to strip in {manifest_path}")

    tile_service = upsert_component(
        app,
        "service",
        TILE_SERVICE_NAME,
        {
            A_ICON: "@drawable/ic_qs_screencast",
            A_LABEL: "@string/exteraAppName",
            A_PERMISSION: "android.permission.BIND_QUICK_SETTINGS_TILE",
            A_EXPORTED: "true",
        },
    )
    # Ensure single QS_TILE intent-filter
    for existing_filter in list(tile_service.findall("intent-filter")):
        tile_service.remove(existing_filter)
    qs_filter = ET.SubElement(tile_service, "intent-filter")
    qs_action = ET.SubElement(qs_filter, "action")
    qs_action.set(A_NAME, "android.service.quicksettings.action.QS_TILE")

    upsert_component(
        app,
        "provider",
        INIT_PROVIDER_NAME,
        {
            A_AUTHORITIES: "${applicationId}.screencast_init",
            A_EXPORTED: "false",
        },
    )

    write_xml(tree, manifest_path)
    return len(activities), removed_share_filters, removed_chooser_meta, already_injected


def patch_appicons_manifest(manifest_path: Path, already_injected: bool) -> int:
    tree = parse_xml(manifest_path)
    root = tree.getroot()
    app = root.find("application")
    if app is None:
        raise RuntimeError(f"Missing <application> in {manifest_path}")

    aliases = app.findall("activity-alias")
    if not aliases:
        raise RuntimeError(f"No <activity-alias> elements found in {manifest_path}")

    stripped_categories = 0
    for alias in aliases:
        alias.set(A_EXPORTED, "false")
        for intent_filter in list(alias.findall("intent-filter")):
            for cat in list(intent_filter.findall("category")):
                if cat.get(A_NAME) in LAUNCHER_CATEGORIES:
                    intent_filter.remove(cat)
                    stripped_categories += 1
            remaining_cats = intent_filter.findall("category")
            if not remaining_cats:
                alias.remove(intent_filter)

    if stripped_categories == 0 and not already_injected:
        raise RuntimeError(f"Expected LAUNCHER categories to strip in {manifest_path}, found 0")

    write_xml(tree, manifest_path)
    return stripped_categories


def patch_shortcuts_xml(shortcuts_path: Path) -> int:
    if not shortcuts_path.is_file():
        return 0
    tree = parse_xml(shortcuts_path)
    root = tree.getroot()
    removed = 0
    for share_target in list(root.findall("share-target")):
        root.remove(share_target)
        removed += 1
    if removed > 0:
        write_xml(tree, shortcuts_path)
    return removed


def replace_string_entries(xml_path: Path, keys: set[str], value: str) -> int:
    """Replace target <string name="..."> values without touching other XML lines."""
    text = xml_path.read_text(encoding="utf-8")
    keys_pattern = "|".join(re.escape(k) for k in sorted(keys))
    pattern = re.compile(
        rf'(<string\s+name="({keys_pattern})"[^>]*>)(.*?)(</string>)',
        re.DOTALL,
    )
    count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{match.group(1)}{value}{match.group(4)}"

    updated = pattern.sub(_repl, text)
    if count > 0:
        # Validate resulting XML structure before saving
        ET.fromstring(updated)
        xml_path.write_text(updated, encoding="utf-8")
    return count


def patch_strings_and_colors(res_dir: Path) -> tuple[int, int]:
    extera_hits = 0
    for xml_path in sorted(res_dir.glob("values*/extera.xml")):
        extera_hits += replace_string_entries(xml_path, {"exteraAppName"}, APP_NAME)

    strings_hits = 0
    for xml_path in sorted(res_dir.glob("values*/strings.xml")):
        strings_hits += replace_string_entries(
            xml_path, {"AppName", "AppNameBeta"}, APP_NAME
        )

    if extera_hits == 0:
        raise RuntimeError("Failed to update exteraAppName in any values*/extera.xml")
    if strings_hits < 2:
        raise RuntimeError("Failed to update AppName/AppNameBeta in values*/strings.xml")

    colors_path = res_dir / "values" / "colors.xml"
    colors_tree = parse_xml(colors_path)
    updated_color = False
    for color_elem in colors_tree.getroot().findall("color"):
        if color_elem.get("name") == "ic_background":
            color_elem.text = ICON_BG_HEX
            updated_color = True
            break
    if not updated_color:
        raise RuntimeError(f"Missing ic_background in {colors_path}")
    write_xml(colors_tree, colors_path)

    return extera_hits, strings_hits


def copy_tree_overwrite(src_dir: Path, dst_dir: Path) -> int:
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Missing overlay directory: {src_dir}")
    copied = 0
    for src_file in sorted(src_dir.rglob("*")):
        if not src_file.is_file():
            continue
        rel = src_file.relative_to(src_dir)
        dst_file = dst_dir / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        copied += 1
    return copied


def append_if_missing(path: Path, block: str) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"Expected file missing: {path}")
    content = path.read_text(encoding="utf-8")
    if block.strip() in content:
        return
    sep = "" if content.endswith("\n") else "\n"
    path.write_text(f"{content}{sep}\n{block.strip()}\n", encoding="utf-8")


def verify_injection(repo_root: Path) -> None:
    tproj = repo_root / "TMessagesProj"
    main_tree = parse_xml(tproj / "src" / "main" / "AndroidManifest.xml")
    app = main_tree.getroot().find("application")
    assert app is not None

    rel_app = parse_xml(tproj / "config" / "release" / "AndroidManifest.xml").getroot().find("application")
    dbg_app = parse_xml(tproj / "config" / "debug" / "AndroidManifest.xml").getroot().find("application")
    assert rel_app is not None and rel_app.get(A_ICON) == "@mipmap/ic_launcher"
    assert dbg_app is not None and dbg_app.get(A_ICON) == "@mipmap/ic_launcher_beta"

    for activity in app.findall("activity"):
        assert activity.get(A_EXCLUDE_RECENTS) == "true", f"excludeFromRecents missing on {activity.get(A_NAME)}"
        assert activity.get(A_AUTO_REMOVE_RECENTS) == "true", f"autoRemoveFromRecents missing on {activity.get(A_NAME)}"

    services = {s.get(A_NAME): s for s in app.findall("service")}
    assert TILE_SERVICE_NAME in services, "ScreenCastTileService not registered"
    ts = services[TILE_SERVICE_NAME]
    assert ts.get(A_EXPORTED) == "true"
    assert ts.get(A_PERMISSION) == "android.permission.BIND_QUICK_SETTINGS_TILE"

    providers = {p.get(A_NAME): p for p in app.findall("provider")}
    assert INIT_PROVIDER_NAME in providers, "ScreenCastInitProvider not registered"

    for manifest_name in ("AndroidManifest.xml", "AndroidManifest-appicons.xml"):
        m_tree = parse_xml(tproj / "src" / "main" / manifest_name)
        for cat in m_tree.getroot().iter("category"):
            assert cat.get(A_NAME) not in LAUNCHER_CATEGORIES, (
                f"Launcher category survived in {manifest_name}: {cat.get(A_NAME)}"
            )
        for act in m_tree.getroot().iter("action"):
            assert act.get(A_NAME) not in SHARE_ACTIONS, (
                f"Share action survived in {manifest_name}: {act.get(A_NAME)}"
            )
        for meta in m_tree.getroot().iter("meta-data"):
            assert meta.get(A_NAME) != CHOOSER_META_NAME, (
                f"Chooser meta-data survived in {manifest_name}"
            )

    appicons_tree = parse_xml(tproj / "src" / "main" / "AndroidManifest-appicons.xml")
    for alias in appicons_tree.getroot().findall("./application/activity-alias"):
        assert alias.get(A_EXPORTED) == "false", (
            f"Icon alias still exported: {alias.get(A_NAME)}"
        )

    shortcuts_path = tproj / "src" / "main" / "res" / "xml" / "shortcuts.xml"
    if shortcuts_path.is_file():
        assert not parse_xml(shortcuts_path).getroot().findall("share-target"), (
            "share-target survived in shortcuts.xml"
        )

    extera_root = parse_xml(tproj / "src" / "main" / "res" / "values" / "extera.xml").getroot()
    extera_map = {e.get("name"): e.text for e in extera_root.findall("string")}
    assert extera_map.get("exteraAppName") == APP_NAME

    strings_root = parse_xml(tproj / "src" / "main" / "res" / "values" / "strings.xml").getroot()
    strings_map = {e.get("name"): e.text for e in strings_root.findall("string")}
    assert strings_map.get("AppName") == APP_NAME
    assert strings_map.get("AppNameBeta") == APP_NAME

    required_files = [
        tproj / "src" / "main" / "res" / "drawable" / "ic_qs_screencast.xml",
        tproj / "src" / "main" / "res" / "drawable" / "ic_monochrome.xml",
        tproj / "src" / "main" / "res" / "drawable" / "ic_monochrome_beta.xml",
        tproj / "src" / "main" / "res-appicons" / "mipmap-xxxhdpi" / "ic_launcher.webp",
        tproj / "src" / "main" / "res-appicons" / "mipmap-xxxhdpi" / "ic_launcher_round.webp",
        tproj / "src" / "main" / "res-appicons" / "mipmap-xxxhdpi" / "ic_launcher_foreground.webp",
        tproj / "src" / "main" / "res-appicons" / "mipmap-xxxhdpi" / "ic_launcher_beta.webp",
        tproj / "src" / "main" / "java" / "com" / "exteragram" / "messenger" / "screencast" / "ScreenCastTileService.java",
        tproj / "src" / "main" / "java" / "com" / "exteragram" / "messenger" / "screencast" / "ScreenCastInitProvider.java",
        tproj / "gradle" / "screencast-recents.gradle",
    ]
    for f in required_files:
        assert f.is_file(), f"Missing injected file: {f}"


def patch_upstream_version_code(gradle_path: Path) -> None:
    if not gradle_path.is_file():
        raise FileNotFoundError(f"Expected Gradle file missing: {gradle_path}")
    text = gradle_path.read_text(encoding="utf-8")
    target = "def abiVersionCode = abiConfig.containsKey(apiFlavorName) ? abiConfig[apiFlavorName][1] : 9"
    replacement = "def abiVersionCode = 9"
    if replacement not in text:
        count = text.count(target)
        if count != 1:
            raise RuntimeError(
                f"Expected exactly 1 abiVersionCode expression in {gradle_path}, found {count}"
            )
        text = text.replace(target, replacement, 1)
        gradle_path.write_text(text, encoding="utf-8")
    assert replacement in gradle_path.read_text(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Inject ScreenCast overlay into exteraGram.")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--hide-app-from-launcher",
        choices=("true", "false"),
        default="true",
        help="Apply stealth ScreenCast overlay only when 'true'.",
    )
    args = parser.parse_args()

    repo_root = args.repo_root.resolve()
    tproj = repo_root / "TMessagesProj"

    # Always align single-ABI versionCode with upstream universal release (APP_VERSION_CODE * 10 + 9)
    patch_upstream_version_code(tproj / "build.gradle")

    if args.hide_app_from_launcher != "true":
        print("[inject] OK (stock): aligned abiVersionCode=9; hide_app_from_launcher=false.")
        return 0

    overlay_root = repo_root / ".github" / "screencast"

    n_activities, n_share, n_chooser, already_injected = patch_main_manifest(
        tproj / "src" / "main" / "AndroidManifest.xml"
    )
    n_stripped = patch_appicons_manifest(
        tproj / "src" / "main" / "AndroidManifest-appicons.xml", already_injected
    )
    n_share_targets = patch_shortcuts_xml(
        tproj / "src" / "main" / "res" / "xml" / "shortcuts.xml"
    )
    extera_hits, strings_hits = patch_strings_and_colors(tproj / "src" / "main" / "res")

    copied_drawables = copy_tree_overwrite(
        overlay_root / "res" / "drawable", tproj / "src" / "main" / "res" / "drawable"
    )
    copied_icons = copy_tree_overwrite(
        overlay_root / "res" / "appicons", tproj / "src" / "main" / "res-appicons"
    )
    copied_java = copy_tree_overwrite(
        overlay_root / "src", tproj / "src" / "main" / "java"
    )
    shutil.copy2(
        overlay_root / "gradle" / "screencast-recents.gradle",
        tproj / "gradle" / "screencast-recents.gradle",
    )

    append_if_missing(
        tproj / "proguard-rules.pro",
        (
            "# ScreenCast overlay components\n"
            f"-keep class {TILE_SERVICE_NAME} {{ *; }}\n"
            f"-keep class {INIT_PROVIDER_NAME} {{ *; }}"
        ),
    )
    append_if_missing(tproj / "build.gradle", GRADLE_HOOK_LINE)

    verify_injection(repo_root)
    print(
        f"[inject] OK: activities={n_activities}, stripped_launcher_cats={n_stripped}, "
        f"share_filters={n_share}, chooser_meta={n_chooser}, share_targets={n_share_targets}, "
        f"exteraAppName={extera_hits}, AppName/Beta={strings_hits}, "
        f"drawables={copied_drawables}, appicons={copied_icons}, java={copied_java}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
