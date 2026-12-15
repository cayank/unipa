#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import plistlib
import stat
import sys
from pathlib import Path
from universal import read_binary, thin_bundle
from ipa import extract_ipa
from artifacts import write_json, write_new
from bundle import configure_bundle
from catalyst import build_pinning_hook, check_runtime, convert_bundle
from load_commands import build_platform
from inject import apply_injection, prepare_injection
from reader import (
    FAT_MAGICS,
    MAGIC,
    MH_BUNDLE,
    MH_DYLIB,
    MH_EXECUTE,
    Core,
    MachO,
    MachOError,
    analyze,
    choose_candidate,
    digest,
    patch_bytes,
)

MACHO_MAGICS = {
    MAGIC,
    *FAT_MAGICS,
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
}

def bundle_info(app: Path) -> dict:
    app = app.resolve(strict=True)
    with (app / "Info.plist").open("rb") as handle:
        info = plistlib.load(handle)
    executable_name = info.get("CFBundleExecutable")

    if (
        not isinstance(executable_name, str)
        or not executable_name
        or Path(executable_name).name != executable_name
    ):
        raise MachOError("Invalid CFBundleExecutable in Info.plist")

    executable = (app / executable_name).resolve(strict=True)
    if not executable.is_relative_to(app) or not executable.is_file():
        raise MachOError("Executable must be a file inside the selected app")

    names = (info.get("CFBundleDisplayName"), info.get("CFBundleName"), app.stem)
    name = next(value for value in names if isinstance(value, str) and value.strip())

    return {
        "path": str(app),
        "executable": str(executable),
        "name": name,
        "bundle_id": info.get("CFBundleIdentifier", ""),
    }

def inspect_bundle(app: Path, excluded_extensions: list[str] | None = None, *, skip_watch: bool = False) -> dict:
    info = bundle_info(app)
    app = Path(info["path"])
    main_binary = MachO(Path(info["executable"]).read_bytes())
    if main_binary.filetype != MH_EXECUTE:
        raise MachOError("CFBundleExecutable must be a Mach-O executable (MH_EXECUTE)")

    excluded = set(excluded_extensions or [])
    for name in excluded:
        if Path(name).name != name or not name.endswith(".appex"):
            raise MachOError("Excluded extensions must be .appex names inside PlugIns")
        extension = app / "PlugIns" / name
        if extension.is_symlink() or not extension.is_dir():
            raise MachOError(f"Invalid excluded extension: {extension}")

    encrypted = []
    binaries = []
    universal = []
    watch_apps = []
    for root, dirs, files in os.walk(app, followlinks=False):
        directory = Path(root)
        if directory == app / "PlugIns":
            dirs[:] = [name for name in dirs if name not in excluded]

        for name in dirs + files:
            item = directory / name
            if item.is_symlink() and not item.resolve().is_relative_to(app):
                raise MachOError(f"Bundle symlink escapes app: {item}")

        if skip_watch and directory == app / "Watch":
            watch_apps = [directory / name for name in dirs if name.endswith(".app")]
            if any(Path(info["executable"]).is_relative_to(watch) for watch in watch_apps):
                raise MachOError("Main executable cannot be inside a Watch companion")
        if any(directory.is_relative_to(watch) for watch in watch_apps):
            continue

        for name in files:
            item = directory / name
            if item.is_symlink():
                continue

            with item.open("rb") as handle:
                magic = handle.read(4)

            if magic not in MACHO_MAGICS:
                continue

            try:
                binary, thinned = read_binary(item, main_binary)
                if binary.filetype not in (MH_EXECUTE, MH_DYLIB, MH_BUNDLE):
                    continue

                binaries.append(str(item))
                if thinned:
                    universal.append(str(item))
                if binary.encryption and binary.encryption.cryptid:
                    encrypted.append(str(item))
            except MachOError as error:
                raise MachOError(f"{item}: {error}") from error

    try:
        platform = build_platform(main_binary)
    except MachOError:
        platform = 0
    if watch_apps:
        info["skipped_watch_apps"] = sorted(watch.name for watch in watch_apps)
    return {**info, "platform": platform, "binaries": binaries, "encrypted": encrypted, "universal": universal}

def recover(
    binary_path: Path, core_path: Path, output_dir: Path, base: int | None
) -> dict:
    original = binary_path.read_bytes()
    binary = MachO(original)

    with Core(core_path) as core:
        report = analyze(core, binary)
        output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_json(output_dir / "analysis.json", report)
        candidate = choose_candidate(report, base)
        region = core.read(int(candidate["address"], 16), binary.encryption.cryptsize)

    patched = patch_bytes(original, region)
    region_path = output_dir / "region.bin"
    patched_path = output_dir / "executable.patched"
    mode = stat.S_IMODE(binary_path.stat().st_mode) | stat.S_IXUSR

    write_new(region_path, region)
    write_new(patched_path, patched, mode)
    if patched_path.read_bytes() != patched:
        raise MachOError("On-disk patch verification failed")

    report.update(
        {
            "selected": candidate,
            "output": str(patched_path),
            "region": str(region_path),
            "patched_sha256": digest(patched),
            "validation": "differs from disk; plaintext is not cryptographically verified",
        }
    )
    write_json(output_dir / "result.json", report)
    return report

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Inspect and recover Mach-O binaries.")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("bundle-info", "inspect-bundle", "thin-bundle"):
        bundle = commands.add_parser(command)
        bundle.add_argument("--app", type=Path, required=True)
        if command != "bundle-info":
            bundle.add_argument("--skip-watch", action="store_true")
        if command == "inspect-bundle":
            bundle.add_argument("--exclude-extension", action="append", default=[])

    ipa = commands.add_parser("extract-ipa")
    ipa.add_argument("--ipa", type=Path, required=True)
    ipa.add_argument("--output-dir", type=Path, required=True)
    ipa.add_argument("--skip-watch", action="store_true")

    settings = commands.add_parser("configure-bundle")
    settings.add_argument("--app", type=Path, required=True)
    settings.add_argument("--bundle-id", nargs="?", const="")
    settings.add_argument("--bundle-name", nargs="?", const="")

    runtime = commands.add_parser("check-macos-runtime")
    runtime.add_argument("--app", type=Path, required=True)
    runtime.add_argument("--dylib", action="append", default=[])
    runtime.add_argument("--force", action="store_true")

    macos = commands.add_parser("convert-macos")
    macos.add_argument("--app", type=Path, required=True)
    macos.add_argument("--output-dir", type=Path, required=True)
    macos.add_argument("--identity", default="-")
    macos.add_argument("--incoming-network", action="store_true")
    macos.add_argument("--keychain-instance")
    macos.add_argument("--bundle-id", nargs="?", const="")
    macos.add_argument("--bundle-name", nargs="?", const="")
    macos.add_argument("--force", action="store_true")
    macos.add_argument("--bypass-jailbreak", action="store_true")
    macos.add_argument("--bypass-pinning", action="store_true")
    macos.add_argument("--stub-frameworks")

    prepare = commands.add_parser("prepare-injection")
    prepare.add_argument("--app", type=Path, required=True)
    prepare.add_argument("--dylib", type=Path, action="append", required=True)
    prepare.add_argument("--output-dir", type=Path, required=True)
    prepare.add_argument("--stealth", action="store_true")

    inject = commands.add_parser("inject")
    inject.add_argument("--app", type=Path, required=True)
    inject.add_argument("--prepared", type=Path, required=True)

    pinning = commands.add_parser("build-pinning")
    pinning.add_argument("--app", type=Path, required=True)
    pinning.add_argument("--output", type=Path, required=True)
    pinning.add_argument("--bypass-jailbreak", action="store_true")

    inspect = commands.add_parser("inspect")
    inspect.add_argument("--binary", type=Path, required=True)

    for command in ("analyze", "recover"):
        recovery = commands.add_parser(command)
        recovery.add_argument("--binary", type=Path, required=True)
        recovery.add_argument("--core", type=Path, required=True)

        if command == "recover":
            recovery.add_argument("--base", type=lambda value: int(value, 0))
            recovery.add_argument("--output-dir", type=Path, required=True)

    patch = commands.add_parser("patch")
    patch.add_argument("--binary", type=Path, required=True)
    patch.add_argument("--region", type=Path, required=True)
    patch.add_argument("--output", type=Path, required=True)

    return parser.parse_args()

def run_command(args: argparse.Namespace) -> dict:
    if args.command == "extract-ipa":
        app = extract_ipa(args.ipa, args.output_dir)
        inspection = inspect_bundle(app, skip_watch=args.skip_watch)
        if inspection["encrypted"]:
            names = ", ".join(str(Path(binary).relative_to(app)) for binary in inspection["encrypted"])
            raise MachOError(f"--decrypted-ipa requires decrypted binaries; encrypted: {names}")
        return {"app": str(app)}

    if args.command == "bundle-info":
        return bundle_info(args.app)

    if args.command == "inspect-bundle":
        return inspect_bundle(args.app, args.exclude_extension, skip_watch=args.skip_watch)

    if args.command == "thin-bundle":
        return thin_bundle(inspect_bundle(args.app, skip_watch=args.skip_watch))

    if args.command == "configure-bundle":
        return configure_bundle(args.app, args.bundle_id, args.bundle_name)

    if args.command == "check-macos-runtime":
        return check_runtime(bundle_info(args.app), args.dylib, args.force)

    if args.command == "convert-macos":
        inspection = inspect_bundle(args.app, skip_watch=True)
        return convert_bundle(inspection, args.output_dir, args.identity, args.keychain_instance, args.bundle_id, args.bundle_name, incoming_network=args.incoming_network, force=args.force, bypass_jailbreak=args.bypass_jailbreak, bypass_pinning=args.bypass_pinning, stub_frameworks=args.stub_frameworks)

    if args.command == "prepare-injection":
        return prepare_injection(bundle_info(args.app), args.dylib, args.output_dir, args.stealth)

    if args.command == "inject":
        return apply_injection(bundle_info(args.app), args.prepared)

    if args.command == "build-pinning":
        executable = Path(bundle_info(args.app)["executable"])
        return {"output": str(build_pinning_hook(executable, args.output, args.bypass_jailbreak))}

    if args.command == "recover":
        return recover(args.binary, args.core, args.output_dir, args.base)

    original = args.binary.read_bytes()
    binary = MachO(original)
    if args.command == "inspect":
        return binary.info()

    if args.command == "patch":
        patched = patch_bytes(original, args.region.read_bytes())
        mode = stat.S_IMODE(args.binary.stat().st_mode) | stat.S_IXUSR
        write_new(args.output, patched, mode)
        return {"output": str(args.output), "sha256": digest(patched)}

    with Core(args.core) as core:
        return analyze(core, binary)

def main() -> None:
    result = run_command(parse_args())
    print(json.dumps(result, indent=2))

if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, plistlib.InvalidFileException) as error:
        print(f"unipa: {error}", file=sys.stderr)
        sys.exit(1)
