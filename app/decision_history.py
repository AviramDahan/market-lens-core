"""Read plain or losslessly compressed decision logs without changing their identity."""
import gzip
from pathlib import Path

from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException


def resolve_decision(path: Path) -> Path | None:
    for candidate in (path, path.with_name(path.name + ".gz")):
        if candidate.is_file():
            return candidate
    return None


def decision_files(directory: Path, pattern: str = "*.jsonl") -> dict[str, Path]:
    archived = {p.name[:-3]: p for p in directory.glob(pattern + ".gz")}
    archived.update({p.name: p for p in directory.glob(pattern)})
    return dict(sorted(archived.items()))


def open_decision(path: Path):
    return gzip.open(path, "rt", encoding="utf-8") if path.suffix == ".gz" else path.open(encoding="utf-8")


def decoded_chunks(path: Path):
    with gzip.open(path, "rb") as stream:
        yield from iter(lambda: stream.read(128 * 1024), b"")


class ResultStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            parts = Path(path).parts
            if exc.status_code != 404 or len(parts) != 2:
                raise
            if parts[0] == "decisions" and parts[1].endswith(".jsonl"):
                media = "application/x-ndjson"
            elif parts[0] == "diagnostics" and parts[1].startswith("diagnostics_") and parts[1].endswith(".json"):
                media = "application/json"
            else:
                raise
            # Use Starlette's root containment checks for the compressed asset too.
            import anyio
            packed, stat = await anyio.to_thread.run_sync(self.lookup_path, path + ".gz")
            if stat is None or not Path(packed).is_file():
                raise
            return StreamingResponse(iter(()) if scope["method"] == "HEAD" else decoded_chunks(Path(packed)),
                                     media_type=media)
