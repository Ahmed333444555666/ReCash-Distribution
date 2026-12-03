import hashlib
import json
import re
import shutil
import sys
import time
import urllib.request
import zipfile

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPOSITORY = "Ahmed333444555666/ReCash-Distribution"

if len(sys.argv) != 2:
    raise SystemExit("Usage: build_github_packages.py v1.0.0")

VERSION = sys.argv[1]

if not re.fullmatch(r"v\d+\.\d+\.\d+", VERSION):
    raise RuntimeError("Invalid version")

MANIFEST_PATH = ROOT / "manifests" / f"{VERSION}.json"
CACHE = ROOT / "Temp" / "GitHubObjectCache"
OUTPUT = ROOT / "BuildOutput" / VERSION

EMPTY_HASH = hashlib.sha256(b"").hexdigest().upper()

CACHE.mkdir(parents=True, exist_ok=True)
OUTPUT.mkdir(parents=True, exist_ok=True)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256_file(path):
    with open(path, "rb") as stream:
        return sha256_stream(stream)


def sha256_stream(stream):
    digest = hashlib.sha256()

    while True:
        block = stream.read(1024 * 1024)

        if not block:
            break

        digest.update(block)

    return digest.hexdigest().upper()


def validate_path(path):
    require(isinstance(path, str) and path, "Empty path")

    require(
        not path.startswith("/") and "\\" not in path,
        f"Unsafe path: {path}"
    )

    require(
        not re.search(r'[<>:"|?*\x00-\x1f]', path),
        f"Invalid characters: {path}"
    )

    parts = path.split("/")

    require(
        parts[0].lower() != "_distribution",
        f"Reserved path: {path}"
    )

    for part in parts:
        require(
            part and part not in (".", ".."),
            f"Unsafe path: {path}"
        )

        require(
            not part.endswith((".", " ")),
            f"Unsafe path segment: {path}"
        )

        require(
            not re.match(
                r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)",
                part,
                re.I
            ),
            f"Reserved Windows path: {path}"
        )

    return path


def get_object(record):
    digest = record["sha256"].upper()
    size = record["size"]

    require(
        re.fullmatch(r"[A-F0-9]{64}", digest),
        "Invalid SHA256"
    )

    require(
        type(size) is int and 0 <= size < 2 * 1024**3,
        "Invalid object size"
    )

    mode = record["storageMode"]
    url = record.get("downloadUrl")

    if mode == "empty":
        require(
            size == 0 and digest == EMPTY_HASH and url is None,
            "Invalid empty object"
        )

    elif mode == "remote":
        require(size > 0, "Invalid remote object size")

        pattern = (
            r"https://github\.com/"
            + re.escape(REPOSITORY)
            + r"/releases/download/object-store-\d+/"
            + digest
            + r"\.bin"
        )

        require(
            isinstance(url, str) and re.fullmatch(pattern, url),
            "Invalid object URL"
        )

    else:
        raise RuntimeError("Unknown storage mode")

    target = CACHE / f"{digest}.bin"
    temp = CACHE / f"{digest}.tmp"

    if target.exists():
        require(
            target.stat().st_size == size
            and sha256_file(target) == digest,
            f"Invalid cached object: {digest}"
        )

        return target

    if mode == "empty":
        target.write_bytes(b"")
        return target

    for attempt in range(1, 6):

        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "ReCash-Distribution"}
            )

            with urllib.request.urlopen(
                request, timeout=120
            ) as response, temp.open("wb") as output:

                shutil.copyfileobj(response, output)

            require(
                temp.stat().st_size == size,
                f"Object size mismatch: {digest}"
            )

            require(
                sha256_file(temp) == digest,
                f"Object hash mismatch: {digest}"
            )

            temp.replace(target)

            return target

        except Exception as exc:

            temp.unlink(missing_ok=True)

            print(
                f"Download attempt {attempt}/5 failed: {exc}",
                flush=True
            )

            if attempt == 5:
                raise

            time.sleep(5 * 2 ** (attempt - 1))

    raise RuntimeError("Download failed")


with MANIFEST_PATH.open(
    "r", encoding="utf-8-sig"
) as stream:
    manifest = json.load(stream)

require(manifest["version"] == VERSION, "Version mismatch")
require(manifest["repository"] == REPOSITORY, "Repository mismatch")
require(manifest["automaticActivation"] is False, "Activation blocked")
require(manifest["schemaVersion"] == 1, "Unknown manifest schema")

base_version = manifest.get("baseVersion")
first_release = manifest["firstRelease"]

require(type(first_release) is bool, "Invalid release type")

if first_release:
    require(base_version is None, "Unexpected base version")
else:
    require(
        isinstance(base_version, str)
        and re.fullmatch(r"v\d+\.\d+\.\d+", base_version)
        and base_version != VERSION,
        "Invalid base version"
    )

expected_packages = {
    "ReCash-MySQL.zip": ("mysql", "full"),
    "ReCash-Access.zip": ("access", "full"),
    "ReCash-MySQL-Update.zip": ("mysql", "update"),
    "ReCash-Access-Update.zip": ("access", "update"),
}

packages = manifest["packages"]

require(len(packages) == 4, "Incorrect package count")

require(
    {p["name"] for p in packages} == set(expected_packages),
    "Incorrect package names"
)

objects = {}
package_maps = {}

for package in packages:

    name = package["name"]
    engine = package["engine"]
    package_type = package["packageType"]

    require(
        (engine, package_type) == expected_packages[name],
        f"Invalid package identity: {name}"
    )

    files = package["files"]

    require(
        len(files) == package["fileCount"],
        f"Incorrect file count: {name}"
    )

    require(
        package["applicable"] is (
            package_type == "full" or not first_release
        ),
        f"Invalid applicability: {name}"
    )

    paths = {}

    for record in files:

        path = validate_path(record["path"])
        key = path.lower()

        require(key not in paths, f"Duplicate path: {path}")

        if engine == "access":

            require(
                not key.startswith("pth_data/mysql/")
                and not key.startswith("data/")
                and key not in (
                    "mysqlactv.exe",
                    "mysqlactv.exe.config"
                ),
                f"MySQL-only file in Access package: {path}"
            )

        paths[key] = record

        digest = record["sha256"].upper()

        identity = (
            record["size"],
            record["storageMode"],
            record.get("downloadUrl")
        )

        if digest in objects:
            old = objects[digest]

            require(
                identity == (
                    old["size"],
                    old["storageMode"],
                    old.get("downloadUrl")
                ),
                f"Conflicting object: {digest}"
            )

        objects[digest] = record

    require(
        "recash.exe" in paths,
        f"ReCash.exe missing: {name}"
    )

    deleted = set()

    for path in package["deletedFiles"]:

        validate_path(path)
        key = path.lower()

        require(
            package_type == "update" and not first_release,
            "Unexpected deletion"
        )

        require(
            key not in deleted and key not in paths,
            f"Deletion conflict: {path}"
        )

        require(
            key != "recash.exe"
            and not key.startswith((
                "database/",
                "data/",
                "pth_data/mysql/",
                "pth_data/backup/"
            ))
            and not re.search(
                r"\.(mdb|accdb|key|pem|pfx|p12|bak|rcbk|config|settings|ini|cnf|enc)$",
                key
            )
            and key not in (
                "pth_data/pthdata",
                "pth_data/pthdata_n",
                "pth_data/syscache_7f2.dat"
            ),
            f"Protected deletion: {path}"
        )

        deleted.add(key)

    package_maps[(engine, package_type)] = paths

for engine in ("mysql", "access"):

    full = package_maps[(engine, "full")]
    update = package_maps[(engine, "update")]

    for key, record in update.items():

        require(
            key in full
            and record["sha256"] == full[key]["sha256"],
            f"Update/full mismatch: {engine}/{key}"
        )

    if engine == "access":

        for key in full:
            if key.startswith("pth_data/"):
                require(
                    key in update,
                    f"Required Access file missing: {key}"
                )

exe_hashes = {
    paths["recash.exe"]["sha256"]
    for paths in package_maps.values()
}

require(len(exe_hashes) == 1, "ReCash.exe mismatch")

require(
    len(objects) == manifest["uniqueObjects"],
    "Unique object count mismatch"
)

print(f"Unique objects required: {len(objects)}", flush=True)

for number, record in enumerate(objects.values(), 1):

    get_object(record)

    print(
        f"Verified object {number}/{len(objects)}",
        flush=True
    )

results = []

for package in packages:

    name = package["name"]
    files = package["files"]

    target = OUTPUT / name
    temp = OUTPUT / f"{name}.tmp"

    metadata = {
        "schemaVersion": 1,
        "version": VERSION,
        "baseVersion": base_version,
        "engine": package["engine"],
        "packageType": package["packageType"],
        "firstRelease": first_release,
        "applicable": package["applicable"],
        "filesCount": len(files),
        "deletedFiles": package["deletedFiles"],
        "files": [
            {
                "path": f["path"],
                "sha256": f["sha256"]
            }
            for f in files
        ]
    }

    print(f"Building {name}", flush=True)

    try:

        with zipfile.ZipFile(
            temp,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
            allowZip64=True
        ) as archive:

            for record in files:

                digest = record["sha256"].upper()

                archive.write(
                    CACHE / f"{digest}.bin",
                    arcname=record["path"]
                )

            archive.writestr(
                "_distribution/release.json",
                json.dumps(metadata, ensure_ascii=False, indent=2)
            )

        expected = {
            record["path"]: record
            for record in files
        }

        with zipfile.ZipFile(temp, "r") as archive:

            names = archive.namelist()

            require(
                len(names) == len(files) + 1,
                "Archive count mismatch"
            )

            require(
                set(names) == set(expected) | {
                    "_distribution/release.json"
                },
                "Archive entries mismatch"
            )

            require(
                json.loads(
                    archive.read("_distribution/release.json")
                ) == metadata,
                "Archive metadata mismatch"
            )

            for path, record in expected.items():

                require(
                    archive.getinfo(path).file_size == record["size"],
                    f"ZIP size mismatch: {path}"
                )

                with archive.open(path) as stream:

                    require(
                        sha256_stream(stream) ==
                        record["sha256"].upper(),
                        f"ZIP hash mismatch: {path}"
                    )

        require(
            temp.stat().st_size < 2 * 1024**3,
            "Package exceeds GitHub asset size limit"
        )

        temp.replace(target)

    finally:
        temp.unlink(missing_ok=True)

    results.append({
        "package": name,
        "files": len(files),
        "size": target.stat().st_size,
        "sizeMiB": round(target.stat().st_size / 1024**2, 2),
        "sha256": sha256_file(target),
        "verified": True
    })

    print(f"Verified successfully: {name}", flush=True)

report = {
    "version": VERSION,
    "baseVersion": base_version,
    "manifestSHA256": sha256_file(MANIFEST_PATH),
    "uniqueObjects": len(objects),
    "packages": results,
    "automaticActivation": False
}

with (OUTPUT / "package-checksums.json").open(
    "w", encoding="utf-8"
) as stream:

    json.dump(report, stream, indent=2)

print("\n--- GitHub Build Results ---")

for result in results:
    print(
        result["package"],
        result["files"],
        f'{result["sizeMiB"]} MiB',
        "Verified"
    )

print("All four packages built and verified successfully.")

