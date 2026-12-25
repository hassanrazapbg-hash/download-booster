from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
import os
from pathlib import Path

CATEGORIES: tuple[str, ...] = (
    "Compressed",
    "Documents",
    "Music",
    "Programs",
    "Video",
    "General",
)
DEFAULT_CATEGORY = "General"
ConflictResolver = Callable[[Path], Path]

_COMPOUND_EXTENSIONS = frozenset(
    {
        ".tar.gz",
        ".tar.bz2",
        ".tar.xz",
        ".tar.zst",
        ".tar.lz4",
    }
)

EXTENSION_CATEGORIES: dict[str, str] = {
    # Compressed
    ".zip": "Compressed",
    ".rar": "Compressed",
    ".7z": "Compressed",
    ".tar": "Compressed",
    ".gz": "Compressed",
    ".bz2": "Compressed",
    ".xz": "Compressed",
    ".tgz": "Compressed",
    ".tbz2": "Compressed",
    ".txz": "Compressed",
    ".zst": "Compressed",
    ".lz": "Compressed",
    ".lz4": "Compressed",
    ".cab": "Compressed",
    ".gzip": "Compressed",
    ".tar.gz": "Compressed",
    ".tar.bz2": "Compressed",
    ".tar.xz": "Compressed",
    ".tar.zst": "Compressed",
    ".tar.lz4": "Compressed",
    # Documents
    ".pdf": "Documents",
    ".doc": "Documents",
    ".docx": "Documents",
    ".xls": "Documents",
    ".xlsx": "Documents",
    ".ppt": "Documents",
    ".pptx": "Documents",
    ".txt": "Documents",
    ".rtf": "Documents",
    ".odt": "Documents",
    ".ods": "Documents",
    ".odp": "Documents",
    ".csv": "Documents",
    ".tsv": "Documents",
    ".md": "Documents",
    ".epub": "Documents",
    ".djvu": "Documents",
    ".tex": "Documents",
    ".pages": "Documents",
    ".numbers": "Documents",
    ".key": "Documents",
    # Music
    ".mp3": "Music",
    ".wav": "Music",
    ".flac": "Music",
    ".aac": "Music",
    ".ogg": "Music",
    ".oga": "Music",
    ".wma": "Music",
    ".m4a": "Music",
    ".opus": "Music",
    ".aiff": "Music",
    ".aif": "Music",
    ".alac": "Music",
    ".mid": "Music",
    ".midi": "Music",
    # Programs
    ".exe": "Programs",
    ".msi": "Programs",
    ".dmg": "Programs",
    ".pkg": "Programs",
    ".deb": "Programs",
    ".rpm": "Programs",
    ".appimage": "Programs",
    ".apk": "Programs",
    ".ipa": "Programs",
    ".bat": "Programs",
    ".cmd": "Programs",
    ".sh": "Programs",
    ".ps1": "Programs",
    ".msix": "Programs",
    ".jar": "Programs",
    # Video
    ".mp4": "Video",
    ".mkv": "Video",
    ".avi": "Video",
    ".mov": "Video",
    ".wmv": "Video",
    ".flv": "Video",
    ".webm": "Video",
    ".m4v": "Video",
    ".mpeg": "Video",
    ".mpg": "Video",
    ".3gp": "Video",
    ".ts": "Video",
    ".vob": "Video",
    ".ogv": "Video",
}


def _normalize_extension_map(extension_map: Mapping[str, str] | None) -> dict[str, str]:
    if not extension_map:
        return {}
    normalized: dict[str, str] = {}
    for ext, category in extension_map.items():
        key = ext.strip().lower()
        if not key.startswith("."):
            key = f".{key}"
        normalized[key] = category
    return normalized


def _split_stem_and_suffix(name: str) -> tuple[str, str]:
    p = Path(name)
    suffixes = p.suffixes
    if len(suffixes) >= 2:
        compound = "".join(suffixes[-2:]).lower()
        if compound in _COMPOUND_EXTENSIONS:
            raw_suffix = "".join(suffixes[-2:])
            return name[: -len(raw_suffix)], raw_suffix
    return p.stem, p.suffix


def categorize_filename(
    filename: str | Path,
    *,
    extension_map: Mapping[str, str] | None = None,
) -> str:
    """Map a filename's extension to its category subfolder."""
    name = Path(filename).name
    p = Path(name)
    custom = _normalize_extension_map(extension_map)
    suffixes = p.suffixes

    if len(suffixes) >= 2:
        compound = "".join(suffixes[-2:]).lower()
        if compound in custom:
            return custom[compound]
        if compound in EXTENSION_CATEGORIES:
            return EXTENSION_CATEGORIES[compound]

    single = p.suffix.lower()
    if single:
        if single in custom:
            return custom[single]
        if single in EXTENSION_CATEGORIES:
            return EXTENSION_CATEGORIES[single]

    return DEFAULT_CATEGORY


def resolve_duplicate_path(
    path: str | Path,
    *,
    conflict_resolver: ConflictResolver | None = None,
    reserved_paths: Collection[str | Path] | None = None,
) -> Path:
    """Resolve filename collisions via a custom hook or auto-incrementing suffix."""
    candidate = Path(path)
    reserved_norm = {
        os.path.normcase(os.path.abspath(str(p))) for p in (reserved_paths or ())
    }

    def _is_taken(target: Path) -> bool:
        return (
            target.exists()
            or target.with_name(f"{target.name}.part").exists()
            or os.path.normcase(os.path.abspath(str(target))) in reserved_norm
        )

    if not _is_taken(candidate):
        return candidate

    if conflict_resolver is not None:
        return Path(conflict_resolver(candidate))

    stem, suffix = _split_stem_and_suffix(candidate.name)
    counter = 1
    while True:
        next_candidate = candidate.with_name(f"{stem} ({counter}){suffix}")
        if not _is_taken(next_candidate):
            return next_candidate
        counter += 1


def resolve_categorized_path(
    base_dir: str | Path,
    filename: str,
    *,
    category: str | None = None,
    conflict_resolver: ConflictResolver | None = None,
    reserved_paths: Collection[str | Path] | None = None,
    create_dir: bool = True,
    extension_map: Mapping[str, str] | None = None,
) -> tuple[Path, str]:
    """Return a non-colliding destination path inside its category subfolder."""
    resolved_category = category or categorize_filename(
        filename,
        extension_map=extension_map,
    )
    target_dir = Path(base_dir) / resolved_category
    if create_dir:
        target_dir.mkdir(parents=True, exist_ok=True)
    dest = resolve_duplicate_path(
        target_dir / Path(filename).name,
        conflict_resolver=conflict_resolver,
        reserved_paths=reserved_paths,
    )
    return dest, resolved_category


class Categorizer:
    """Helper encapsulating extension mapping and duplicate resolution."""

    def __init__(
        self,
        *,
        extension_map: Mapping[str, str] | None = None,
        conflict_resolver: ConflictResolver | None = None,
    ) -> None:
        self.extension_map = _normalize_extension_map(extension_map)
        self.conflict_resolver = conflict_resolver

    def categorize(self, filename: str | Path) -> str:
        return categorize_filename(filename, extension_map=self.extension_map)

    def resolve_path(
        self,
        base_dir: str | Path,
        filename: str,
        *,
        category: str | None = None,
        conflict_resolver: ConflictResolver | None = None,
        reserved_paths: Collection[str | Path] | None = None,
        create_dir: bool = True,
    ) -> tuple[Path, str]:
        resolver = conflict_resolver if conflict_resolver is not None else self.conflict_resolver
        return resolve_categorized_path(
            base_dir,
            filename,
            category=category,
            conflict_resolver=resolver,
            reserved_paths=reserved_paths,
            create_dir=create_dir,
            extension_map=self.extension_map,
        )
