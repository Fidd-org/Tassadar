#!/usr/bin/env python3
"""Validate OCI content against the reviewed image pin; never extract archives."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import tarfile


def pin():
    defaults = Path(__file__).resolve().parents[1] / "roles/pxc_config/defaults/main.yml"
    return re.search(r"^pxc_container_image: (.+)$", defaults.read_text(), re.M)[1]


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect_archive(path, image):
    expected = image.split("@")[1]
    metadata = {}
    blobs = set()
    names = set()
    with tarfile.open(path, "r:*") as archive:
        for member in archive:
            name = member.name.removeprefix("./")
            if name in names:
                raise ValueError("Duplicate OCI archive entry")
            names.add(name)
            if member.isdir() and name.rstrip("/") in {".", "blobs", "blobs/sha256"}:
                continue
            if not member.isfile() or not (name in {"index.json", "oci-layout"} or
                    re.fullmatch(r"blobs/sha256/[0-9a-f]{64}", name)):
                raise ValueError("Unexpected OCI archive entry")
            stream = archive.extractfile(member)
            if name.startswith("blobs/"):
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest != name.rsplit("/", 1)[1]:
                    raise ValueError("OCI blob checksum mismatch")
                blobs.add("sha256:" + digest)
                # Config and manifests are small; layers are streamed, never loaded in RAM.
                if member.size <= 2 * 1024 * 1024:
                    stream = archive.extractfile(member)
                    metadata["sha256:" + digest] = stream.read()
            else:
                if member.size > 2 * 1024 * 1024:
                    raise ValueError("Oversized OCI metadata")
                metadata[name] = stream.read()
    index = json.loads(metadata["index.json"])
    if json.loads(metadata["oci-layout"]) != {"imageLayoutVersion": "1.0.0"}:
        raise ValueError("Unsupported OCI layout")
    if len(index["manifests"]) != 1 or index["manifests"][0]["digest"] != expected:
        raise ValueError("Archive does not contain the reviewed image manifest")
    manifest = json.loads(metadata[expected])
    if any(entry["digest"] not in blobs for entry in [manifest["config"], *manifest["layers"]]):
        raise ValueError("Missing referenced OCI blob")
    config_id = manifest["config"]["digest"]
    config = json.loads(metadata[config_id])
    if (config["os"], config["architecture"], config["config"]["User"]) != ("linux", "amd64", "1001"):
        raise ValueError("Unsupported image platform or user")
    return {"format": 1, "image": image, "image_id": config_id,
            "archive_sha256": sha256(path), "os": "linux", "architecture": "amd64"}


def validate_bundle(directory):
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError("Expected a local bundle directory")
    for name in ["pxc.oci.tar", "bundle.json"]:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected regular bundle files")
    actual = inspect_archive(directory / "pxc.oci.tar", pin())
    if json.loads((directory / "bundle.json").read_text()) != actual:
        raise ValueError("Bundle manifest or archive differs from the reviewed content")
    return actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["pin", "create", "verify"])
    parser.add_argument("directory", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        if args.operation == "pin":
            print(pin())
        elif args.operation == "create":
            result = inspect_archive(args.directory / "pxc.oci.tar", pin())
            (args.directory / "bundle.json").write_text(json.dumps(result, indent=2) + "\n")
        else:
            print(json.dumps(validate_bundle(args.directory)))
    except (ValueError, KeyError, TypeError, IndexError, OSError, tarfile.TarError):
        parser.exit(1, "Invalid or damaged PXC bundle; expected the reviewed pinned OCI image.\n")


if __name__ == "__main__":
    main()
