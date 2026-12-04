# /// script
# requires-python = ">=3.10"
# dependencies = ["lamindb==2.12.2", "pyyaml"]
# ///
"""Resolve and download the LaminDB test resources of a Viash project.

Run from the directory containing `_viash.yaml`:

    uv run --script lamin_sync.py resolve <manifest.json>
    uv run --script lamin_sync.py sync <manifest.json>

`resolve` looks up the exact versions of all `lamin://` test resources and
writes them to a manifest. `sync` replaces the `dest` of each resource with
the files listed in the manifest.

Public instances are read anonymously. For private instances, set the
`LAMIN_API_KEY` environment variable.
"""

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath

import yaml

URI = re.compile(
    r"lamin://(?P<instance>[^/]+/[^/]+)/(?P<registry>artifact|collection)/(?P<uid>[A-Za-z0-9]{16}|[A-Za-z0-9]{20})/?"
)


def fail(message: str):
    sys.exit(f"Error: {message}")


def normalise(path: str) -> PurePosixPath:
    return PurePosixPath(os.path.normpath(path))


def overlap(a: PurePosixPath, b: PurePosixPath) -> bool:
    return a == b or a in b.parents or b in a.parents


def lamin_resources() -> list[tuple[dict, PurePosixPath]]:
    """The lamin resources in `_viash.yaml`, with their validated dest."""
    resources = yaml.safe_load(Path("_viash.yaml").read_text())["info"]["test_resources"]
    dests = [normalise(resource["dest"]) for resource in resources]
    out = []
    for resource, dest in zip(resources, dests):
        if resource.get("type", resource["path"].split("://")[0]) != "lamin":
            continue
        if dest.is_absolute() or ".." in dest.parts or str(dest) == ".":
            fail(f"The dest '{dest}' of '{resource['path']}' must be a relative path inside the project.")
        # the dest is replaced on every sync, so it must not contain other resources
        if sum(overlap(dest, other) for other in dests) > 1:
            fail(f"The dest '{dest}' of '{resource['path']}' overlaps with the dest of another test resource.")
        out.append((resource, dest))
    return out


def get(registry, uid: str):
    """Get a record by its uid, or the latest version for a 16-character stem uid."""
    if len(uid) == 20:
        return registry.get(uid=uid)
    return registry.get(uid__startswith=uid, is_latest=True)


def resolve(manifest: Path):
    import lamindb as ln

    out = []
    for resource, dest in lamin_resources():
        match = URI.fullmatch(resource["path"]) or fail(
            f"Invalid path '{resource['path']}': expected 'lamin://<owner>/<instance>/{{artifact,collection}}/<uid>' "
            "with a 20-character uid (exact version) or a 16-character stem uid (latest version)."
        )
        db = ln.DB(match["instance"])
        strip_prefix = resource.get("strip_prefix", "")

        if match["registry"] == "artifact":
            if strip_prefix:
                fail(f"'strip_prefix' is only supported for collections, not for '{resource['path']}'.")
            record = get(db.Artifact, match["uid"])
            files = [(dest, record)]
        else:
            record = get(db.Collection, match["uid"])
            files = []
            for artifact in record.ordered_artifacts.all():
                key = artifact.key or ""
                target = normalise(f"{dest}/{key.removeprefix(strip_prefix)}")
                if not key.startswith(strip_prefix) or dest not in target.parents:
                    fail(f"The key '{key}' of '{artifact.uid}' in '{resource['path']}' does not map to a path inside '{dest}'.")
                files.append((target, artifact))

        print(f"Resolved '{resource['path']}' to {match['registry']} '{record.uid}'")
        out.append({
            "path": resource["path"],
            "dest": str(dest),
            "instance": match["instance"],
            "uid": record.uid,
            "files": [
                {"target": str(target), "uid": artifact.uid, "hash": artifact.hash}
                for target, artifact in files
            ],
        })

    manifest.write_text(json.dumps(out, indent=2))


def sync(manifest: Path):
    import lamindb as ln

    for resource in json.loads(manifest.read_text()):
        print(f"Syncing '{resource['path']}' to '{resource['dest']}'")
        db = ln.DB(resource["instance"])
        dest = Path(resource["dest"])
        if dest.is_dir() and not dest.is_symlink():
            shutil.rmtree(dest)
        else:
            dest.unlink(missing_ok=True)
        for file in resource["files"]:
            target = Path(file["target"])
            target.parent.mkdir(parents=True, exist_ok=True)
            # move out of the lamin cache, so files are not stored twice
            shutil.move(db.Artifact.get(uid=file["uid"]).cache(mute=True, is_run_input=False), target)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("resolve", "sync"):
        fail(f"Usage: {sys.argv[0]} {{resolve,sync}} <manifest.json>")

    # GitHub Actions passes an unset secret as an empty string
    if not os.environ.get("LAMIN_API_KEY"):
        os.environ.pop("LAMIN_API_KEY", None)
    # use a throwaway cache, since downloads are moved out of it
    os.environ["LAMIN_CACHE_DIR"] = tempfile.mkdtemp(prefix="lamin_cache_")

    try:
        {"resolve": resolve, "sync": sync}[sys.argv[1]](Path(sys.argv[2]))
    finally:
        shutil.rmtree(os.environ["LAMIN_CACHE_DIR"], ignore_errors=True)
