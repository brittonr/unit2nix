"""Pack a store-closure delta without rewriting signed Nix metadata."""
from hashlib import sha256
from pathlib import PurePosixPath
import shutil
import time
from urllib.request import ProxyHandler, build_opener
from zipfile import ZIP_STORED, ZipFile

from cache import STORE, http_metrics, require, save, serve


def seed_key(paths, old_producer, new_producer):
    return sha256("\n".join([old_producer, new_producer, *sorted(paths)]).encode()).hexdigest()


def cache_objects(cache, roots, present, extra):
    paths = {"nix-cache-info", *extra}
    seen = set(present)
    pending = list(roots)
    while pending:
        store_path = pending.pop()
        if store_path in seen:
            continue
        seen.add(store_path)
        relative = PurePosixPath(store_path)
        require(relative.parent.as_posix() == STORE.rstrip("/") and "-" in relative.name,
                "invalid store reference in cache metadata")
        metadata = relative.name.split("-", 1)[0] + ".narinfo"
        fields = {}
        for line in (cache / metadata).read_text().splitlines():
            key, _, value = line.partition(": ")
            if key in ("StorePath", "URL", "References"):
                require(key not in fields, f"duplicate {key} in {metadata}")
                fields[key] = value
        require(fields.get("StorePath") == store_path and fields.get("URL", "").startswith("nar/")
                and "References" in fields, f"incomplete or inconsistent {metadata}")
        paths.update((metadata, fields["URL"]))
        pending.extend(STORE + ref for ref in fields["References"].split())
    return paths


def pack_bundle(depot, sources):
    depot.mkdir()
    members = {}
    archive = depot / "delta.zip"
    start = time.monotonic()
    with ZipFile(archive, "w", compression=ZIP_STORED) as bundle:
        for label, cache, roots, present, extra in sources:
            paths = cache_objects(cache, roots, present, extra)
            for path in sorted(paths):
                relative = PurePosixPath(path)
                require(path == relative.as_posix() and not relative.is_absolute()
                        and relative.parts and ".." not in relative.parts, "invalid observed cache path")
                source = cache / path
                require(source.is_file() and source.resolve().is_relative_to(cache.resolve()),
                        "observed cache path is not a published object")
                member = f"{label}/{path}"
                members[member] = source.stat().st_size
                bundle.write(source, member)
    return members, {"bytes": archive.stat().st_size, "objects": len(members),
                     "sha256": digest(archive), "seconds": time.monotonic() - start}


def digest(path):
    checksum = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(128 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def fetch_bundle(depot, dest, members, packed):
    size = packed["bytes"]
    archive = dest / "delta.zip"
    start = time.monotonic()
    with serve(depot) as (url, requests):
        opener = build_opener(ProxyHandler({}))
        with opener.open(f"{url}/delta.zip", timeout=60) as response, archive.open("wb") as output:
            require(response.headers.get("Content-Length") == str(size), "unexpected bundle length")
            remaining = size
            while remaining:
                chunk = response.read(min(remaining, 128 * 1024))
                require(chunk, "truncated cache bundle")
                output.write(chunk)
                remaining -= len(chunk)
    require(digest(archive) == packed["sha256"], "bundle content digest differs")
    with ZipFile(archive) as bundle:
        require(len(bundle.infolist()) == len(members)
                and {item.filename: item.file_size for item in bundle.infolist()} == members,
                "bundle differs from the publication manifest")
        for member in sorted(members):
            path = dest / member
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
    save(dest / "bundle-requests.json", requests)
    return {"seconds": time.monotonic() - start, **http_metrics(requests)}
