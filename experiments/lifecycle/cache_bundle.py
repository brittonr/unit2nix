"""Pack observed cache objects without altering signed Nix metadata."""
from pathlib import Path, PurePosixPath
import shutil
import time
from urllib.request import ProxyHandler, build_opener
from zipfile import ZIP_STORED, ZipFile

from cache import http_metrics, read_json, require, save, serve


def pack_bundle(depot, sources):
    depot.mkdir()
    members = {}
    archive = depot / "delta.zip"
    start = time.monotonic()
    with ZipFile(archive, "w", compression=ZIP_STORED) as bundle:
        for label, cache, trace in sources:
            paths = {r["path"] for r in read_json(trace) if r["status"] == 200}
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
    return members, {"seconds": time.monotonic() - start, "bytes": archive.stat().st_size, "objects": len(members)}


def fetch_bundle(depot, dest, members, size):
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
    with ZipFile(archive) as bundle:
        require(len(bundle.infolist()) == len(members)
                and {item.filename: item.file_size for item in bundle.infolist()} == members,
                "bundle differs from the observed cache manifest")
        for member in sorted(members):
            path = dest / member
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
    save(dest / "bundle-requests.json", requests)
    return {"seconds": time.monotonic() - start, **http_metrics(requests)}
