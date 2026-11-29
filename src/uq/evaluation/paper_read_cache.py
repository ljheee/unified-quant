"""Optional process-local caches for immutable paper replay diagnostics."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path

from ..backtest.execution_facts import ExecutionFactsStore
from ..execution import stores
from ..execution.corporate_action_book import PaperCorporateActionBook


def _clone(value):
    try:
        return value.copy(deep=True)
    except TypeError:
        return copy.deepcopy(value)


def _clone_result(value):
    if isinstance(value, tuple):
        return tuple(_clone(item) for item in value)
    return _clone(value)


def _source_revision(path: Path | str | None):
    if path is None:
        return None
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return object()


def install_paper_read_caches() -> None:
    """Cache immutable inputs after their first complete validation.

    Callers use this only for a single read-only replay or reconciliation
    process. Cached store values remain path- and tax-review-revision scoped;
    source PDFs inside a review are assumed immutable for the process lifetime.
    """
    if getattr(stores, "_paper_diagnostic_read_cache_installed", False):
        return

    original_book_loader = PaperCorporateActionBook.from_bound_panels.__func__
    book_cache = {}

    def cached_book(
        cls, root, *, action_generation_id, action_checksum_sha256,
        calendar_generation_id, calendar_checksum_sha256,
        start_date, end_date, snapshot=None, tax_review_path=None,
    ):
        key = (
            str(Path(root).resolve()), action_generation_id, action_checksum_sha256,
            calendar_generation_id, calendar_checksum_sha256, start_date, end_date,
            None if tax_review_path is None
            else str(Path(tax_review_path).resolve()),
            _source_revision(tax_review_path),
        )
        if key not in book_cache:
            book_cache[key] = original_book_loader(
                cls, root, action_generation_id=action_generation_id,
                action_checksum_sha256=action_checksum_sha256,
                calendar_generation_id=calendar_generation_id,
                calendar_checksum_sha256=calendar_checksum_sha256,
                start_date=start_date, end_date=end_date, snapshot=None,
                tax_review_path=tax_review_path,
            )
        base = book_cache[key]
        return cls(
            copy.deepcopy(base.schedule), list(base.trading_dates),
            panel_generation_id=action_generation_id,
            panel_checksum_sha256=action_checksum_sha256,
            snapshot=snapshot, tax_review=copy.deepcopy(base.tax_review),
        )

    PaperCorporateActionBook.from_bound_panels = classmethod(cached_book)
    original_facts_reader = ExecutionFactsStore.read
    facts_cache = {}

    def cached_facts(self, generation):
        key = (self.root.resolve(), generation)
        if key not in facts_cache:
            facts_cache[key] = original_facts_reader(self, generation)
        manifest, frame = facts_cache[key]
        return dict(manifest), frame.copy(deep=False)

    ExecutionFactsStore.read = cached_facts

    store_types = (
        stores.ExecutionConfigV2Store,
        stores.OrderPlanV2Store,
        stores.ExecutionResultV2Store,
        stores.PaperPortfolioStateV2Store,
        stores.ExecutionConfigV3Store,
        stores.OrderPlanV3Store,
        stores.ExecutionResultV3Store,
        stores.PaperPortfolioStateV3Store,
        stores.ExecutionConfigV4Store,
        stores.OrderPlanV4Store,
        stores.ExecutionResultV4Store,
        stores.PaperPortfolioStateV4Store,
    )
    path_indexes = {}

    def scan_index(directory: Path) -> dict[str, list[Path]]:
        index: dict[str, list[Path]] = {}
        for path in directory.rglob("generation=*"):
            index.setdefault(path.name.removeprefix("generation="), []).append(path)
        for paths in index.values():
            paths.sort()
        return index

    original_publishers = {
        store_type: store_type.publish for store_type in store_types
    }
    original_manifest_readers = {
        store_type: store_type._read_manifest for store_type in store_types
    }
    original_readers = {
        store_type: store_type.read for store_type in store_types
    }
    for store_type in store_types:
        def cached_publish(
            self, manifest, *args,
            _publisher=original_publishers[store_type], **kwargs,
        ):
            path = _publisher(self, manifest, *args, **kwargs)
            key = (type(self), self.directory.resolve())
            index = path_indexes.setdefault(key, scan_index(self.directory))
            generation_id = manifest.get("generation_id")
            candidates = index.setdefault(generation_id, [])
            published_path = path if isinstance(path, Path) else self._partition_path(manifest)
            if published_path not in candidates:
                candidates.append(published_path)
                candidates.sort()
            return path

        store_type.publish = cached_publish

        def cached_manifest(
            self, generation_id, *,
            _reader=original_manifest_readers[store_type],
        ):
            key = (type(self), self.directory.resolve())
            if key not in path_indexes:
                path_indexes[key] = scan_index(self.directory)
            elif len(path_indexes[key].get(generation_id, [])) != 1:
                # Publication can add a generation during one replay process.
                path_indexes[key] = scan_index(self.directory)
            token = self._read_index.set(path_indexes[key])
            try:
                return _reader(self, generation_id)
            finally:
                self._read_index.reset(token)

        store_type._read_manifest = cached_manifest
        cache = {}

        def cached_read(
            self, generation_id, *,
            _reader=original_readers[store_type], _cache=cache,
        ):
            review_path = getattr(self, "tax_review_path", None)
            action_root = getattr(self, "action_root", None)
            market_root = getattr(self, "market_root", None)
            key = (
                self.root.resolve(), generation_id,
                None if action_root is None else Path(action_root).resolve(),
                None if market_root is None else Path(market_root).resolve(),
                None if review_path is None
                else str(Path(review_path).resolve()),
                _source_revision(review_path),
            )
            if key not in _cache:
                _cache[key] = _reader(self, generation_id)
            return _clone_result(_cache[key])

        store_type.read = cached_read
    stores._paper_diagnostic_read_cache_installed = True
