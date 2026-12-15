"""Build a separate Mac Catalyst copy of a decrypted iOS app"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from entitlements import compatibility_sandbox, configure_location_access, macos_entitlements
from reader import MachO, MachOError
from load_commands import add_dylibs, build_platform, build_version, commands, dylib_names
from bundle import app_filename, apply_bundle_settings, bundle_settings
from keychain import keychain_configuration, prepare_keychain_directory
from settings import prepare_settings_directory
from stub import build_stub, retarget

ARM64 = 0x100000C
MACOS = 1
IOS = 2
WATCHOS = 4
MAC_CATALYST = 6
SWIFT_UIKIT = "@rpath/libswiftUIKit.dylib"
CATALYST_SWIFT_UIKIT = "/System/iOSSupport/usr/lib/swift/libswiftUIKit.dylib"
RUNTIME_LIBRARY = "@executable_path/Frameworks/UnipaRuntime.dylib"
RUNTIME_HOOKS = [
    "environment.m",
    "settings/settings.m",
    "layout/layout.m",
    "layout/screen.m",
    "window/geometry.m",
    "window/style.m",
    "window/presentation.m",
    "window/date_input.m",
    "window/tabs.m",
    "location/location.m",
    "language/language.m",
    "device/info.m",
    "data/reset.m",
    "data/app_groups.m",
    "keychain/instances.m",
    "menu/menu.m",
    "flex/flex.m",
]

JAILBREAK_HOOKS = ["jailbreak/jailbreak.m"]
PINNING_HOOKS = ["pinning/pinning.m"]
KEYCHAIN_HOOKS = ["keychain/interpose.m", "keychain/store.m"]
WINDOW_GEOMETRY = {
    "width": 430,
    "height": 932,
    "resizable": False,
    "lock_aspect_ratio": True,
}
IPAD_LAYOUT = {"width": 820, "height": 1180}
MINIMUM_CATALYST_SDK = (14, 0)

@dataclass(frozen=True)
class Binary:
    relative: Path
    platform: int
    sdk: str
    fix_swift_uikit: bool

def inspect_binary(path: Path, app: Path) -> Binary:
    data = path.read_bytes()
    binary = MachO(data)
    if binary.cpu != ARM64:
        raise MachOError(f"Mac Catalyst conversion requires arm64: {path}")

    if binary.encryption and binary.encryption.cryptid:
        raise MachOError(f"Decrypt the binary before macOS conversion: {path}")

    try:
        platform, sdk = build_version(binary)
        libraries = dylib_names(binary)
    except MachOError as error:
        raise MachOError(f"{path}: {error}") from error

    if platform == WATCHOS:
        raise MachOError(
            "Mac Catalyst conversion does not support watchOS binaries "
            f"(platform {platform}): {path.relative_to(app)}"
        )
    if platform not in (MACOS, IOS, MAC_CATALYST):
        raise MachOError(f"Unsupported build platform {platform}: {path}")
    return Binary(path.relative_to(app), platform, sdk, SWIFT_UIKIT in libraries)

def catalyst_sdk(sdk: str) -> str:
    version = tuple(int(part) for part in sdk.split("."))
    return sdk if version >= MINIMUM_CATALYST_SDK else ".".join(map(str, MINIMUM_CATALYST_SDK))

def unipa_version() -> str:
    package = Path(__file__).resolve().parents[2] / "package.json"
    return json.loads(package.read_text())["version"]

def window_geometry(info: dict) -> dict:
    families = info.get("UIDeviceFamily", [1])
    if not isinstance(families, list):
        families = [families]

    geometry = dict(WINDOW_GEOMETRY)
    if any(str(family) == "2" for family in families):
        geometry["ipad"] = dict(IPAD_LAYOUT)

    return geometry

def run_tool(*arguments: str) -> str:
    result = subprocess.run(arguments, check=False, capture_output=True, text=True)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise MachOError(f"{arguments[0]} exited with {result.returncode}: {detail}")
    return result.stdout.strip()

def source_grants_incoming_network(app: Path) -> bool:
    result = subprocess.run(
        ["/usr/bin/codesign", "-d", "--entitlements", "-", str(app)],
        check=False, capture_output=True, text=True,
    )
    return "com.apple.security.network.server" in (result.stdout + result.stderr)

def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")
    path.chmod(0o600)

def signing_targets(app: Path, binaries: list[Binary], executable: Path) -> list[Path]:
    targets = set()
    for binary in binaries:
        path = app / binary.relative
        if path != executable:
            targets.add(path)
        for parent in path.parents:
            if parent == app:
                break
            if parent.suffix in (".framework", ".bundle", ".app", ".xpc"):
                targets.add(parent)

    return sorted(targets, key=lambda target: (-len(target.parts), str(target)))

def check_runtime(inspection: dict, libraries: list[str] | None = None, force: bool = False) -> dict:
    app = Path(inspection["path"])
    frameworks = app / "Frameworks"
    runtime_name = Path(RUNTIME_LIBRARY).name.casefold()
    if frameworks.exists() or frameworks.is_symlink():
        if not frameworks.is_dir():
            raise MachOError(f"Frameworks must be a directory: {frameworks}")

        if any(item.name.casefold() == runtime_name for item in frameworks.iterdir()) and not force:
            raise MachOError("Mac runtime destination already exists: Frameworks/UnipaRuntime.dylib (use --force to replace it)")

    libraries = libraries or []
    if any(Path(library).name.casefold() == runtime_name for library in libraries):
        raise MachOError("UnipaRuntime.dylib is reserved for the Mac runtime")

    binary = MachO(Path(inspection["executable"]).read_bytes())
    growth = sum(
        max(0, 24 - size)
        for command, _, size in commands(binary)
        if command == 0x25
    )
    loaded = dylib_names(binary)
    pending = [name for name in (*libraries, RUNTIME_LIBRARY) if not force or name not in loaded]
    if pending:
        add_dylibs(binary.data, pending, reserved_bytes=growth)
    return {"runtime_library": RUNTIME_LIBRARY}

def add_runtime_hooks(executable: Path, app: Path, isolated_keychain: bool = False, force: bool = False, bypass_jailbreak: bool = False, bypass_pinning: bool = False) -> Binary:
    sdk = Path(run_tool("/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-path"))
    hooks = Path(__file__).resolve().parents[1] / "hooks"
    library = app / "Frameworks" / "UnipaRuntime.dylib"
    library.parent.mkdir(exist_ok=True)
    if library.exists():
        if not force:
            raise MachOError(f"Runtime helper already exists: {library}")
        library.unlink()

    support_hooks = ["pinning/fishhook.c"] if bypass_jailbreak or bypass_pinning else []
    sources = RUNTIME_HOOKS + (KEYCHAIN_HOOKS if isolated_keychain else []) + (JAILBREAK_HOOKS if bypass_jailbreak else []) + (PINNING_HOOKS if bypass_pinning else []) + support_hooks
    keychain_libraries = ["-lsqlite3"] if isolated_keychain else []

    run_tool(
        "/usr/bin/xcrun",
        "clang",
        "-arch",
        "arm64",
        "-mmacosx-version-min=11.0",
        "-isysroot",
        str(sdk),
        "-dynamiclib",
        "-fobjc-arc",
        "-framework",
        "AppKit",
        "-framework",
        "Foundation",
        "-framework",
        "Security",
        "-Wl,-install_name," + RUNTIME_LIBRARY,
        "-I",
        str(hooks),
        *keychain_libraries,
        *(str(hooks / source) for source in sources),
        "-o",
        str(library),
    )

    data = executable.read_bytes()
    if RUNTIME_LIBRARY not in dylib_names(MachO(data)):
        data = add_dylibs(data, [RUNTIME_LIBRARY])
    executable.write_bytes(data)
    return inspect_binary(library, app)

def build_pinning_hook(executable: Path, output: Path, bypass_jailbreak: bool = False) -> Path:
    platform = build_platform(MachO(executable.read_bytes()))
    if platform == IOS:
        sdk_name = "iphoneos"
        minimum_flag = "-miphoneos-version-min=14.0"
    elif platform in (MACOS, MAC_CATALYST):
        sdk_name = "macosx"
        minimum_flag = "-mmacosx-version-min=11.0"
    else:
        raise MachOError(f"Pinning hook does not support platform {platform}")

    sdk = Path(run_tool("/usr/bin/xcrun", "--sdk", sdk_name, "--show-sdk-path"))
    source = Path(__file__).resolve().parents[1] / "hooks" / "pinning" / "pinning.m"
    fishhook = source.with_name("fishhook.c")
    jailbreak = source.parents[1] / "jailbreak" / "jailbreak.m"
    output.parent.mkdir(parents=True, exist_ok=True)
    run_tool(
        "/usr/bin/xcrun",
        "clang",
        "-arch",
        "arm64",
        minimum_flag,
        "-isysroot",
        str(sdk),
        "-dynamiclib",
        "-fobjc-arc",
        "-framework",
        "Foundation",
        "-framework",
        "Security",
        "-Wl,-install_name,@executable_path/Frameworks/" + output.name,
        "-I",
        str(source.parents[1]),
        str(source),
        str(fishhook),
        *(str(jailbreak),) if bypass_jailbreak else (),
        "-o",
        str(output),
    )
    return output

def convert_bundle(inspection: dict, output_dir: Path, identity: str, keychain_instance: str | None = None,
                   bundle_id_override: str | None = None, bundle_name: str | None = None, *, incoming_network: bool = False, force: bool = False, bypass_jailbreak: bool = False, bypass_pinning: bool = False, stub_frameworks: str | None = None) -> dict:
    source = Path(inspection["path"])
    output_dir = output_dir.resolve()
    if output_dir.is_relative_to(source):
        raise MachOError("macOS output directory cannot be inside the source app")
    
    if inspection["encrypted"]:
        raise MachOError("Decrypt all binaries before macOS conversion")
    
    watch_apps = inspection.get("skipped_watch_apps", [])
    watch_dir = source / "Watch"
    companions = {watch_dir / name for name in watch_apps}
    if any(companions.isdisjoint(extension.parents) for extension in source.rglob("*.appex")):
        raise MachOError("macOS conversion does not support retained iOS extensions")
    
    bundle_id = inspection["bundle_id"]
    if not isinstance(bundle_id, str) or not bundle_id:
        raise MachOError("macOS conversion requires a CFBundleIdentifier")

    settings = bundle_settings(
        bundle_id, inspection["name"], bundle_id_override, bundle_name
    )
    storage_id = settings["bundle_id"]
    keychain = keychain_configuration(storage_id, keychain_instance) if keychain_instance is not None else None
    if keychain:
        keychain_instance = keychain["instance"]
        for item in inspection["binaries"]:
            libraries = dylib_names(MachO(Path(item).read_bytes()))
            if Path(item).name == "PlayTools" or any("PlayTools.framework/" in name for name in libraries):
                raise MachOError("Isolated Keychain cannot be combined with PlayTools; use the original decrypted app or --native-keychain")

    runtime_relative = Path(RUNTIME_LIBRARY.split("/", 1)[1])
    already_converted = (source / runtime_relative).exists()
    if already_converted and not force:
        raise MachOError("This app is already a unipa Mac app; convert from the original iOS app, or use --force to rebuild it in place")

    if already_converted and not incoming_network and source_grants_incoming_network(source):
        incoming_network = True

    binaries = [
        inspect_binary(Path(item), source)
        for item in inspection["binaries"]
        if Path(item).relative_to(source) != runtime_relative
    ]
    main_relative = Path(inspection["executable"]).relative_to(source)
    main = next(binary for binary in binaries if binary.relative == main_relative)
    if main.platform not in (IOS, MAC_CATALYST):
        raise MachOError("macOS conversion expects an iOS or Mac Catalyst executable")

    check_runtime(inspection, force=force)
    
    vtool = run_tool("/usr/bin/xcrun", "--find", "vtool")
    install_name_tool = run_tool("/usr/bin/xcrun", "--find", "install_name_tool")

    output_dir.mkdir(parents=True, mode=0o700)
    output_name = app_filename(settings["name"], source.name)
    output = output_dir / output_name
    pending = output_dir / ".pending.app"
    report_path = output_dir / "conversion.json"
    report = {
        "status": "converting",
        "source": str(source),
        "app": str(output),
        "original_bundle_id": bundle_id,
        "bundle_id": settings["bundle_id"],
        "name": settings["name"],
        "keychain": keychain,
        "identity": identity,
        "incoming_network": incoming_network,
        "binaries": [],
        "signed_targets": [],
        "runtime": {
            "working_directory": "/",
            "library": "Frameworks/UnipaRuntime.dylib",
        },
    }
    if watch_apps:
        report["skipped_watch_apps"] = watch_apps
    write_json(report_path, report)

    def ignore_watch(directory: str, _names: list[str]) -> list[str]:
        parent = Path(directory)
        if parent == source and all(child in companions for child in watch_dir.iterdir()):
            return ["Watch"]
        return watch_apps if parent == watch_dir else []

    try:
        shutil.copytree(source, pending, symlinks=True, ignore=ignore_watch if companions else None)
        for item in pending.rglob("*"):
            if item.is_symlink() and not item.resolve().is_relative_to(pending):
                raise MachOError(f"Copied bundle symlink escapes app: {item}")

        apply_bundle_settings(
            pending, settings, update_name=bundle_name is not None, rename_app=False
        )

        for binary in binaries:
            path = pending / binary.relative
            if binary.platform == IOS:
                run_tool(vtool, "-set-build-version", "maccatalyst", "11.0", catalyst_sdk(binary.sdk), "-replace", "-output", str(path), str(path))

            if binary.fix_swift_uikit:
                run_tool(install_name_tool, "-change", SWIFT_UIKIT, CATALYST_SWIFT_UIKIT, str(path))

            descriptor, temporary = tempfile.mkstemp(dir=path.parent)
            os.close(descriptor)
            try:
                shutil.copy2(path, temporary)
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)

            converted = inspect_binary(path, pending)
            expected = MAC_CATALYST if binary.platform == IOS else binary.platform
            expected_sdk = catalyst_sdk(binary.sdk) if binary.platform == IOS else binary.sdk
            if converted.platform != expected or converted.sdk != expected_sdk or converted.fix_swift_uikit:
                raise MachOError(f"macOS conversion verification failed: {path}")

            report_binary = {
                "binary": str(binary.relative),
                "original_platform": binary.platform,
                "platform": converted.platform,
                "sdk": converted.sdk,
                "swift_uikit_fixed": binary.fix_swift_uikit,
            }
            report["binaries"].append(report_binary)
            
        info_path = pending / "Info.plist"
        info = plistlib.loads(info_path.read_bytes())
        geometry = window_geometry(info)
        report["window_geometry"] = {**geometry, "library": "Frameworks/UnipaRuntime.dylib"}
        info.update(
            {
                "MinimumOSVersion": "11.0",
                "LSMinimumSystemVersion": "11.0",
                "UIDeviceFamily": [1, 2] if "ipad" in geometry else [1],
                "UnipaDisplay": geometry,
                "UnipaVersion": unipa_version(),
                "UISupportedInterfaceOrientations": ["UIInterfaceOrientationPortrait"],
            }
        )
        if keychain:
            info["UnipaKeychain"] = {"BundleIdentifier": keychain["bundle_id"], "Instance": keychain_instance}
        else:
            info.pop("UnipaKeychain", None)
        info.pop("UISupportedInterfaceOrientations~ipad", None)
        info.pop("UISupportedInterfaceOrientations~iphone", None)
        location_access = configure_location_access(info)
        info_path.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
        entitlements = output_dir / "entitlements.plist"
        if keychain:
            prepare_keychain_directory(keychain)
        settings_dir = prepare_settings_directory(storage_id)
        entitlements.write_bytes(plistlib.dumps(macos_entitlements(
            Path(keychain["directory"]) if keychain else None, location=location_access, incoming_network=incoming_network, settings_directory=settings_dir
        )))
        entitlements.chmod(0o600)
        report["compatibility_sandbox"] = compatibility_sandbox()

        executable = pending / main_relative
        helper = add_runtime_hooks(executable, pending, keychain is not None, force=force, bypass_jailbreak=bypass_jailbreak, bypass_pinning=bypass_pinning)
        binaries.append(helper)
        report_binary = {
            "binary": str(helper.relative),
            "original_platform": None,
            "platform": helper.platform,
            "sdk": helper.sdk,
            "swift_uikit_fixed": False
        }
        report["binaries"].append(report_binary)

        if stub_frameworks:
            names = [part.strip() for part in stub_frameworks.split(",") if part.strip()]
            frameworks_dir = pending / "Frameworks"
            frameworks_dir.mkdir(exist_ok=True)

            for name in names:
                stub_binary = build_stub(name, frameworks_dir)
                changed = [binary for binary in binaries if retarget(pending / binary.relative, name, install_name_tool)]
                if not changed:
                    raise MachOError(f"No binary references {name}.framework; nothing to stub")

                stub = inspect_binary(stub_binary, pending)
                binaries.append(stub)
                report["binaries"].append({
                    "binary": str(stub.relative),
                    "original_platform": None,
                    "platform": stub.platform,
                    "sdk": stub.sdk,
                    "swift_uikit_fixed": False,
                })

            report["stub_frameworks"] = names

        for target in signing_targets(pending, binaries, executable):
            run_tool("/usr/bin/codesign", "--force", "--sign", identity, str(target))
            run_tool("/usr/bin/codesign", "--verify", "--strict", str(target))
            report["signed_targets"].append(str(target.relative_to(pending)))

        run_tool("/usr/bin/codesign", "--force", "--sign", identity, "--entitlements", str(entitlements), str(pending))
        run_tool("/usr/bin/codesign", "--verify", "--deep", "--strict", str(pending))
        for binary in binaries:
            run_tool ("/usr/bin/codesign","--verify","--strict",str(pending / binary.relative))

        pending.rename(output)
        report["status"] = "ready"
    except (OSError, ValueError) as error:
        report["status"] = "failed"
        report["error"] = str(error)
        write_json(report_path, report)
        raise

    write_json(report_path, report)
    return report
