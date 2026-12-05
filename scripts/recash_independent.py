"""Build and activate one ReCash package while preserving the other archives."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path


NAMES = {
    "mysql-full": "ReCash-MySQL.zip",
    "access-full": "ReCash-Access.zip",
    "mysql-update": "ReCash-MySQL-Update.zip",
    "access-update": "ReCash-Access-Update.zip",
}
REPOSITORIES = {
    "Ahmed333444555666/ReCash-Distribution",
    "Ahmed333444555666/ReCash-Distribution-Test",
}
TAG = r"recash-dist-[a-f0-9]{32}"
VERSION = r"v[0-9]+\.[0-9]+\.[0-9]+"
HASH = r"[0-9a-f]{64}"
MAX_ASSET = 2 * 1024**3


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def gh(*args, output=None):
    result = subprocess.run(["gh", *args], stdout=output or subprocess.PIPE, check=True)
    return result.stdout


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def relative_path(path):
    require(isinstance(path, str) and not re.search(r'[\\:<>|?*"\x00-\x1f]', path), "Unsafe archive path")
    for part in path.split("/"):
        require(part and not part.endswith((" ", ".")) and part.casefold() not in {
            ".git", "_distribution", "localsettings", "temp"
        }, f"Unsafe segment: {path}")
        require(not re.match(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", part, re.I),
                f"Reserved archive path: {path}")
    return path


def asset_map(assets):
    output = {asset["name"]: asset for asset in assets}
    require(len(output) == len(assets), "Duplicate release asset")
    return output


def asset_record(asset):
    require(asset["state"] == "uploaded" and 0 < asset["size"] < MAX_ASSET and
            re.fullmatch(r"sha256:" + HASH, asset.get("digest") or ""), "Asset is not verified")
    return {"id": asset["id"], "size": asset["size"], "digest": asset["digest"]}


class GitHub:
    def __init__(self, repository, folder):
        self.repository = repository
        self.folder = folder
        self.endpoint = f"repos/{repository}"
        self.objects = {}

    def api(self, endpoint, *args):
        return json.loads(gh("api", f"{self.endpoint}/{endpoint}", *args))

    def assets(self, release_id):
        pages = self.api(f"releases/{release_id}/assets?per_page=100", "--paginate", "--slurp")
        return asset_map([asset for page in pages for asset in page])

    def draft(self, tag):
        # The release id is pinned independently of the mutable draft listing.
        pages = self.api("releases?per_page=100", "--paginate", "--slurp")
        matches = [item for page in pages for item in page if item["tag_name"] == tag]
        require(len(matches) == 1, "Draft release is unavailable or ambiguous")
        return matches[0]

    def download(self, asset, destination):
        require(not destination.exists(), "Destination already exists")
        expected = asset_record(asset)
        with destination.open("xb") as output:
            gh("api", f"{self.endpoint}/releases/assets/{expected['id']}",
               "-H", "Accept: application/octet-stream", output=output)
        require(destination.stat().st_size == expected["size"] and
                "sha256:" + digest(destination) == expected["digest"], "Downloaded asset differs from GitHub digest")
        return destination

    def read_asset(self, asset, name):
        require(asset["size"] <= 16 * 1024**2, "Metadata exceeds the supported size")
        return json.loads(self.download(asset, self.folder / name).read_text(encoding="utf-8-sig"))

    def upload(self, tag, path):
        gh("release", "upload", tag, str(path), "--repo", self.repository)

    def binary(self, record):
        sha = str(record["sha256"]).lower()
        require(re.fullmatch(HASH, sha) and type(record["size"]) is int and 0 <= record["size"] < MAX_ASSET,
                "Invalid object record")
        path = self.folder / f"{sha}.bin"
        if record["size"] == 0:
            require(sha == hashlib.sha256(b"").hexdigest() and record["storageMode"] == "empty",
                    "Invalid empty object")
            path.touch(exist_ok=True)
        elif not path.exists():
            pattern = (r"https://github\.com/" + re.escape(self.repository) +
                       r"/releases/download/(object-store-[0-9]+|overlay-v[0-9]+\.[0-9]+\.[0-9]+)/" + sha.upper() + r"\.bin")
            match = re.fullmatch(pattern, record.get("downloadUrl") or "")
            require(match and record["storageMode"] == "remote", "Object source is outside this repository")
            tag = match[1]
            if tag not in self.objects:
                release = self.api(f"releases/tags/{tag}")
                require(not release["draft"] and release["prerelease"], "Object store release is not published")
                self.objects[tag] = self.assets(release["id"])
            asset = self.objects[tag].get(f"{sha.upper()}.bin")
            require(asset and asset["size"] == record["size"] and asset["digest"] == "sha256:" + sha,
                    "Content-addressed asset metadata mismatch")
            self.download(asset, path)
        require(path.stat().st_size == record["size"] and digest(path) == sha, "Cached object differs")
        return path

    def reserve_revision(self, package, version):
        prefix = f"tags/recash-revisions/{package}/{version}/R"
        refs = self.api(f"git/matching-refs/{prefix}")
        numbers = [int(item["ref"].rsplit("/R", 1)[1]) for item in refs
                   if re.fullmatch(re.escape("refs/" + prefix) + r"[0-9]+", item["ref"])]
        revision = max(numbers, default=0) + 1
        self.api("git/refs", "--method", "POST", "-f", f"ref=refs/{prefix}{revision}",
                 "-f", f"sha={os.environ['GITHUB_SHA']}")
        return f"{version}-R{revision}"


def verify_zip(path, expected):
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        require(len(entries) == len(expected) and {entry.filename for entry in entries} == set(expected),
                "ZIP has missing, duplicate, or unexpected entries")
        for entry in entries:
            record = expected[entry.filename]
            with archive.open(entry) as stream:
                require(entry.file_size == record["size"] and
                        hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"].lower(),
                        f"ZIP entry differs: {entry.filename}")


def build_zip(remote, package, payload, path):
    full = package.endswith("-full")
    prefix = Path(NAMES[package]).stem + "/" if full else ""
    expected = {}
    keys = set()
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for record in payload:
            name = relative_path(record["path"])
            lower = name.casefold()
            require(lower not in keys and not lower.startswith("pth_data/backup/"), "Duplicate or excluded package path")
            require(not lower.startswith("pth_data/mysql/") or package == "mysql-full",
                    "MySQL Runtime is limited to MySQL Full")
            require(full or record["updateMode"] not in {"fixed", "protected"}, "Protected object in a delta update")
            require(record["source"] == "shared" or (lower != "recash.exe" and
                    not lower.startswith(("autoupdate/", "data/", "database/", "pth_data/mysql/")) and
                    not re.search(r"\.(log|key|pem|pfx|p12|mdb|accdb|bak|rcbk|config|ini|cnf|settings|enc)$", lower)),
                    "Extra attempts to replace a protected file")
            keys.add(lower)
            expected[prefix + name] = record
            source = remote.binary(record)
            member = zipfile.ZipInfo(prefix + name, date_time=(2000, 1, 1, 0, 0, 0))
            member.compress_type = zipfile.ZIP_DEFLATED
            with source.open("rb") as stream, archive.open(member, "w", force_zip64=True) as output:
                shutil.copyfileobj(stream, output, 1024**2)
    require("recash.exe" in keys, "Package does not include ReCash.exe")
    verify_zip(path, expected)


def current(remote, plan):
    release = remote.api("releases/latest")
    require(release["id"] == plan["baseReleaseId"], "Active release changed after this plan was created")
    assets = remote.assets(release["id"])
    for package, name in NAMES.items():
        require(asset_record(assets[name]) == plan["sources"][package]["asset"], f"Active package changed: {name}")
    return assets


def verify_state(remote, release, state, plan_digest):
    require(state["planDigest"] == plan_digest and state["releaseId"] == release["id"] and
            state["repository"] == remote.repository and state["tag"] == release["tag_name"],
            "Verification metadata does not belong to this distribution")
    assets = remote.assets(release["id"])
    require(set(assets) == {"recash-plan.json", "recash-state.json", *NAMES.values()}, "Distribution assets are incomplete")
    for package, name in NAMES.items():
        require(asset_record(assets[name]) == state["packages"][package]["asset"], f"Unverified release asset: {name}")


def build(remote, release, plan, plan_asset):
    require(release["draft"], "Only a draft can be built")
    base_assets = current(remote, plan)
    assets = remote.assets(release["id"])
    if "recash-state.json" in assets:
        state = remote.read_asset(assets["recash-state.json"], "existing-state.json")
        verify_state(remote, release, state, plan_asset["digest"])
        return
    require(set(assets) <= {"recash-plan.json", *NAMES.values()}, "Unexpected draft asset")
    selection = plan["selected"]
    package = selection["id"]
    restore = selection.get("restore")
    reports = {}
    archives = {}
    expected_assets = {}
    for package_id, name in NAMES.items():
        path = remote.folder / name
        if package_id != package:
            previous_asset = asset_record(base_assets[name])
            expected_assets[name] = previous_asset
            if name in assets:
                existing = asset_record(assets[name])
                require(all(existing[k] == previous_asset[k] for k in ("size", "digest")), f"Existing preserved ZIP differs: {name}")
                continue
            remote.download(base_assets[name], path)
        elif restore:
            original = remote.api(f"releases/{restore['releaseId']}")
            require(not original["draft"], "Historical target is unavailable")
            asset = remote.assets(original["id"])[name]
            require(asset_record(asset) == restore["asset"], "Historical package changed")
            remote.download(asset, path)
        else:
            build_zip(remote, package, selection["files"], path)
        require(0 < path.stat().st_size < MAX_ASSET, f"Invalid archive size: {name}")
        archives[name] = path
        if name not in expected_assets:
            expected_assets[name] = {"size": path.stat().st_size, "digest": "sha256:" + digest(path)}

    for name, path in archives.items():
        if name not in assets:
            remote.upload(release["tag_name"], path)
    assets = remote.assets(release["id"])
    for package_id, name in NAMES.items():
        received = asset_record(assets[name])
        require(all(received[k] == expected_assets[name][k] for k in ("size", "digest")), f"Remote archive differs: {name}")
        previous = plan["sources"][package_id]
        package_state = {key: value for key, value in previous.items() if key != "asset"}
        if package_id == package:
            version = selection["sharedVersion"]
            package_state = {
                "sharedVersion": version,
                "revision": restore["revision"] if restore else remote.reserve_revision(package, version),
                "fileCount": selection["fileCount"],
                "baseline": selection.get("baseline"),
                "baselineVersion": selection.get("baselineVersion"),
                "inputBaseline": selection.get("inputBaseline"),
            }
        reports[package_id] = {**package_state, "asset": received}

    state = {
        "repository": remote.repository, "tag": release["tag_name"], "releaseId": release["id"],
        "baseReleaseId": plan["baseReleaseId"], "planDigest": plan_asset["digest"],
        "selected": package, "packages": reports,
    }
    state_path = remote.folder / "recash-state.json"
    state_path.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    remote.upload(release["tag_name"], state_path)
    verify_state(remote, release, state, plan_asset["digest"])
    print(f"Verified draft {release['tag_name']} ({reports[package]['revision']})")


def activate(remote, release, plan, plan_asset, approved_digest):
    assets = remote.assets(release["id"])
    asset = assets["recash-state.json"]
    require(asset["digest"] == approved_digest, "Verification metadata changed after approval")
    state = remote.read_asset(asset, "approved-state.json")
    verify_state(remote, release, state, plan_asset["digest"])
    if release["draft"]:
        current(remote, plan)
        remote.api(f"releases/{release['id']}", "--method", "PATCH", "-F", "draft=false",
                   "-F", "prerelease=false", "-f", "make_latest=true")
    for _ in range(8):
        latest = remote.api("releases/latest")
        if latest["id"] == release["id"] and not latest["draft"] and not latest["prerelease"]:
            verify_state(remote, latest, state, plan_asset["digest"])
            print(f"Verified all four active assets on {latest['tag_name']}")
            return
        time.sleep(3)
    raise RuntimeError("GitHub does not report the verified distribution as latest")


# Independent version administration; shares the build/activate concurrency group.
def version_tuple(value):
    require(isinstance(value, str) and re.fullmatch(VERSION, value), "Invalid shared version")
    return tuple(map(int, value[1:].split(".")))


def refs(remote, prefix):
    pages = remote.api(f"git/matching-refs/tags/{prefix}", "--paginate", "--slurp")
    return {row["ref"] for page in pages for row in page}


def all_releases(remote):
    pages = remote.api("releases?per_page=100", "--paginate", "--slurp")
    return [row for page in pages for row in page]


def ensure_shared_available(remote, version):
    version_tuple(version)
    require(f"refs/tags/recash-overlays/deleted/{version}" not in refs(remote, "recash-overlays/deleted/"),
            f"Shared version {version} has been deleted")
    if f"refs/tags/recash-overlays/reserved/{version}" in refs(remote, "recash-overlays/reserved/"):
        release = remote.api(f"releases/tags/overlay-{version}")
        require(not release["draft"] and release["prerelease"], "Independent version is not published")
        assets = remote.assets(release["id"])
        require({"overlay-manifest.json", "instructions.json"} <= set(assets), "Missing independent manifest")
        return release
    return None


def verify_legacy_distribution(remote, release, version, assets):
    require(not release["draft"] and not release["prerelease"] and re.fullmatch(VERSION, release["tag_name"]),
            "Unrecognized legacy distribution; deletion blocked")
    require(set(assets) == {"package-checksums.json", *NAMES.values()}, "Unrecognized legacy release assets")
    record = remote.read_asset(assets["package-checksums.json"], f"legacy-{release['id']}.json")
    require(record.get("version") == release["tag_name"], "Legacy checksum identity mismatch")
    packages = {row["package"]: row for row in record["packages"]}
    require(len(record["packages"]) == 4 and set(packages) == set(NAMES.values()), "Legacy checksum set incomplete")
    for name in NAMES.values():
        asset = asset_record(assets[name]); row = packages[name]
        require(row.get("verified") is True and asset["size"] == row["size"] and
                asset["digest"] == "sha256:" + row["sha256"].lower(), "Legacy ZIP mismatch")
    return {key: release["tag_name"] for key in NAMES}


def cancel_distribution_draft(remote, tag):
    require(re.fullmatch(TAG, tag), "Invalid distribution tag")
    release = remote.draft(tag)
    active = remote.api("releases/latest")
    require(release["draft"] and release["id"] != active["id"], "Only an unpublished non-active draft can be cancelled")
    active_assets = remote.assets(active["id"])
    before = {name: asset_record(active_assets[name]) for name in NAMES.values()}
    assets = remote.assets(release["id"])
    require("recash-plan.json" in assets and set(assets) <= {"recash-plan.json", "recash-state.json", *NAMES.values()}, "Unrecognized draft; cancellation blocked")
    plan = remote.read_asset(assets["recash-plan.json"], "cancel-plan.json")
    require(plan.get("repository") == remote.repository and plan.get("tag") == tag and plan.get("schema") == 1 and set(plan.get("sources", {})) == set(NAMES) and plan["selected"]["id"] in NAMES, "Draft plan identity mismatch")
    if "recash-state.json" in assets:
        state = remote.read_asset(assets["recash-state.json"], "cancel-state.json")
        verify_state(remote, release, state, assets["recash-plan.json"]["digest"])
    # Recheck immediately before mutation in the same Actions concurrency group.
    fresh = remote.draft(tag)
    require(fresh["id"] == release["id"] and fresh["draft"] and remote.api("releases/latest")["id"] == active["id"], "Draft or active release changed")
    gh("api", "--method", "DELETE", f"{remote.endpoint}/releases/{release['id']}")
    require(all(r["id"] != release["id"] for r in all_releases(remote)), "Draft cancellation not confirmed")
    latest = remote.api("releases/latest")
    after = remote.assets(latest["id"])
    require(latest["id"] == active["id"] and all(asset_record(after[name]) == before[name] for name in NAMES.values()), "Active distribution changed concurrently")
    print(f"DRAFT CANCELLED {tag}; four active ZIP assets unchanged")


def check_overlay_deletion(remote, version, apply=False):
    require(version != "v1.0.0", "Foundation is protected")
    version_tuple(version)
    releases = all_releases(remote)
    active = remote.api("releases/latest")
    active_assets = remote.assets(active["id"])
    active_versions = {}
    blocked = []
    # Read the actual latest release and verify all four current assets.
    if re.fullmatch(TAG, active["tag_name"]):
        state = remote.read_asset(active_assets["recash-state.json"], f"active-{active['id']}.json")
        verify_state(remote, active, state, active_assets["recash-plan.json"]["digest"])
        require(set(state["packages"]) == set(NAMES), "Four active links could not be verified")
        active_versions = {key: row["sharedVersion"] for key, row in state["packages"].items()}
    else:
        # Legacy releases were monolithic; verify their four checksums and version.
        active_versions = verify_legacy_distribution(remote, active, version, active_assets)
    for key in NAMES:
        selected = active_versions[key]
        version_tuple(selected)
        print(f"LINK {key}: {selected} {'BLOCKED' if selected == version else 'not linked'}")
        if selected == version:
            blocked.append(f"active link {key}")
    # Every retained managed distribution is treated as a dependency if its plan
    # or state names the target. Incomplete drafts and unknown releases fail closed.
    for release in releases:
        tag = release["tag_name"]
        if re.fullmatch(TAG, tag):
            assets = remote.assets(release["id"])
            require("recash-plan.json" in assets, f"Incomplete distribution draft {tag}; deletion blocked")
            plan = remote.read_asset(assets["recash-plan.json"], f"plan-{release['id']}.json")
            require(plan.get("repository") == remote.repository and plan.get("tag") == tag and
                    set(plan.get("sources", {})) == set(NAMES) and plan["selected"]["id"] in NAMES,
                    "Distribution plan identity mismatch")
            versions = [plan["selected"]["sharedVersion"]] + [p["sharedVersion"] for p in plan["sources"].values()]
            if "recash-state.json" in assets:
                state = remote.read_asset(assets["recash-state.json"], f"state-{release['id']}.json")
                verify_state(remote, release, state, assets["recash-plan.json"]["digest"])
                require(set(state["packages"]) == set(NAMES), "Incomplete distribution state")
                versions += [p["sharedVersion"] for p in state["packages"].values()]
            elif not release["draft"]:
                raise RuntimeError(f"Published distribution without state: {tag}")
            for item in versions:
                version_tuple(item)
            if version in versions:
                blocked.append(f"historical or pending distribution {tag}")
        elif re.fullmatch(VERSION, tag):
            # A legacy distribution at or after this version is ambiguous, even
            # when no modern plan exists. Do not delete it or infer no dependency.
            if version_tuple(tag) >= version_tuple(version):
                blocked.append(f"legacy distribution {tag}")
        elif re.fullmatch(r"shared-" + VERSION, tag):
            if version_tuple(tag[7:]) > version_tuple(version):
                # Legacy synchronization needs the predecessor chain.
                blocked.append(f"legacy successor {tag}")
        elif not (re.fullmatch(r"object-store-\d+", tag) or re.fullmatch(r"overlay-" + VERSION, tag)):
            blocked.append(f"unrecognized release {tag}")
    require(not blocked, "BLOCK deletion: " + "; ".join(blocked))
    targets = [r for r in releases if r["tag_name"] in {f"overlay-{version}", f"shared-{version}"}]
    require(len(targets) == 1, "No unique isolated or dedicated legacy source release; imported distribution is protected")
    target = targets[0]
    require(target["id"] != active["id"] and target["prerelease"] and not target["draft"], "Target is not a published source release")
    assets = remote.assets(target["id"])
    if target["tag_name"].startswith("shared-"):
        require(set(assets) == {"shared-manifest.json"}, "Legacy source owns unexpected assets; deletion blocked")
        manifest = remote.read_asset(assets["shared-manifest.json"], "legacy-source.json")
        require(manifest.get("schemaVersion") == 2 and manifest.get("repository") == remote.repository and
                manifest.get("sharedVersion") == version and manifest.get("immutable") is True,
                "Legacy source identity mismatch")
        require(all(row.get("storageMode") == "empty" or re.fullmatch(r"object-store-\d+", row.get("releaseTag") or "")
                    for row in manifest["files"]), "Legacy references are not in common storage")
    else:
        require(f"refs/tags/recash-overlays/reserved/{version}" in refs(remote, "recash-overlays/reserved/"),
                "Independent version reservation is missing")
        require({"overlay-manifest.json", "instructions.json"} <= set(assets), "Incomplete independent version")
        manifest = remote.read_asset(assets["overlay-manifest.json"], "delete-manifest.json")
        instructions = remote.read_asset(assets["instructions.json"], "delete-instructions.json")
        require(manifest.get("repository") == remote.repository and manifest.get("sharedVersion") == version and
                manifest.get("baseVersion") == "v1.0.0" and manifest.get("versionStorageMode") == "isolated" and
                manifest.get("immutable") is True and instructions.get("repository") == remote.repository and
                instructions.get("sharedVersion") == version and manifest.get("instructionsSHA256") == assets["instructions.json"]["digest"][7:],
                "Independent deletion identity mismatch")
        expected = {"overlay-manifest.json", "instructions.json"}
        for row in manifest["files"]:
            tag = row.get("releaseTag")
            if row.get("storageMode") == "empty":
                continue
            require(tag == target["tag_name"] or re.fullmatch(r"object-store-\d+", tag or ""), "Unexpected reference dependency")
            if tag == target["tag_name"]:
                name = row["sha256"].upper() + ".bin"
                require(asset_record(assets[name])["digest"] == "sha256:" + row["sha256"].lower() and
                        assets[name]["size"] == row["size"], "Owned object mismatch")
                expected.add(name)
        require(set(assets) == expected, "Unexpected owned assets")
    # Validate other independent manifests cannot point to target's assets.
    for other in releases:
        if other["id"] == target["id"] or not re.fullmatch(r"overlay-" + VERSION, other["tag_name"]):
            continue
        if other["draft"]:
            # Concurrent upload may not yet have metadata; the publishing protocol
            # always references only foundation and its own assets. Fail closed anyway.
            raise RuntimeError(f"Incomplete overlay draft {other['tag_name']}; deletion blocked")
        other_assets = remote.assets(other["id"])
        other_manifest = remote.read_asset(other_assets["overlay-manifest.json"], f"other-{other['id']}.json")
        require(other_manifest.get("baseVersion") == "v1.0.0" and other_manifest.get("sharedVersion") == other["tag_name"][8:] and
                other_manifest.get("repository") == remote.repository and
                all(r.get("releaseTag") != target["tag_name"] for r in other_manifest["files"]),
                f"Other overlay depends on {target['tag_name']}")
    print(f"OVERLAY {version}: {len(assets)} owned assets; {sum(a['size'] for a in assets.values())} bytes")
    if not apply:
        print("OVERLAY deletion preflight passed; no changes made")
        return
    # Same Actions concurrency group as package build/activation. The tombstone
    # is created first so a draft created concurrently cannot activate later.
    require(remote.api("releases/latest")["id"] == active["id"], "Latest changed; deletion blocked")
    tombstone = f"refs/tags/recash-overlays/deleted/{version}"
    if tombstone not in refs(remote, "recash-overlays/deleted/"):
        remote.api("git/refs", "--method", "POST", "-f", f"ref={tombstone}", "-f", f"sha={os.environ['GITHUB_SHA']}")
    # gh api DELETE 204 has no JSON body; use the raw CLI rather than api().
    gh("api", "--method", "DELETE", f"{remote.endpoint}/releases/{target['id']}")
    require(all(r["id"] != target["id"] for r in all_releases(remote)), "Deletion not confirmed")
    latest = remote.api("releases/latest")
    latest_assets = remote.assets(latest["id"])
    require(latest["id"] == active["id"] and all(asset_record(latest_assets[name]) == asset_record(active_assets[name])
            for name in NAMES.values()), "Active distribution changed concurrently")
    print(f"OVERLAY DELETED {version}; all four active ZIP assets unchanged")


def overlay_selftest():
    """No real repository data or mutations. Test the exact cloud safety code."""
    import copy
    import unittest.mock
    import io
    sha = hashlib.sha256(b"fixture").hexdigest()
    def asset(name, identifier, size=7, digest=sha):
        return {"id": identifier, "name": name, "size": size, "digest": "sha256:" + digest, "state": "uploaded"}
    class Fixture:
        repository = "Ahmed333444555666/ReCash-Distribution-Test"
        endpoint = "repos/" + repository
        def __init__(self, root):
            self.folder = root
            self.active = {"id": 1, "tag_name": "v1.0.1", "draft": False, "prerelease": False}
            self.target = {"id": 2, "tag_name": "overlay-v1.0.3", "draft": False, "prerelease": True}
            self.releases = [self.active, self.target]
            self.refs = {"refs/tags/recash-overlays/reserved/v1.0.3"}
            self.mutations = []
            self.active_assets = {name: asset(name, i+10) for i, name in enumerate(NAMES.values())}
            self.active_assets["package-checksums.json"] = asset("package-checksums.json", 20)
            self.checksums = {"version": "v1.0.1", "packages": [{"package": name, "size": 7, "sha256": sha, "verified": True} for name in NAMES.values()]}
            self.overlay_assets = {"overlay-manifest.json": asset("overlay-manifest.json", 30),
                                   "instructions.json": asset("instructions.json", 31),
                                   sha.upper()+".bin": asset(sha.upper()+".bin", 32)}
            self.manifest = {"repository": self.repository, "sharedVersion": "v1.0.3", "baseVersion": "v1.0.0", "versionStorageMode": "isolated", "immutable": True, "instructionsSHA256": sha,
                             "files": [{"path": "ReCash.exe", "sha256": sha, "size": 7, "releaseTag": "overlay-v1.0.3", "storageMode": "remote"}]}
            self.instructions = {"repository": self.repository, "sharedVersion": "v1.0.3"}
        def api(self, endpoint, *args):
            if endpoint == "releases/latest": return self.active
            if endpoint == "releases?per_page=100": return [list(self.releases)]
            if endpoint.startswith("git/matching-refs/tags/"):
                prefix = "refs/tags/" + endpoint.split("git/matching-refs/tags/",1)[1]
                return [[{"ref": ref} for ref in self.refs if ref.startswith(prefix)]]
            if endpoint == "releases/tags/overlay-v1.0.3": return self.target
            if endpoint == "git/refs":
                value = next(x[4:] for x in args if x.startswith("ref="))
                self.refs.add(value); self.mutations.append(("ref", value)); return {"ref": value}
            raise AssertionError(endpoint)
        def assets(self, identifier):
            if identifier == 1: return self.active_assets
            if identifier == 2: return self.overlay_assets
            raise AssertionError(identifier)
        def read_asset(self, record, name):
            return copy.deepcopy({20: self.checksums, 30: self.manifest, 31: self.instructions}[record["id"]])
        def binary(self, row):
            path = self.folder / "payload.bin"
            if not path.exists(): path.write_bytes(b"fixture")
            return path
    with tempfile.TemporaryDirectory(prefix="overlay-fixture-") as directory:
        root = Path(directory)
        fixture = Fixture(root)
        # Archive generation uses the real builder with a synthetic payload.
        file = {"path": "ReCash.exe", "sha256": sha, "size": 7, "storageMode": "remote", "source": "shared", "updateMode": "changed-only"}
        for package in NAMES:
            output = root / NAMES[package]
            build_zip(fixture, package, [file], output)
            with zipfile.ZipFile(output) as archive:
                expected = Path(NAMES[package]).stem + "/ReCash.exe" if package.endswith("-full") else "ReCash.exe"
                require(archive.namelist() == [expected] and archive.read(expected) == b"fixture", "Fixture archive differs")
        check_overlay_deletion(fixture, "v1.0.3", False)
        require(not fixture.mutations, "Preflight changed state")
        # Simulate a modern latest distribution where only mysql-update uses the target.
        linked = Fixture(root)
        linked.active["tag_name"] = "recash-dist-" + "a"*32
        linked.active_assets.pop("package-checksums.json")
        linked.active_assets["recash-plan.json"] = asset("recash-plan.json", 40)
        linked.active_assets["recash-state.json"] = asset("recash-state.json", 41)
        state = {"repository": linked.repository, "tag": linked.active["tag_name"], "releaseId": 1,
                 "planDigest": "sha256:"+sha, "packages": {key: {"sharedVersion": "v1.0.3" if key=="mysql-update" else "v1.0.1", "asset": asset_record(linked.active_assets[name])} for key,name in NAMES.items()}}
        plan = {"repository": linked.repository, "tag": linked.active["tag_name"], "selected": {"id":"mysql-update", "sharedVersion":"v1.0.3"}, "sources": {key:{"sharedVersion":"v1.0.1"} for key in NAMES}}
        old_read=linked.read_asset
        linked.read_asset=lambda record,name: copy.deepcopy(state if record["id"]==41 else plan) if record["id"] in (40,41) else old_read(record,name)
        try: check_overlay_deletion(linked,"v1.0.3",True)
        except RuntimeError as exc: require("active link mysql-update" in str(exc), f"Wrong deletion refusal: {exc}")
        else: raise AssertionError("Linked version deletion accepted")
        require(not linked.mutations, "Linked deletion mutated state")
        # Simulated deletion creates only the tombstone and removes target release.
        def fake_gh(*args, **kwargs):
            require(args == ("api","--method","DELETE",fixture.endpoint+"/releases/2"), "Unexpected write")
            fixture.releases = [r for r in fixture.releases if r["id"] != 2]
            fixture.mutations.append(("delete",2)); return b""
        with unittest.mock.patch.dict(os.environ,{"GITHUB_SHA":"0"*40}), unittest.mock.patch(__name__+".gh", side_effect=fake_gh):
            check_overlay_deletion(fixture,"v1.0.3",True)
        require(fixture.mutations == [("ref","refs/tags/recash-overlays/deleted/v1.0.3"),("delete",2)], "Wrong deletion writes")
        try: ensure_shared_available(fixture,"v1.0.3")
        except RuntimeError: pass
        else: raise AssertionError("Deleted version still usable")
        require(fixture.active in fixture.releases, "Active release changed")
        pending = Fixture(root)
        draft_tag = "recash-dist-" + "b"*32
        draft = {"id": 3, "tag_name": draft_tag, "draft": True, "prerelease": False}
        pending.releases.append(draft)
        pending.draft = lambda tag: draft
        original_assets = pending.assets
        pending.assets = lambda identifier: {"recash-plan.json": asset("recash-plan.json", 50)} if identifier == 3 else original_assets(identifier)
        original_read = pending.read_asset
        pending.read_asset = lambda record, name: {"repository": pending.repository, "tag": draft_tag, "schema": 1, "selected": {"id": "mysql-update", "sharedVersion": "v1.0.3"}, "sources": {key: {"sharedVersion": "v1.0.1"} for key in NAMES}} if record["id"] == 50 else original_read(record, name)
        def cancel_gh(*args, **kwargs):
            require(args == ("api", "--method", "DELETE", pending.endpoint+"/releases/3"), "Unexpected cancellation write")
            pending.releases.remove(draft)
            pending.mutations.append(("delete",3))
            return b""
        draft["draft"] = False
        with unittest.mock.patch(__name__+".gh", side_effect=cancel_gh):
            try: cancel_distribution_draft(pending, draft_tag)
            except RuntimeError: pass
            else: raise AssertionError("Published release cancellation accepted")
            require(not pending.mutations, "Rejected cancellation mutated state")
            draft["draft"] = True
            cancel_distribution_draft(pending, draft_tag)
        require(pending.mutations == [("delete",3)] and pending.active in pending.releases and pending.target in pending.releases, "Cancellation changed other releases")
        print("OVERLAY SELFTEST PASSED: four ZIP layouts, link protection, preflight, isolated deletion, tombstone, explicit draft cancellation")


def main():
    repository = os.environ["RECASH_REPOSITORY"]
    tag = os.environ["RECASH_RELEASE"]
    phase = os.environ["RECASH_PHASE"]
    request = os.environ["RECASH_REQUEST"]
    require(repository in REPOSITORIES and (re.fullmatch(TAG, tag) or (phase in {"check-overlay", "delete-overlay", "selftest"} and re.fullmatch(r"overlay-" + VERSION, tag))) and re.fullmatch(r"[a-f0-9]{32}", request),
            "Invalid distribution request")
    if phase == "selftest":
        require(repository.endswith("-Test"), "Selftest requires private QA repository")
        overlay_selftest()
        return
    with tempfile.TemporaryDirectory(prefix="recash-") as directory:
        remote = GitHub(repository, Path(directory))
        if phase in {"check-overlay", "delete-overlay"}:
            check_overlay_deletion(remote, tag[8:], phase == "delete-overlay")
            return
        if phase == "cancel-draft":
            cancel_distribution_draft(remote, tag)
            return
        require(re.fullmatch(TAG, tag), "Invalid package tag")
        release = remote.draft(tag)
        plan_asset = remote.assets(release["id"])["recash-plan.json"]
        plan = remote.read_asset(plan_asset, "recash-plan.json")
        require(plan["repository"] == repository and plan["tag"] == tag and plan["schema"] == 1 and
                set(plan["sources"]) == set(NAMES) and plan["selected"]["id"] in NAMES and
                re.fullmatch(VERSION, plan["selected"]["sharedVersion"]), "Invalid package plan")
        selected = plan["selected"]
        selected_release = ensure_shared_available(remote, selected["sharedVersion"])
        if selected_release and not selected.get("restore"):
            meta = remote.assets(selected_release["id"])
            manifest = remote.read_asset(meta["overlay-manifest.json"], "selected-overlay-manifest.json")
            require(manifest.get("repository") == repository and manifest.get("sharedVersion") == selected["sharedVersion"] and
                    manifest.get("baseVersion") == "v1.0.0" and manifest.get("versionStorageMode") == "isolated" and
                    manifest.get("immutable") is True, "Independent manifest identity mismatch")
            index = {row["path"].casefold(): row for row in manifest["files"]}
            require(len(index) == len(manifest["files"]) == manifest["fileCount"], "Duplicate independent paths")
            engine = selected["id"].split("-")[0]
            for record in selected.get("files", []):
                if record.get("source") != "shared":
                    continue
                expected = index.get(record["path"].casefold())
                require(expected and all(record.get(field) == expected.get(field) for field in
                        ("path", "sha256", "size", "storageMode", "downloadUrl")), "Package differs from its independent source")
                require(expected.get("target") in {engine, "both", "review"}, "Invalid engine assignment")
                if expected.get("updateMode") not in {None, "", "review"}:
                    require(record.get("updateMode") == expected["updateMode"], "Package update policy changed")
        for row in plan["sources"].values():
            ensure_shared_available(remote, row["sharedVersion"])
        for row in selected.get("files", []):
            url = row.get("downloadUrl") or ""
            if "/releases/download/overlay-" in url:
                require(f"/releases/download/overlay-{selected['sharedVersion']}/" in url,
                        "An independent package cannot inherit another overlay")
        if phase == "build":
            build(remote, release, plan, plan_asset)
        elif phase == "activate":
            approval = os.environ.get("RECASH_APPROVED_DIGEST", "")
            require(re.fullmatch(r"sha256:" + HASH, approval), "Explicit digest approval is required")
            activate(remote, release, plan, plan_asset, approval)
        else:
            raise RuntimeError("Invalid workflow phase")


if __name__ == "__main__":
    main()
