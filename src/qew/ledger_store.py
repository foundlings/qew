"""Read and write the ledger's files. Every write makes a new file or edits one item file."""

from dataclasses import dataclass, field, replace
from functools import cached_property
from datetime import datetime, UTC
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import subprocess
import threading
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager

from qew import attachments, evidence_header, filelock, ledger_aliases, ledger_head, ledger_index, ledger_layout, snapshot_cache, snapshot_reuse, trace
from qew.errors import NotFound, QewError
from qew.mirror_types import MirrorRecord
from qew.ledger_aliases import ITEM_FILE
from qew.ledger_config import LEDGER_FILE, Config
from qew.ledger_event import Event, Folded, State, fold, needs_after, parse_event, parse_event_trusted, valid_actor
from qew.ledger_item import Item, clean_item_text, parse_item, raw_item_text, read_item_text, render_item
from qew.jsontypes import JsonObject
from qew.lazy_map import AdaptiveMap, LazyMap
from qew.ledger_ids import DEFAULT_MODES, event_id, next_id, parse_modes, sort_key

if TYPE_CHECKING:
    from qew.pr_record import DeliveryRequests

SNAPSHOT_READERS = 16  # threads reading item and event files at once
SNAPSHOT_PARALLEL_FROM = 200  # fewer files than this are read in one thread


MIRROR_EPOCH = 0  # grows with every mirror or baseline write of this process: an index built from the mirrors is only valid for one value


def _parallel[T](read: Callable[[str], T], names: list[str]) -> list[T]:
    """`read` over the names, on several threads once there are many: the reads wait on the disk, not the interpreter."""
    if len(names) <= SNAPSHOT_PARALLEL_FROM:
        return [read(name) for name in names]
    with ThreadPoolExecutor(max_workers=SNAPSHOT_READERS) as pool:
        return list(pool.map(read, names))
_SHARING = False  # inside `sharing()`: one command run, whose reads may reuse what an earlier read of the unchanged ledger built


@contextmanager
def sharing() -> Generator[None]:
    """One command run: its snapshots and mirror reads share a build until the run writes. Never kept across runs (another process may write)."""
    global _SHARING
    _SHARING = True
    try:
        yield
    finally:
        _SHARING = False
        _FULL.clear()
        _MIRRORS.clear()


_FULL: dict[str, tuple[int, Snapshot]] = {}  # ledger path -> (writes at the build, the full snapshot)
_MIRRORS: dict[str, tuple[int, dict[str, list[MirrorRecord]]]] = {}  # ledger path -> (writes at the read, mirrors by item)
ADAPT_AFTER = 200  # single reads of a lazy snapshot before it builds everything at once
_INTENTS = threading.Lock()  # sync workers add and clear creating intents in one shared file

def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_configured: str | None = None


def _safe(name: str, source: str) -> str:
    """The actor is untrusted text (it may become a forge label): one printable token, else refuse."""
    if not valid_actor(name):
        raise QewError(f"{source} must be one word without spaces, commas or control characters", 3)
    return name


def actor() -> str:
    """Who is acting: QEW_ACTOR, else the configured VCS user name. Never the operating-system login."""
    global _configured
    named = os.environ.get("QEW_ACTOR")
    if named:
        return _safe(named, "QEW_ACTOR")
    if _configured is None:
        for argv in (["git", "config", "user.name"], ["jj", "config", "get", "user.name"]):
            try:
                result = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode == 0 and result.stdout.strip():
                _configured = result.stdout.strip()
                break
    if not _configured:
        raise QewError("no identity: run `git config user.name NAME` (or set QEW_ACTOR); qew never uses the OS login", 2)
    # A configured display name is routinely "First Last": flatten whitespace and commas, refuse control characters.
    return _safe("-".join(_configured.replace(",", " ").split()), "git/jj user.name")


@dataclass(frozen=True)
class Files:
    """What a read of the ledger's files gave: item texts by directory name, the alias map, the event directories of each item
    (its own and any it had before a migration) and their event files as (name, text)."""

    ids: list[str]
    texts: dict[str, str]
    aliases: ledger_aliases.Aliases
    homes: dict[str, list[str]]
    rows: dict[str, snapshot_cache.Rows]
    trusted: frozenset[str] = frozenset()  # event directories whose text the cache has validated


@dataclass(frozen=True)
class Ledger:
    path: Path
    prefix: str = ""
    id_modes: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_MODES))
    schema: int = 5  # the declared schema_version; `fields` need 5 (see ledger_config.WORKABLE_SCHEMA)
    evidence_strict: bool = True  # qew-ledger.toml `evidence = "lenient"` opts out of the proof-or-typed-absence rule
    commits: bool = True  # the ledger's writes are committed ([replication] auto_commit): only then does its commit say what changed

    @property
    def items_dir(self) -> Path:
        return self.path / "items"

    @property
    def events_dir(self) -> Path:
        return self.path / "events"

    @property
    def mirrors_dir(self) -> Path:
        return self.path / "mirrors"

    @property
    def sharded(self) -> bool:
        """Schema 8 keeps each item's directories under a shard of its id (see ledger_layout)."""
        return ledger_layout.is_sharded(self.schema)

    def home(self, root: Path, name: str) -> Path:
        """The directory of one item (or of an id it had) under `items`, `events`, `mirrors` or `baselines`."""
        return ledger_layout.home(root, name, self.sharded)

    def homes_in(self, root: Path) -> list[Path]:
        return ledger_layout.homes(root, self.sharded)

    # -- reading
    def item_ids(self) -> list[str]:
        if not self.items_dir.is_dir():
            return []
        cache = snapshot_cache.for_ledger(self.path)
        with trace.phase("list items"):  # the alias index names every directory holding an item file: no stat per item
            stale = ledger_aliases.scan(
                self.items_dir, (lambda: cache.items(self.items_dir, self._raw_item, False, self.sharded)) if cache is not None else None,
                self.sharded, fresh=True).superseded
            return [name for name in ledger_aliases.known_stems(self.items_dir) if name not in stale]

    def item_path(self, item_id: str) -> Path:
        """The item file: `items/<ID>/item.md`; the id is only in the directory name."""
        return self.home(self.items_dir, item_id) / ITEM_FILE

    def attachments_dir(self, item_id: str) -> Path:
        return self.home(self.items_dir, item_id) / attachments.DIRECTORY

    def find_blob(self, item_id: str, blob: str) -> Path | None:
        """The stored file of an attachment, under the item's id or any id it had before a migration."""
        for name in (item_id, *self.aliases().of(item_id)):
            found = self.attachments_dir(name) / blob
            if found.is_file():
                return found
        return None

    def store_blob(self, item_id: str, source: Path, blob: str) -> bool:
        """Copy `source` to the item's immutable blob file: False when those bytes are already stored there.

        Journaled like every write, so a failed command removes what it created."""
        target = self.attachments_dir(item_id) / blob
        if target.exists():
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            shutil.copyfile(source, temporary)
            os.replace(temporary, target)
        except OSError as error:
            raise QewError(f"cannot store {source} as {target}: {error}", 3) from None
        finally:
            temporary.unlink(missing_ok=True)
        if JOURNAL is not None:
            JOURNAL.append((target, None))
        return True

    def aliases(self) -> ledger_aliases.Aliases:
        cache = snapshot_cache.for_ledger(self.path)
        return ledger_aliases.scan(self.items_dir, (lambda: cache.items(self.items_dir, self._raw_item, sharded=self.sharded)) if cache is not None else None, self.sharded)

    def events_homes(self, item_id: str) -> list[Path]:
        return self._homes(self.events_dir, item_id)

    def _homes(self, root: Path, item_id: str) -> list[Path]:
        """The directories that may hold this item's files: under its id, and under any id it had before a migration."""
        return [self.home(root, name) for name in (item_id, *self.aliases().of(item_id))]

    def load_item(self, item_id: str) -> Item:
        path = self.item_path(item_id)
        try:
            text = read_item_text(path, str(path))
        except (OSError, UnicodeError) as error:
            raise QewError(f"{path}: {error}", 1) from None
        item = parse_item(text, str(path))
        if item.id != item_id:
            raise QewError(f"{path}: header id {item.id} does not match the directory name", 1)
        return item

    def _raw_item(self, name: str) -> str:
        path = self.item_path(name)
        try:
            return raw_item_text(path)
        except (OSError, UnicodeError) as error:
            return snapshot_cache.Unreadable(f"{path}: {error}")

    def _event_rows(self, directory: Path) -> snapshot_cache.Rows:
        """(name, text) of each event file of a directory, by name."""
        rows = []
        for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
            try:
                rows.append((path.stem, path.read_text(encoding="utf-8")))
            except (OSError, UnicodeError) as error:
                rows.append((path.stem, snapshot_cache.Unreadable(f"{path}: {error}")))
        return rows

    def _events_of(self, item_id: str, homes: list[str], rows: Mapping[str, snapshot_cache.Rows],
                   trusted: frozenset[str] = frozenset()) -> list[Event]:
        events = []
        seen = set()
        prefix = str(self.events_dir)  # strings, not pathlib: this runs once per event (142,000 on foundlings)
        for home in homes:
            where = f"{prefix}/{ledger_layout.shard(home)}/{home}" if self.sharded else f"{prefix}/{home}"
            for name, text in rows.get(home, []):
                if name in seen:
                    continue  # a migration copied it under the new id before removing the old file
                seen.add(name)
                if isinstance(text, snapshot_cache.Unreadable):
                    raise QewError(str(text), 1)
                events.append(parse_event_trusted(name, text) if home in trusted else parse_event(name, text, f"{where}/{name}.json"))
        return sorted(events, key=lambda event: event.id)

    def load_events(self, item_id: str) -> list[Event]:
        homes = [item_id, *self.aliases().of(item_id)]
        return self._events_of(item_id, homes, {home: self._event_rows(self.home(self.events_dir, home)) for home in homes})

    def mirrors_by_item(self, item_ids: Iterable[str]) -> dict[str, list[MirrorRecord]]:
        """`load_mirrors` of every item in one pass: only the items with a mirror directory are read, several at once, and what a
        read verb already asked for is kept until this process writes (so its next question reads only the items it has not seen)."""
        key = str(self.path)
        everyone = list(item_ids)
        kept = _MIRRORS.get(key)
        known: dict[str, list[MirrorRecord]] = kept[1] if _SHARING and kept is not None and kept[0] == ledger_aliases.writes() else {}
        missing = [item_id for item_id in everyone if item_id not in known]
        if missing:
            present = {path.name for path in self.homes_in(self.mirrors_dir)}
            wanted = [item_id for item_id in missing if present.intersection((item_id, *self.aliases().of(item_id)))]
            read: dict[str, list[MirrorRecord]] = {item_id: [] for item_id in missing}
            read.update(zip(wanted, _parallel(self.load_mirrors, wanted), strict=True))  # the reads wait on the disk: several at once
            known = {**known, **read}
            if _SHARING:
                _MIRRORS[key] = (ledger_aliases.writes(), known)
        return {item_id: known[item_id] for item_id in everyone}

    def load_mirrors(self, item_id: str) -> list[MirrorRecord]:
        """Mirror records: the committed identity merged with the item's committed baseline."""
        mirrors = []
        seen = set()
        for directory in self._homes(self.mirrors_dir, item_id):
            for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
                if path.stem in seen:
                    continue  # a migration copied it under the new id already
                seen.add(path.stem)
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, ValueError) as error:
                    raise QewError(f"{path}: {error}", 1) from None
                if not isinstance(value, dict):
                    raise QewError(f"{path}: a mirror is one JSON object", 1)
                mirrors.append(cast(MirrorRecord, {**value, **self.read_state(item_id, path.stem), "_target": path.stem}))
        return mirrors

    # -- sync baseline: what the forge was last synced to, committed one file per item and target
    @property
    def baselines_dir(self) -> Path:
        return self.path / BASELINES

    def baseline_files(self, item_id: str, target: str) -> list[Path]:
        """The committed baselines of one item and target, oldest first. A writer adds a new file (a base35-time id, so
        two machines never write the same path) and removes the older ones: concurrent writers add distinct files and
        delete the same ones, which git merges cleanly, and the newest file wins."""
        found = [path for home in self._homes(self.baselines_dir, item_id) for path in (sorted((home / target).glob("*.json")) if (home / target).is_dir() else [])]
        return sorted(found, key=lambda path: path.stem)

    def state_path(self, item_id: str, target: str) -> Path:
        """The pre-baseline local cache; read when no baseline is committed yet, never written."""
        return self.path / ".qew" / "state" / target / f"{item_id}.json"

    def _newest_baseline(self, item_id: str, target: str) -> tuple[str, str] | None:
        """(stem, text) of the newest committed baseline of one item and target, under its id or any id it had before a migration."""
        cache = snapshot_cache.for_ledger(self.path)
        homes = [home.name for home in self._homes(self.baselines_dir, item_id)]
        if cache is None:
            files = self.baseline_files(item_id, target)
            return None if not files else (files[-1].stem, _baseline_text(files[-1]))
        found = [one for one in (cache.baseline(lambda name: self.home(self.baselines_dir, name), home, target, _newest_baseline_file) for home in homes) if one is not None]
        return max(found, key=lambda one: one[0]) if found else None

    def read_state(self, item_id: str, target: str) -> JsonObject:
        newest = self._newest_baseline(item_id, target)
        if newest is not None:
            return _baseline_object(newest[1], f"{self.home(self.baselines_dir, item_id) / target / newest[0]}.json")
        path = next((p for p in (self.state_path(name, target) for name in (item_id, *self.aliases().of(item_id))) if p.is_file()), None)
        if path is None:
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return {}  # a damaged cache only costs a redundant forge update; the ledger is untouched
        return value if isinstance(value, dict) else {}

    def commit_local_baselines(self, target: str) -> int:
        """Write a committed baseline for every mirrored item of `target` that has only the older local sync state.
        Returns how many were written; an item with a baseline is left alone."""
        count = 0
        for item_id in self.item_ids():
            if self._newest_baseline(item_id, target) is not None or not (self.home(self.mirrors_dir, item_id) / f"{target}.json").is_file():
                continue
            state = self.read_state(item_id, target)
            if state:
                self.write_baseline(item_id, target, state)
                count += 1
        return count

    def write_baseline(self, item_id: str, target: str, state: JsonObject) -> None:
        """Record the forge-synced state of one item. Nothing is written when only the sync time changed."""
        global MIRROR_EPOCH
        MIRROR_EPOCH += 1
        newest = self._newest_baseline(item_id, target)
        if newest is not None:
            current = self.read_state(item_id, target)
            if {k: v for k, v in current.items() if k != "synced_at"} == {k: v for k, v in state.items() if k != "synced_at"}:
                return
        text = json.dumps(state, sort_keys=True, indent=2) + "\n"
        directory = self.home(self.baselines_dir, item_id) / target
        if newest is not None and directory / f"{newest[0]}.json" in _MINTED:
            _write(directory / f"{newest[0]}.json", text, exclusive=False)  # this session's own file: rewrite it rather than mint another
            return
        files = self.baseline_files(item_id, target)
        directory.mkdir(parents=True, exist_ok=True)
        fresh = directory / f"{event_id(files[-1].stem if files else '')}.json"
        _write(fresh, text, exclusive=False)
        _MINTED.add(fresh)
        for older in files:
            discard(older)

    def read_files(self, verify: bool = False) -> Files:
        """The text of every item file and event file, through the snapshot cache (`snapshot_cache`): only the files whose stat
        changed are read. `verify` reads them all, counts what the cache had wrong and repairs it (`qew check`)."""
        cache = snapshot_cache.for_ledger(self.path)
        head, touched, since = self._cache_commit(cache) if cache is not None and not verify else ("", None, 0)
        if cache is not None:
            texts = cache.items(self.items_dir, self._raw_item, verify, self.sharded, touched, since)
        else:
            names = sorted(path.name for path in self.homes_in(self.items_dir) if (path / ITEM_FILE).is_file())
            texts = dict(zip(names, _parallel(self._raw_item, names), strict=True))
        aliases = ledger_aliases.scan(self.items_dir, lambda: texts, self.sharded)
        ids = sorted(name for name in texts if name not in aliases.superseded)
        homes = {item_id: [item_id, *aliases.of(item_id)] for item_id in ids}
        wanted = {home for each in homes.values() for home in each}
        if cache is not None:
            rows, trusted = cache.events(lambda name: self.home(self.events_dir, name), wanted, self._event_rows, verify, touched, since)
            if head:
                cache.set_head(head)
        else:
            trusted = frozenset()
            listed = sorted(wanted)
            rows = dict(zip(listed, _parallel(lambda home: self._event_rows(self.home(self.events_dir, home)), listed), strict=True))
        return Files(ids, texts, aliases, homes, rows, trusted)

    def _cache_commit(self, cache: snapshot_cache.SnapshotCache) -> tuple[str, set[str] | None, int]:
        """(commit now, the names a commit diff says changed since the cache was made current or None when that is unknown, the time
        from which a file counts as possibly uncommitted). The names are every path component under items/ and events/ of a changed file."""
        if not self.commits:
            return "", None, 0
        head = ledger_head.tip(self.path)
        if not head:
            return "", None, 0
        since = ledger_head.tip_time_ns(self.path, head) - snapshot_cache.RACY_NS
        stored = cache.stored_head()
        if not stored:
            return head, None, since
        paths = [] if stored == head else ledger_head.changed(self.path, stored, head)
        if paths is None:
            return head, None, since
        return head, {part for path in paths for part in path.split("/")[1:-1]}, since

    def snapshot(self, verify: bool = False, lazy: bool = True) -> Snapshot:
        """The ledger as of now. `lazy` is for a write verb that reads a few items by id: the item list comes from the alias map
        and each item, its events and its fold are read from its own files when first asked for, so the snapshot is as exact as
        the files and costs what the verb touches. `QEW_NO_LAZY=1` and `verify` take the full snapshot."""
        held = snapshot_reuse.held()
        if lazy and not verify and held is None and not os.environ.get("QEW_NO_LAZY"):
            return self._lazy()
        if held is None or verify or JOURNAL is None:
            return self._build(verify)
        key = str(self.path)
        earlier = held.get(key)
        fresh = self._refreshed(cast(Snapshot, earlier[0]), JOURNAL[earlier[1]:]) if earlier is not None and earlier[1] <= len(JOURNAL) else None
        built = fresh if fresh is not None else self._build(False)
        held[key] = (built, len(JOURNAL))
        return built

    def _refreshed(self, earlier: Snapshot, entries: Entries) -> Snapshot | None:
        """`earlier` with the items the journal `entries` wrote read again; None when only a full build can be trusted."""
        ids = snapshot_reuse.touched(self.path, entries, self.sharded)
        if ids is None:
            return None
        if not ids:
            return earlier
        aliases = self.aliases()
        items = dict(earlier.items)
        new_events: dict[str, list[Event]] = {}
        new_folds: dict[str, Folded] = {}
        for item_id in sorted(ids):
            if item_id not in items or item_id in aliases.superseded or aliases.of(item_id):
                return None
            where = str(self.item_path(item_id))
            text = self._raw_item(item_id)
            if isinstance(text, snapshot_cache.Unreadable):
                return None
            raw = parse_item(clean_item_text(text, where), where)
            if raw.id != item_id:
                return None
            new_events[item_id] = self._events_of(item_id, [item_id], {item_id: self._event_rows(self.home(self.events_dir, item_id))})
            items[item_id] = ledger_aliases.canonical_item(replace(raw, needs=needs_after(raw.needs, new_events[item_id])), aliases)
            new_folds[item_id] = fold(new_events[item_id])
        events = earlier.events.updated(new_events) if isinstance(earlier.events, LazyMap) else {**earlier.events, **new_events}
        folds = earlier.folds.updated(new_folds) if isinstance(earlier.folds, LazyMap) else {**earlier.folds, **new_folds}
        return Snapshot(self, items, folds, events)

    def _lazy(self) -> Snapshot:
        with trace.phase("ledger snapshot (lazy)"):
            cache = snapshot_cache.for_ledger(self.path)
            aliases = ledger_aliases.scan(
                self.items_dir, (lambda: cache.items(self.items_dir, self._raw_item, False, self.sharded)) if cache is not None else None, self.sharded,
                fresh=True)
            ids = [name for name in ledger_aliases.known_stems(self.items_dir) if name not in aliases.superseded]
            loaded: dict[str, tuple[Item, list[Event], Folded]] = {}

            def one(item_id: str) -> tuple[Item, list[Event], Folded]:
                if item_id not in loaded:
                    loaded[item_id] = self._read_item(item_id, aliases)
                return loaded[item_id]

            built: list[Snapshot] = []

            def everything() -> Snapshot:
                if not built:
                    kept = _FULL.get(str(self.path))
                    # a second snapshot of an unchanged ledger reuses the first build; one that lists an item another process created since
                    # (a push runs for minutes) needs a build that holds it, or it would name a key its own items do not have
                    if kept is None or kept[0] != ledger_aliases.writes() or not all(item_id in kept[1].items for item_id in ids):
                        kept = (ledger_aliases.writes(), self._build(False))
                        if _SHARING:
                            _FULL[str(self.path)] = kept
                    built.append(kept[1])
                return built[0]

            items = AdaptiveMap(ids, {}, {item_id: (lambda item_id=item_id: one(item_id)[0]) for item_id in ids},  # bound per item
                                lambda: everything().items, ADAPT_AFTER)
            events = AdaptiveMap(ids, {}, {item_id: (lambda item_id=item_id: one(item_id)[1]) for item_id in ids},  # bound per item
                                 lambda: everything().events, ADAPT_AFTER)
            folds = AdaptiveMap(ids, {}, {item_id: (lambda item_id=item_id: one(item_id)[2]) for item_id in ids},  # bound per item
                                lambda: everything().folds, ADAPT_AFTER)
            store = self.path / ".qew" if (self.path / ".qew").is_dir() and snapshot_cache.enabled() else None
            index = ledger_index.Lazy(lambda: ledger_index.current(
                store, ids, self.item_path, lambda item_id: [self.home(self.events_dir, name) for name in (item_id, *aliases.of(item_id))], one,
                lambda: (everything().items, everything().folds, everything().events), self._commits(aliases)))
            return Snapshot(self, cast(dict[str, Item], items), folds, events, index)

    def _commits(self, aliases: ledger_aliases.Aliases) -> ledger_index.Commits:
        return ledger_index.Commits(lambda: ledger_head.tip(self.path) if self.commits else "", lambda old, new: ledger_head.changed(self.path, old, new), aliases.canonical,
                                    lambda: not filelock.is_held(self.path / ".qew" / "lock"), lambda commit: ledger_head.tip_time_ns(self.path, commit))

    def _read_item(self, item_id: str, aliases: ledger_aliases.Aliases) -> tuple[Item, list[Event], Folded]:
        """One item as the full snapshot builds it: its file, its events (and those under an old id), its needs after edge events, its fold."""
        where = str(self.item_path(item_id))
        text = self._raw_item(item_id)
        if isinstance(text, snapshot_cache.Unreadable):
            raise QewError(str(text), 1)
        raw = parse_item(clean_item_text(text, where), where)
        if raw.id != item_id:
            raise QewError(f"{where}: header id {raw.id} does not match the directory name", 1)
        homes = [item_id, *aliases.of(item_id)]
        rows = {home: self._event_rows(self.home(self.events_dir, home)) for home in homes}
        events = self._events_of(item_id, homes, rows)
        item = ledger_aliases.canonical_item(replace(raw, needs=needs_after(raw.needs, events)), aliases)
        return item, events, fold(events)

    def _build(self, verify: bool) -> Snapshot:
        with trace.phase("ledger snapshot (full)"):
            return self._assemble(verify)

    def _assemble(self, verify: bool) -> Snapshot:
        files = self.read_files(verify)
        items: dict[str, Item] = {}
        folds: dict[str, Folded] = {}
        events: dict[str, list[Event]] = {}
        later_events: dict[str, Callable[[], list[Event]]] = {}
        later_folds: dict[str, Callable[[], Folded]] = {}
        event_map: LazyMap[list[Event]] | None = None
        for item_id in files.ids:
            where = str(self.item_path(item_id))
            if isinstance(files.texts[item_id], snapshot_cache.Unreadable):
                raise QewError(str(files.texts[item_id]), 1)
            raw = parse_item(clean_item_text(files.texts[item_id], where), where)
            if raw.id != item_id:
                raise QewError(f"{where}: header id {raw.id} does not match the directory name", 1)
            homes = files.homes[item_id]
            if all(home in files.trusted for home in homes):
                # the cache validated these events when they entered it: only the edge events make the needs, the rest waits for a reader
                needs = needs_after(raw.needs, self._edge_events(homes, files.rows, files.trusted))
                later_events[item_id] = lambda item_id=item_id, homes=homes: self._events_of(item_id, homes, files.rows, files.trusted)  # bound per item
                later_folds[item_id] = lambda item_id=item_id: fold(cast(LazyMap[list[Event]], event_map)[item_id])  # bound per item
            else:
                events[item_id] = self._events_of(item_id, homes, files.rows, files.trusted)
                needs = needs_after(raw.needs, events[item_id])
                folds[item_id] = fold(events[item_id])
            items[item_id] = ledger_aliases.canonical_item(replace(raw, needs=needs), files.aliases)
        if not later_events:
            return Snapshot(self, items, folds, events)
        event_map = LazyMap(list(files.ids), events, later_events)
        return Snapshot(self, items, LazyMap(list(files.ids), folds, later_folds), event_map)

    def _edge_events(self, homes: list[str], rows: Mapping[str, snapshot_cache.Rows], trusted: frozenset[str]) -> list[Event]:
        """The `edge` events of an item's directories, parsing only the files whose text can be one (the rest are not looked at)."""
        found: list[Event] = []
        seen: set[str] = set()
        for home in homes:
            for name, text in rows.get(home, []):
                if name in seen or isinstance(text, snapshot_cache.Unreadable) or '"edge"' not in text:
                    continue
                seen.add(name)
                event = parse_event_trusted(name, text)
                if event.type == "edge":
                    found.append(event)
        return found

    def cache_mismatches(self) -> int:
        """How many entries the last verifying snapshot found different from the files."""
        cache = snapshot_cache.for_ledger(self.path)
        return cache.mismatches if cache is not None else 0

    # -- resolving
    def _is_exact_item(self, text: str) -> bool:
        """The id names an item file and is neither an old id of another item nor a leftover copy under one."""
        if not self.item_path(text).is_file():
            return False
        aliases = self.aliases()
        return text not in aliases.by_alias and text not in aliases.superseded

    def resolve(self, reference: str, ids: Iterable[str] | None = None) -> str:
        """Full ID from an exact ID, an exact ID ignoring case, or a unique prefix."""
        text = reference.strip()
        if not text:
            raise QewError("an item id is required", 2)
        if ids is None and self._is_exact_item(text):
            return text  # a write names its item: no listing of every item directory under the lock
        known = list(ids if ids is not None else self.item_ids())
        if text in known:
            return text
        renamed = self.aliases().by_alias.get(text)
        if renamed in known:
            return renamed
        folded = [item for item in known if item.lower() == text.lower()]
        if len(folded) == 1:
            return folded[0]
        matches = [item for item in known if item.lower().startswith(text.lower())]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise NotFound(f"no item matches `{reference}`")
        raise QewError(f"`{reference}` is ambiguous: {', '.join(sorted(matches, key=sort_key)[:8])}", 2)

    # -- writing
    def write_item(self, item: Item, overwrite: bool = False) -> None:
        if item.fields and self.schema < 5:
            raise QewError(f"{item.id}: fields need schema_version 5; run `qew migrate-layout` first (an older qew cannot read the header key)", 2)
        path = self.item_path(item.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write(path, render_item(item), exclusive=not overwrite)

    def append_event(self, item_id: str, event_type: str, at: str = "", by: str = "", **data: Any) -> Event:
        directory = self.home(self.events_dir, item_id)
        directory.mkdir(parents=True, exist_ok=True)
        existing = sorted(path.stem for path in directory.glob("*.json"))
        event = Event(event_id(existing[-1] if existing else ""), event_type, at or now(), by or actor(), dict(data))
        _write(directory / f"{event.id}.json", event.to_json(), exclusive=True)
        if event_type == "completed" and self.item_path(item_id).is_file():
            shown = evidence_header.header_values(event.data)  # the item shows its own proof, or why there is none
            if shown is not None:
                item = self.load_item(item_id)
                self.write_item(replace(item, evidence=shown[0], evidence_absent=shown[1]), overwrite=True)
        return event

    def write_mirror(self, item_id: str, target: str, value: MirrorRecord) -> None:
        """Identity keys go to the committed mirror file (written once); everything else is the item's committed baseline."""
        global MIRROR_EPOCH
        MIRROR_EPOCH += 1
        identity = {k: v for k, v in value.items() if k in MIRROR_IDENTITY}
        volatile = {k: v for k, v in value.items() if k not in MIRROR_IDENTITY and k != "_target"}
        directory = self.home(self.mirrors_dir, item_id)
        path = directory / f"{target}.json"
        current = {}
        if path.is_file():
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                current = {}
        if {k: current.get(k) for k in identity} != identity or not path.is_file():
            directory.mkdir(parents=True, exist_ok=True)
            merged = {**{k: v for k, v in current.items() if k in MIRROR_IDENTITY}, **identity}
            _write(path, json.dumps(merged, sort_keys=True, indent=2) + "\n", exclusive=False)
        self.write_baseline(item_id, target, {**self.read_state(item_id, target), **volatile})

    def cursor_path(self, target: str) -> Path:
        return self.path / ".qew" / "state" / target / "cursor.json"

    def read_cursor(self, target: str) -> JsonObject:
        """The pull cursor of one target (see pull_cursor); {} when absent or damaged."""
        path = self.cursor_path(target)
        if not path.is_file():
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return {}  # a damaged cursor only costs one extra full listing
        return value if isinstance(value, dict) else {}

    def write_cursor(self, target: str, value: JsonObject) -> None:
        path = self.cursor_path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_local(path, json.dumps(value, sort_keys=True, indent=2) + "\n")

    def pace_dir(self, target: str) -> Path:
        return self.path / ".qew" / "state" / target

    def intent_path(self, target: str) -> Path:
        return self.path / ".qew" / "state" / target / "creating.json"

    def creating_intents(self, target: str) -> JsonObject:
        """Items whose forge issue this machine started creating and has not yet recorded: {item id: ISO time}.

        Local, never committed; a damaged file reads as empty (the cost is one cheap-path create).
        """
        path = self.intent_path(target)
        if not path.is_file():
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def record_creating(self, target: str, item_id: str) -> None:
        """Write the intent before the create is sent: a crash after the forge applied it leaves this behind."""
        with _INTENTS:
            intents = self.creating_intents(target)
            intents.setdefault(item_id, now())
            path = self.intent_path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_local(path, json.dumps(intents, sort_keys=True, indent=2) + "\n")

    def clear_creating(self, target: str, item_id: str) -> None:
        with _INTENTS:
            intents = self.creating_intents(target)
            if intents.pop(item_id, None) is None:
                return
            path = self.intent_path(target)
            if intents:
                _write_local(path, json.dumps(intents, sort_keys=True, indent=2) + "\n")
            else:
                path.unlink(missing_ok=True)

    def layout_path(self, target: str) -> Path:
        return self.path / ".qew" / "state" / target / "board-layout.json"

    def read_board_layout(self, target: str) -> JsonObject | None:
        """The board structure a worker cached for one target (see Forge.board_layout); None when absent or damaged."""
        try:
            value = json.loads(self.layout_path(target).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return None  # a damaged cache only costs one structure read
        return value if isinstance(value, dict) else None

    def write_board_layout(self, target: str, value: JsonObject) -> None:
        path = self.layout_path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_local(path, json.dumps(value, sort_keys=True) + "\n")

    def read_page_files(self, target: str) -> dict[int, object]:
        """The cached listing pages of a target by page number; damaged files are left out."""
        found: dict[int, object] = {}
        for path in (self.path / ".qew" / "state" / target / "pages").glob("*.json"):
            try:
                found[int(path.stem)] = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                continue
        return found

    def write_page_files(self, target: str, pages: dict[int, JsonObject]) -> None:
        """Replace the cached pages with exactly `pages`."""
        directory = self.path / ".qew" / "state" / target / "pages"
        directory.mkdir(parents=True, exist_ok=True)
        for path in directory.glob("*.json"):
            if int(path.stem) not in pages:
                path.unlink(missing_ok=True)
        for number, value in pages.items():
            _write_local(directory / f"{number}.json", json.dumps(value, sort_keys=True) + "\n")

    def remove_mirror(self, item_id: str, target: str) -> None:
        """Forget one mirror file (journaled like every write, so the session commits the deletion)."""
        global MIRROR_EPOCH
        MIRROR_EPOCH += 1
        discard(self.home(self.mirrors_dir, item_id) / f"{target}.json")
        for older in self.baseline_files(item_id, target):
            discard(older)
        self.state_path(item_id, target).unlink(missing_ok=True)

    def read_board(self, target: str) -> JsonObject | None:
        path = self.path / "boards" / f"{target}.json"
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise QewError(f"{path}: {error}", 1) from None
        if not isinstance(value, dict) or not isinstance(value.get("id"), str):
            raise QewError(f"{path}: a board record needs a string `id`", 1)
        return value

    @property
    def views_dir(self) -> Path:
        return self.path / "views"

    def write_view(self, name: str, value: JsonObject, overwrite: bool) -> None:
        """One file per named board view; a new name never replaces an existing file."""
        self.views_dir.mkdir(parents=True, exist_ok=True)
        _write(self.views_dir / f"{name}.json", json.dumps(value, sort_keys=True, indent=2) + "\n", exclusive=not overwrite)

    def write_board(self, target: str, value: JsonObject) -> None:
        directory = self.path / "boards"
        directory.mkdir(parents=True, exist_ok=True)
        _write(directory / f"{target}.json", json.dumps(value, sort_keys=True, indent=2) + "\n", exclusive=False)

    def new_id(self, kind: str, taken: Iterable[str] | None = None) -> str:
        return next_id(self.id_modes[kind], taken if taken is not None else self.item_ids())


@dataclass(frozen=True)
class Snapshot:
    ledger: Ledger
    items: dict[str, Item]
    folds: Mapping[str, Folded]  # a LazyMap on a cached ledger: an item is folded when first read
    events: Mapping[str, list[Event]]
    index: ledger_index.Lazy | None = None  # a lazy snapshot's stored edges: children, blocks and claims without reading items

    def short(self, item_id: str) -> str:
        return item_id

    def edges(self) -> ledger_index.LedgerIndex | None:
        """The edge index of a lazy snapshot (built on first ask), or None for a full snapshot, which answers from its items."""
        return None if self.index is None else self.index.get()

    def claims_of(self, who: str) -> int:
        """How many items `who` holds a claim on."""
        edges = self.edges()
        if edges is not None:
            return edges.claims_of(who)
        return sum(1 for folded in self.folds.values() if folded.state == State.CLAIMED and folded.owner == who)

    @cached_property
    def _delivery_requests(self) -> DeliveryRequests:
        """Read the reverse declaration edges once per snapshot, only when a claim needs them."""
        from qew import pr_record

        return pr_record.delivery_requests(self.ledger)

    @property
    def closing_requests(self) -> dict[str, list[MirrorRecord]]:
        return self._delivery_requests.closes

    @property
    def partial_requests(self) -> dict[str, list[MirrorRecord]]:
        return self._delivery_requests.remains

    @cached_property
    def derived(self) -> Mapping[str, tuple[State | None, tuple[str, ...]]]:
        """item id -> (effective state, holders); an epic is in progress while a direct child is claimed. A lazy snapshot answers one item at a time."""
        from qew import epic_claims

        return epic_claims.derive(self) if self.index is None else epic_claims.Lazy(self)


def open_ledger(path: Path, prefix: str) -> Ledger:
    if not (path / LEDGER_FILE).is_file():
        raise QewError(f"{path} is not a ledger ({LEDGER_FILE} is missing); run `qew init`", 2)
    try:
        data = tomllib.loads((path / LEDGER_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise QewError(f"{path / LEDGER_FILE}: {error}", 1) from None
    mode = data.get("evidence", "strict")
    if mode not in ("strict", "lenient"):
        raise QewError(f'{path / LEDGER_FILE}: evidence must be "strict" or "lenient"', 1)
    declared = data.get("schema_version", 1)
    return Ledger(path, prefix, parse_modes(data.get("id_mode"), ("epic", "issue", "task")), declared if type(declared) is int else 1, mode == "strict")


def ledger_for(config: Config) -> Ledger:
    """Open the configured ledger with the checkout's commit policy."""
    return replace(open_ledger(config.ledger_path, config.prefix), commits=config.replication.auto_commit)


BASELINES = "baselines"
_MINTED: set[Path] = set()  # baseline files this process wrote
MIRROR_IDENTITY = ("forge", "url", "kind", "number", "node_id", "issue_url", "head", "opener", "items", "pr_title")
MISS_HOOK: Callable[[], bool] | None = None  # set by the replication session: fetch the ledger remote once, True when it brought something in


def pulled_on_miss() -> bool:
    """Whether a lookup that found nothing should look again: true after a fetch that changed the ledger."""
    return MISS_HOOK is not None and MISS_HOOK()


@dataclass(frozen=True)
class Moved:
    """The `previous` of a journal entry for a file a write moved here: rolling back moves it to where it was."""

    original: Path


type Previous = str | Moved | None
type Entries = list[tuple[Path, Previous]]

JOURNAL: Entries | None = None  # (path, previous text, or where it was moved from, or None for a new file) while a session records


def journal_start() -> None:
    global JOURNAL
    JOURNAL = []


def journal_take() -> Entries:
    global JOURNAL
    taken, JOURNAL = JOURNAL or [], None
    return taken


_TOP_DIRECTORIES = ("items", "events", "mirrors", "baselines", "prs")


def _prune_empty(directory: Path) -> None:
    """Remove `directory` and each emptied parent below the ledger's top-level directories: a rolled-back write must not leave an
    empty `events/_xx/<id>` behind (git cannot carry it, and a read would take it for an orphan)."""
    for parent in (directory, *directory.parents):
        if parent.name in _TOP_DIRECTORIES:
            return
        try:
            parent.rmdir()
        except OSError:
            return  # not empty: it holds other writes


def journal_rollback(entries: Entries) -> None:
    """Undo recorded writes, newest first: restore previous text, move a moved file back, or delete a new file."""
    for path, previous in reversed(entries):
        if isinstance(previous, Moved):
            previous.original.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, previous.original)
            for parent in path.parents:  # the directories the move emptied: the shard and the item directory
                if parent.name in ("items", "events", "mirrors", "baselines"):
                    break
                try:
                    parent.rmdir()
                except OSError:
                    break
        elif previous is None:
            path.unlink(missing_ok=True)
            _prune_empty(path.parent)  # the per-item directory (and its shard) the write created, then the attachments directory's parents
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(previous, encoding="utf-8")
        ledger_aliases.note_change(path)


def moved(source: Path, target: Path) -> None:
    """Record that the ledger file `source` was moved to `target` (the caller moved it): the session commits both paths and a
    failed command moves it back."""
    if JOURNAL is not None:
        JOURNAL.append((target, Moved(source)))
    ledger_aliases.note_change(source)
    ledger_aliases.note_change(target)


def discard(path: Path) -> None:
    """Delete a ledger file, journaled like every write so the session commits (or rolls back) the deletion."""
    if JOURNAL is not None:
        JOURNAL.append((path, path.read_text(encoding="utf-8") if path.exists() else None))
    path.unlink(missing_ok=True)
    if path.name == ITEM_FILE:  # an item directory left empty goes with its file (attachments keep it)
        try:
            path.parent.rmdir()
        except OSError:
            pass
    ledger_aliases.note_change(path)


def read_text_exact(path: Path) -> str:
    """A ledger file's text with its line endings exactly as stored."""
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read()


def write_new(path: Path, text: str) -> None:
    """Create a ledger file (and its directory); journaled, and refused when the file exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _write(path, text, exclusive=True)


def write_replacing(path: Path, text: str) -> None:
    """Replace a ledger file whole; journaled so a failed command restores it."""
    _write(path, text, exclusive=False)


def _baseline_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise QewError(f"{path}: {error}", 1) from None


def _baseline_object(text: str, where: str) -> JsonObject:
    try:
        value = json.loads(text)
    except ValueError as error:
        raise QewError(f"{where}: {error}", 1) from None
    if not isinstance(value, dict):
        raise QewError(f"{where}: a baseline is one JSON object", 1)
    return value


def _newest_baseline_file(directory: Path) -> tuple[str, str] | None:
    """(stem, text) of the newest baseline in one target directory, or None when it holds none."""
    try:
        names = sorted(path.stem for path in directory.glob("*.json"))
    except OSError:
        return None
    return (names[-1], _baseline_text(directory / f"{names[-1]}.json")) if names else None


def _write_local(path: Path, text: str) -> None:
    """Atomic write of a local cache file (not journaled, not committed)."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
    ledger_aliases.note_change(path)


def _write(path: Path, text: str, exclusive: bool) -> None:
    """Write whole or not at all: a temporary file then an atomic link or rename."""
    previous = path.read_text(encoding="utf-8") if JOURNAL is not None and path.exists() else None
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        if exclusive:
            try:
                os.link(temporary, path)
            except FileExistsError:
                raise QewError(f"{path} already exists; ledger files are never overwritten here", 1) from None
        else:
            os.replace(temporary, path)
        ledger_aliases.note_change(path)
        if JOURNAL is not None:
            JOURNAL.append((path, previous))
    except OSError as error:
        raise QewError(f"cannot write {path}: {error}", 3) from None
    finally:
        if temporary.exists():
            temporary.unlink()
