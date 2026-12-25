"""Provenance identity for derived records (plan D1/D2).

Every derived record (SurrealDB document, SurrealDB relation, Neo4j node,
Neo4j relationship) carries four fields:

    src_file      canon-relative POSIX path of the JSONL file the record came from
    src_line      1-based line number in src_file AT LOAD TIME (revision-scoped
                  locator only - never used for equality)
    content_hash  sha256 over the canonical JSON of the PARSED canon record
    src_line_id   "<src_file>#<record_key>@<content_hash[:16]>" - the stable
                  source line ID (contains no line number, so a merge that
                  renumbers the canon does not change it)

Pure functions: no I/O, no store access. The values never contain an absolute
path and never contain canon payload text (ids, hashes, relative paths, ints).
"""
import hashlib
import json
from pathlib import Path

HASH_ALGO = "sha256-canonjson-v1"


def canonical_json(obj) -> str:
    """Canonical JSON: sorted keys, no insignificant whitespace, UTF-8 text kept
    literal (no \\u escapes), so the hash is stable under key order and
    re-serialisation."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def content_hash(obj) -> str:
    """64-hex sha256 of the canonical JSON of a parsed canon record."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def edge_record_key(src: str, etype: str, dst: str) -> str:
    """Raw edge triple with the type upper-cased - NOT the sanitised/hashed
    Surreal edge_key (load_graph.edge_key)."""
    return f"{src}|{etype.upper()}|{dst}"


def src_line_id(src_file: str, record_key: str, chash: str) -> str:
    """The stable source line ID: file + record key + first 16 hash chars."""
    return f"{src_file}#{record_key}@{chash[:16]}"


def canon_relpath(dir_path: Path, file_name: str, root: Path) -> str:
    """Canon-relative POSIX path of a canon file - never an absolute path."""
    dir_path = Path(dir_path)
    root = Path(root)
    try:
        rel = dir_path.relative_to(root).as_posix()
    except ValueError:
        return f"{dir_path.name}/{file_name}"
    return f"{rel}/{file_name}"


def stamp(src_file: str, src_line: int, record_key: str, obj: dict) -> dict:
    """The four provenance values for one canon record."""
    chash = content_hash(obj)
    return {
        "src_file": src_file,
        "src_line": int(src_line),
        "content_hash": chash,
        "src_line_id": src_line_id(src_file, record_key, chash),
    }
