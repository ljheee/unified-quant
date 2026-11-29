from __future__ import annotations

import json
import os
import io
import math
from datetime import date, datetime
import shutil
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pyarrow as pa
import pyarrow.parquet as parquet
import numpy as np
import pandas as pd

from ..contracts.model_layer import (
    ModelContractLoader,
    bind_reviewed_quality_decision,
    file_sha256_bytes,
    paper_execution_identities,
    resolve_subject_quality_decision,
    sha256_json,
)
from ..contracts.paths import reject_symlinks_within
from ..errors import ContractError
from ..runtime import current_runtime_mode

if TYPE_CHECKING:
    from ..risk.publication import ConfigPublicationBinding


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_tree(path: Path) -> None:
    fsync_dir(path)
    for child in sorted(path.iterdir()):
        if child.is_dir():
            fsync_tree(child)
        else:
            fd = os.open(child, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


class _ImmutablePaperManifestStore:
    def __init__(self, root: Path | str, *, family: str, directory: str,
                 contract_version: int = 1) -> None:
        self.root = Path(root)
        self.family = family
        self.directory = self.root / directory
        self.contract_version = contract_version
        self._read_index: ContextVar[dict[str, list[Path]] | None] = ContextVar(
            f"paper_read_index_{id(self)}", default=None
        )

    @contextmanager
    def indexed_reads(self):
        """Index candidate paths for one bounded read operation, never across calls."""
        def scan() -> dict[str, list[Path]]:
            index: dict[str, list[Path]] = {}
            for path in self.directory.rglob("generation=*"):
                index.setdefault(path.name.removeprefix("generation="), []).append(path)
            for paths in index.values():
                paths.sort()
            return index

        index = scan()
        token = self._read_index.set(index)
        try:
            yield
            if scan() != index:
                raise ContractError(f"paper {self.family} partition inventory changed during readback")
        finally:
            self._read_index.reset(token)

    def _safe_resolve(self, path: Path) -> Path:
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ContractError("unsafe or missing paper path") from exc
        reject_symlinks_within(self.root, path, label="paper store path")
        try:
            resolved.relative_to(self.root.resolve(strict=False))
        except ValueError as exc:
            raise ContractError("paper path escapes storage root") from exc
        return resolved

    def _partition_path(self, manifest: dict[str, Any]) -> Path:
        raise NotImplementedError

    def _validate_manifest_identity(self, manifest: dict[str, Any]) -> None:
        expected_generation, expected_digest = paper_execution_identities(
            manifest, schema_name=self.family
        )
        if (
            manifest.get("generation_id") != expected_generation
            or manifest.get("manifest_digest_sha256") != expected_digest
        ):
            raise ContractError(f"paper {self.family} manifest identity mismatch")

    def _read_manifest(self, generation_id: str) -> tuple[Path, dict[str, Any]]:
        index = self._read_index.get()
        candidates = (list(self.directory.rglob(f"generation={generation_id}"))
                      if index is None else index.get(generation_id, []))
        if len(candidates) != 1:
            raise ContractError(f"paper {self.family} partition is missing or ambiguous")
        manifest_path = candidates[0] / "manifest.json"
        self._safe_resolve(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("contract_version") != self.contract_version:
            wanted = "v2" if isinstance(manifest, dict) and manifest.get("contract_version") == 2 else f"v{self.contract_version}"
            raise ContractError(f"paper {self.family} requires its reviewed {wanted} reader")
        ModelContractLoader.validate(self.family, manifest)
        self._validate_manifest_identity(manifest)
        return candidates[0], manifest

    def _publish_review(self, report: dict[str, Any], checksum: str) -> None:
        review_path = self.root / "external_quality_reviews" / f"{checksum}.json"
        if review_path.exists():
            existing = json.loads(review_path.read_text(encoding="utf-8"))
            if existing != report:
                raise ContractError("external quality review already exists with different content")
            return
        review_path.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write_json(review_path, report)

    def _atomic_write_json(self, path: Path, payload: dict[str, Any]) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        fsync_dir(path.parent)

    def _publish_json(self, manifest: dict[str, Any]) -> Path:
        partition = self._partition_path(manifest)
        manifest_path = partition / "manifest.json"
        if manifest_path.exists() or partition.exists():
            raise ContractError(f"paper {self.family} partition already exists: {partition}")
        staging = partition.parent / f".staging_{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            self._atomic_write_json(staging / "manifest.json", manifest)
            fsync_tree(staging)
            os.replace(staging, partition)
            fsync_dir(partition.parent)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return partition

    def read(self, generation_id: str) -> dict[str, Any]:
        _, manifest = self._read_manifest(generation_id)
        return manifest

    def _require_publish_version(self, manifest: dict[str, Any]) -> None:
        if manifest.get("contract_version") != self.contract_version:
            wanted = "v2" if manifest.get("contract_version") == 2 else f"v{self.contract_version}"
            raise ContractError(f"{wanted} paper {self.family} requires its reviewed {wanted} publisher")

    @property
    def quality_binding_type(self) -> str:
        return f"{self.family}_v{self.contract_version}"


class ExecutionConfigStore(_ImmutablePaperManifestStore):
    def __init__(self, root: Path | str) -> None:
        super().__init__(root, family="execution_config", directory="execution-configs")

    def _partition_path(self, manifest: dict[str, Any]) -> Path:
        return self.directory / manifest["execution_id"] / f"generation={manifest['generation_id']}"

    def publish(
        self,
        manifest: dict[str, Any],
        *,
        quality_decision: dict[str, Any],
        risk_decision: dict[str, Any],
        config_publication: "ConfigPublicationBinding",
    ) -> Path:
        self._require_publish_version(manifest)
        _require_paper_runtime()
        config_publication.assert_can_publish_config()
        _validate_executable_risk_decision(risk_decision, manifest)
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name=self.family
        )
        quality_decision = resolve_subject_quality_decision(
            quality_decision, subject_generation_id=manifest["generation_id"], subject_content_sha256=manifest["generation_id"]
        )
        report, checksum = bind_reviewed_quality_decision(
            quality_decision,
            binding_type=self.quality_binding_type,
            subject_generation_id=manifest["generation_id"],
            subject_content_sha256=manifest["generation_id"],
        )
        _validate_exact_quality_checks(report, self.quality_binding_type)
        manifest["quality_report_checksum_sha256"] = checksum
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name=self.family
        )
        ModelContractLoader.validate(self.family, manifest)
        partition = self._partition_path(manifest)
        if partition.exists():
            raise ContractError(f"paper {self.family} partition already exists: {partition}")
        self._publish_review(report, checksum)
        self._publish_json(manifest)
        return partition

    def read(self, generation_id: str) -> dict[str, Any]:
        manifest = super().read(generation_id)
        _validate_bound_quality_report(self.root, manifest, self.quality_binding_type)
        return manifest


class OrderPlanStore(_ImmutablePaperManifestStore):
    def __init__(self, root: Path | str) -> None:
        super().__init__(root, family="order_plan", directory="order-plans")

    def _partition_path(self, manifest: dict[str, Any]) -> Path:
        return (
            self.directory / manifest["execution_id"] / manifest["execution_date"]
            / f"generation={manifest['generation_id']}"
        )

    def publish(
        self,
        manifest: dict[str, Any],
        frame: Any,
        *,
        quality_decision: dict[str, Any],
        risk_decision: dict[str, Any],
    ) -> Path:
        self._require_publish_version(manifest)
        _require_paper_runtime()
        config_store = self._config_store()
        config = config_store.read(manifest["execution_config_generation_id"])
        _validate_executable_risk_decision(risk_decision, config)
        expected_risk_binding = config["risk_decision_binding"]
        if manifest["risk_decision_binding"] != expected_risk_binding:
            raise ContractError("order plan risk decision binding mismatch")
        artifact, payload_checksum = self._serialize(frame)
        manifest["data_checksum_sha256"] = payload_checksum
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name=self.family
        )
        quality_decision = resolve_subject_quality_decision(
            quality_decision, subject_generation_id=manifest["generation_id"], subject_content_sha256=manifest["generation_id"]
        )
        report, report_checksum = bind_reviewed_quality_decision(
            quality_decision,
            binding_type=self.quality_binding_type,
            subject_generation_id=manifest["generation_id"],
            subject_content_sha256=manifest["generation_id"],
        )
        _validate_exact_quality_checks(report, self.quality_binding_type)
        manifest["quality_report_checksum_sha256"] = report_checksum
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name=self.family
        )
        ModelContractLoader.validate(self.family, manifest)
        partition = self._partition_path(manifest)
        if partition.exists():
            raise ContractError(f"paper {self.family} partition already exists: {partition}")
        self._publish_review(report, report_checksum)
        staging = partition.parent / f".staging_{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            artifact, checksum = self._serialize(frame)
            if checksum != payload_checksum:
                raise ContractError("order plan serialization checksum changed")
            (staging / manifest["data_file"]).write_bytes(artifact)
            self._atomic_write_json(staging / "manifest.json", manifest)
            fsync_tree(staging)
            os.replace(staging, partition)
            fsync_dir(partition.parent)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return partition

    def read(self, generation_id: str) -> tuple[dict[str, Any], Any]:
        partition, manifest = self._read_manifest(generation_id)
        _validate_bound_quality_report(self.root, manifest, self.quality_binding_type)
        data_path = partition / manifest["data_file"]
        self._safe_resolve(data_path)
        artifact = data_path.read_bytes()
        if file_sha256_bytes(artifact) != manifest["data_checksum_sha256"]:
            raise ContractError("order plan payload checksum mismatch")
        return manifest, parquet.read_table(io.BytesIO(artifact)).to_pandas()

    @staticmethod
    def _serialize(frame: Any) -> tuple[bytes, str]:
        ordered = frame.sort_values(["plan_sequence"], kind="mergesort").reset_index(drop=True)
        table = pa.Table.from_pandas(ordered, preserve_index=False)
        sink = pa.BufferOutputStream()
        parquet.write_table(table, sink, compression="snappy")
        artifact = sink.getvalue().to_pybytes()
        return artifact, file_sha256_bytes(artifact)

    def _config_store(self) -> ExecutionConfigStore:
        return ExecutionConfigStore(self.root)


class ExecutionResultStore(_ImmutablePaperManifestStore):
    def __init__(self, root: Path | str) -> None:
        super().__init__(root, family="execution_result", directory="execution-results")

    def _partition_path(self, manifest: dict[str, Any]) -> Path:
        return (
            self.directory / manifest["execution_id"] / manifest["execution_date"]
            / f"generation={manifest['generation_id']}"
        )

    def publish(
        self,
        manifest: dict[str, Any],
        frame: Any,
        *,
        quality_decision: dict[str, Any],
    ) -> Path:
        self._require_publish_version(manifest)
        _require_paper_runtime()
        plan_store = self._plan_store()
        plan_manifest, _plan_frame = plan_store.read(manifest["order_plan_generation_id"])
        for field in ("execution_id", "state_mode", "decision_date", "execution_date"):
            if plan_manifest[field] != manifest[field]:
                raise ContractError("execution result does not bind the published order plan config")
        for field in ("target_weights_binding", "input_state_binding", "risk_decision_binding"):
            if plan_manifest[field] != manifest[field]:
                raise ContractError(f"execution result does not bind the published order plan {field}")
        artifact, payload_checksum = self._serialize(frame)
        manifest["data_checksum_sha256"] = payload_checksum
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name=self.family
        )
        quality_decision = resolve_subject_quality_decision(
            quality_decision, subject_generation_id=manifest["generation_id"], subject_content_sha256=manifest["generation_id"]
        )
        report, report_checksum = bind_reviewed_quality_decision(
            quality_decision,
            binding_type=self.quality_binding_type,
            subject_generation_id=manifest["generation_id"],
            subject_content_sha256=manifest["generation_id"],
        )
        _validate_exact_quality_checks(report, self.quality_binding_type)
        manifest["quality_report_checksum_sha256"] = report_checksum
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name=self.family
        )
        ModelContractLoader.validate(self.family, manifest)
        partition = self._partition_path(manifest)
        if partition.exists():
            raise ContractError(f"paper {self.family} partition already exists: {partition}")
        self._publish_review(report, report_checksum)
        staging = partition.parent / f".staging_{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            serialized, checksum = self._serialize(frame)
            if checksum != payload_checksum:
                raise ContractError("execution result serialization checksum changed")
            (staging / manifest["data_file"]).write_bytes(serialized)
            self._atomic_write_json(staging / "manifest.json", manifest)
            fsync_tree(staging)
            os.replace(staging, partition)
            fsync_dir(partition.parent)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return partition

    def read(self, generation_id: str) -> tuple[dict[str, Any], Any]:
        partition, manifest = self._read_manifest(generation_id)
        _validate_bound_quality_report(self.root, manifest, self.quality_binding_type)
        data_path = partition / manifest["data_file"]
        self._safe_resolve(data_path)
        artifact = data_path.read_bytes()
        if file_sha256_bytes(artifact) != manifest["data_checksum_sha256"]:
            raise ContractError("execution result payload checksum mismatch")
        frame = parquet.read_table(io.BytesIO(artifact)).to_pandas()
        if len(frame) != int(manifest["row_count"]):
            raise ContractError("execution result row count mismatch")
        if set(frame.columns) != set(manifest["columns"]):
            raise ContractError("execution result column mismatch")
        for key, value in manifest["dtypes"].items():
            if str(frame[key].dtype) != value:
                raise ContractError(f"execution result dtype mismatch for {key}")
        if frame["plan_sequence"].duplicated().any():
            raise ContractError("execution result key is not unique")
        return manifest, frame

    @staticmethod
    def _serialize(frame: Any) -> tuple[bytes, str]:
        ordered = frame.sort_values(["plan_sequence"], kind="mergesort").reset_index(drop=True)
        table = pa.Table.from_pandas(ordered, preserve_index=False)
        sink = pa.BufferOutputStream()
        parquet.write_table(table, sink, compression="snappy")
        artifact = sink.getvalue().to_pybytes()
        return artifact, file_sha256_bytes(artifact)

    def _plan_store(self) -> OrderPlanStore:
        return OrderPlanStore(self.root)


class PaperPortfolioStateStore(_ImmutablePaperManifestStore):
    """Publish and read immutable next paper portfolio state partitions."""

    def __init__(self, root: Path | str) -> None:
        super().__init__(root, family="paper_portfolio_state", directory="paper-states")

    def _partition_path(self, manifest: dict[str, Any]) -> Path:
        return (
            self.directory / manifest["execution_id"] / manifest["state_date"]
            / f"generation={manifest['generation_id']}"
        )

    def publish(
        self,
        manifest: dict[str, Any],
        frame: Any,
        *,
        quality_decision: dict[str, Any],
    ) -> Path:
        self._require_publish_version(manifest)
        _require_paper_runtime()
        result_manifest, _result_frame = self._result_store().read(
            manifest["execution_result_binding"]["generation_id"]
        )
        if manifest["risk_decision_binding"] != result_manifest["risk_decision_binding"]:
            raise ContractError("paper state does not bind the execution result risk decision")
        if result_manifest["execution_id"] != manifest["execution_id"]:
            raise ContractError("paper state result execution id mismatch")
        artifact, payload_checksum = self._serialize(frame)
        manifest["data_checksum_sha256"] = payload_checksum
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name=self.family
        )
        quality_decision = resolve_subject_quality_decision(
            quality_decision, subject_generation_id=manifest["generation_id"], subject_content_sha256=manifest["generation_id"]
        )
        report, report_checksum = bind_reviewed_quality_decision(
            quality_decision,
            binding_type=self.quality_binding_type,
            subject_generation_id=manifest["generation_id"],
            subject_content_sha256=manifest["generation_id"],
        )
        _validate_exact_quality_checks(report, self.quality_binding_type)
        manifest["quality_report_checksum_sha256"] = report_checksum
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name=self.family
        )
        ModelContractLoader.validate(self.family, manifest)
        partition = self._partition_path(manifest)
        if partition.exists():
            raise ContractError(f"paper {self.family} partition already exists: {partition}")
        self._publish_review(report, report_checksum)
        staging = partition.parent / f".staging_{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            serialized, checksum = self._serialize(frame)
            if checksum != payload_checksum:
                raise ContractError("paper state serialization checksum changed")
            (staging / manifest["data_file"]).write_bytes(serialized)
            self._atomic_write_json(staging / "manifest.json", manifest)
            fsync_tree(staging)
            os.replace(staging, partition)
            fsync_dir(partition.parent)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return partition

    def read(self, generation_id: str) -> tuple[dict[str, Any], Any]:
        partition, manifest = self._read_manifest(generation_id)
        _validate_bound_quality_report(self.root, manifest, self.quality_binding_type)
        data_path = partition / manifest["data_file"]
        self._safe_resolve(data_path)
        artifact = data_path.read_bytes()
        if file_sha256_bytes(artifact) != manifest["data_checksum_sha256"]:
            raise ContractError("paper state payload checksum mismatch")
        frame = parquet.read_table(io.BytesIO(artifact)).to_pandas()
        if len(frame) != int(manifest["row_count"]):
            raise ContractError("paper state row count mismatch")
        if set(frame.columns) != set(manifest["columns"]):
            raise ContractError("paper state column mismatch")
        for key, value in manifest["dtypes"].items():
            if str(frame[key].dtype) != value:
                raise ContractError(f"paper state dtype mismatch for {key}")
        if frame["instrument"].duplicated().any():
            raise ContractError("paper state key is not unique")
        if frame["instrument"].tolist() != sorted(frame["instrument"].tolist()):
            raise ContractError("paper state payload ordering mismatch")
        if not frame["sellable_quantity"].eq(frame["quantity"] - frame["buy_locked_quantity"]).all():
            raise ContractError("paper state sellable quantity does not reconcile")
        return manifest, frame

    @staticmethod
    def _serialize(frame: Any) -> tuple[bytes, str]:
        ordered = frame.sort_values("instrument", kind="mergesort").reset_index(drop=True)
        table = pa.Table.from_pandas(ordered, preserve_index=False)
        sink = pa.BufferOutputStream()
        parquet.write_table(table, sink, compression="snappy")
        artifact = sink.getvalue().to_pybytes()
        return artifact, file_sha256_bytes(artifact)

    def _result_store(self) -> ExecutionResultStore:
        return ExecutionResultStore(self.root)


class _PaperV2ActionStore:
    """Re-read owning action, fact, and market datasets for v2 paper manifests."""

    action_root: Path
    market_root: Path

    def _state_store(self):
        return PaperPortfolioStateV2Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
        )

    def _market_partitions(self, manifest: dict[str, Any], trading_dates: list[str]) -> None:
        from .market_dataset_publisher import MarketDatasetPublisher
        from .market_source import PublishedPaperMarketData, _BARS_COLUMNS

        publisher = MarketDatasetPublisher(self.market_root)
        bounds = (trading_dates[0], trading_dates[-1])
        market = PublishedPaperMarketData(
            publisher, window_start=date.fromisoformat(bounds[0]),
            window_end=date.fromisoformat(bounds[1]),
        )
        if [day.isoformat() for day in market.sessions()] != trading_dates:
            raise ContractError("v2 paper market calendar differs from action calendar")
        calendar = market.calendar_binding(date.fromisoformat(manifest["execution_date"]))
        if (manifest["calendar_binding"]["generation_id"] != calendar["generation_id"]
                or manifest["calendar_binding"]["manifest_digest_sha256"]
                != calendar["manifest_digest_sha256"]):
            raise ContractError("v2 paper calendar binding differs from owning market partition")
        suspension, suspended_frame = publisher.read_partition_frame(
            "suspension_snapshot_v1", date.fromisoformat(manifest["execution_date"]),
            required_columns={"instrument"},
        )
        if (manifest["suspension_binding"]["generation_id"] != suspension["generation_id"]
                or manifest["suspension_binding"]["manifest_digest_sha256"]
                != suspension["manifest_digest_sha256"]):
            raise ContractError("v2 paper suspension binding differs from owning market partition")
        if suspended_frame["instrument"].astype(str).duplicated().any():
            raise ContractError("v2 paper suspension partition has duplicate instruments")
        for field, day in (
            ("market_data_binding", manifest["decision_date"]),
            ("execution_market_binding", manifest["execution_date"]),
        ):
            binding = manifest[field]
            if (set(binding["required_columns"]) != _BARS_COLUMNS
                    or len(binding["required_columns"]) != len(_BARS_COLUMNS)):
                raise ContractError(f"v2 paper {field} requires the complete paper bar columns")
            partition, frame = publisher.read_partition_frame(
                "bars_daily_v2", date.fromisoformat(day),
                required_columns={"instrument", *_BARS_COLUMNS},
            )
            if (partition["generation_id"] != binding["generation_id"]
                    or partition["manifest_digest_sha256"] != binding["manifest_digest_sha256"]):
                raise ContractError(f"v2 paper {field} differs from owning market partition")
            if (partition["window_start"] > bounds[0]
                    or partition["window_end"] < bounds[1]):
                raise ContractError(f"v2 paper {field} does not cover the action calendar")
            if frame["instrument"].astype(str).duplicated().any():
                raise ContractError(f"v2 paper {field} has duplicate instruments")
            if "date" in frame.columns and not frame["date"].astype(str).eq(day).all():
                raise ContractError(f"v2 paper {field} payload date mismatch")

    def _action_book(self, manifest: dict[str, Any], *, snapshot: dict[str, Any] | None = None):
        from ..backtest.execution_facts import ExecutionFactsStore, facts_binding
        from ..execution.corporate_action_book import PaperCorporateActionBook
        from ..research_chain.owning_contracts import BacktestMarketDatasetStore

        action = manifest["corporate_action_binding"]
        calendar = manifest["action_calendar_binding"]
        store = BacktestMarketDatasetStore(self.action_root)
        action_manifest = store.read_manifest_by(
            action["dataset_generation_id"], dataset_type="corporate_action_events"
        )
        calendar_manifest = store.read_manifest_by(
            calendar["dataset_generation_id"], dataset_type="calendar"
        )
        bounds = (action_manifest["window_start"], action_manifest["window_end"])
        if bounds != (calendar_manifest["window_start"], calendar_manifest["window_end"]):
            raise ContractError("v2 paper action panel and calendar windows differ")
        book = PaperCorporateActionBook.from_bound_panels(
            self.action_root,
            action_generation_id=action["dataset_generation_id"],
            action_checksum_sha256=action["data_checksum_sha256"],
            calendar_generation_id=calendar["dataset_generation_id"],
            calendar_checksum_sha256=calendar["data_checksum_sha256"],
            start_date=bounds[0], end_date=bounds[1], snapshot=snapshot,
            tax_review_path=getattr(self, "tax_review_path", None),
        )
        if manifest.get("contract_version") in {3, 4} and book.tax_review_binding != manifest[
            "dividend_tax_review_binding"
        ]:
            raise ContractError("v3 paper tax review differs from owning issuer document")
        if manifest.get("execution_date", manifest.get("state_date")) not in book.trading_dates:
            raise ContractError("v2 paper execution date lies outside the bound action calendar")
        if manifest.get("decision_date") is not None and manifest["decision_date"] not in book.trading_dates:
            raise ContractError("v2 paper decision date lies outside the bound action calendar")
        bound_facts = manifest["execution_facts_binding"]
        facts_manifest, facts = ExecutionFactsStore(self.action_root).read(
            bound_facts["generation_id"]
        )
        if facts_binding(facts_manifest) != bound_facts:
            raise ContractError("v2 paper execution facts binding mismatch")
        if (facts_manifest["window_start"] > bounds[0]
                or facts_manifest["window_end"] < bounds[1]):
            raise ContractError("v2 paper execution facts do not cover the action calendar")
        if not set(book.trading_dates).issubset(facts["date"].unique().tolist()):
            raise ContractError("v2 paper execution facts omit governed sessions")
        return book

    def _settled_opening(self, config: dict[str, Any], source_book: Any):
        """Rebuild the execution-day opening from the decision close or prior state."""
        from .corporate_action_book import PaperCorporateActionBook

        decision_day = config["decision_date"]
        execution_day = config["execution_date"]
        dates = source_book.trading_dates
        if (decision_day not in dates or execution_day not in dates
                or dates.index(execution_day) != dates.index(decision_day) + 1):
            raise ContractError("v2 paper transition must advance one governed session")
        previous = config["input_state_binding"]
        if previous is None:
            if config["state_mode"] != "initial" or decision_day != dates[0]:
                raise ContractError("v2 paper initial transition requires the first governed session")
            base_holdings = config["initial_state"]["holdings"]
            base_cash = config["initial_state"]["cash"]
            prior_snapshot = None
        else:
            if config["state_mode"] != "continuation":
                raise ContractError("v2 paper continuation transition requires a prior state")
            prior_store = self._state_store()
            # The caller has already read the complete config ancestry. The
            # base reader checks the signed predecessor payload without
            # recursively traversing that ancestry a second time.
            prior_manifest, prior_frame = PaperPortfolioStateStore.read(
                prior_store, previous["generation_id"]
            )
            if (prior_manifest["manifest_digest_sha256"] != previous["manifest_digest_sha256"]
                    or prior_manifest["state_date"] != decision_day):
                raise ContractError("v2 paper predecessor differs from the decision state")
            base_holdings = prior_frame.to_dict(orient="records")
            base_cash = prior_manifest["cash"]
            prior_snapshot = prior_manifest["action_book_snapshot"]
        book = PaperCorporateActionBook(
            source_book.schedule, dates,
            panel_generation_id=source_book.panel_generation_id,
            panel_checksum_sha256=source_book.panel_checksum_sha256,
            snapshot=prior_snapshot,
            tax_review=source_book.tax_review,
        )
        if prior_snapshot is None:
            book.open_session(decision_day)
            book.close_session(
                decision_day,
                {str(item["instrument"]): int(item["quantity"]) for item in base_holdings},
            )
        opening = book.open_portfolio_session(execution_day, base_holdings, base_cash)
        opening["prior_state_manifest"] = prior_manifest if previous is not None else None
        opening["prior_holdings"] = base_holdings
        return book, opening

    @staticmethod
    def _match_action_lineage(manifest: dict[str, Any], parent: dict[str, Any]) -> None:
        fields = ["corporate_action_binding", "action_calendar_binding",
                  "execution_facts_binding", "corporate_action_model"]
        if manifest["contract_version"] in {3, 4}:
            fields.extend(("dividend_tax_review_binding", "dividend_tax_account_model"))
        for field in fields:
            if manifest[field] != parent[field]:
                raise ContractError(f"v2 paper {field} differs from published parent")

    @staticmethod
    def _match_parent_fields(manifest: dict[str, Any], parent: dict[str, Any],
                             fields: tuple[str, ...]) -> None:
        for field in fields:
            if manifest[field] != parent[field]:
                raise ContractError(f"v2 paper {field} differs from published parent")

    def _validate_frame_metadata(self, manifest: dict[str, Any], frame: Any,
                                 *, key: str) -> None:
        if len(frame) != manifest["row_count"] or list(frame.columns) != manifest["columns"]:
            raise ContractError("v2 paper payload shape mismatch")
        if frame[key].duplicated().any():
            raise ContractError(f"v2 paper {key} is not unique")
        for field, expected in manifest["dtypes"].items():
            if str(frame[field].dtype) != expected:
                raise ContractError(f"v2 paper payload dtype mismatch for {field}")
        try:
            numeric = frame.select_dtypes(include="number").to_numpy(dtype=float)
        except (TypeError, ValueError) as exc:
            raise ContractError("v2 paper payload has invalid numeric values") from exc
        if not np.isfinite(numeric).all():
            raise ContractError("v2 paper payload has non-finite numeric values")
        if self.family == "order_plan":
            fingerprint = sha256_json(
                frame.sort_values("plan_sequence", kind="mergesort").to_dict(orient="records")
            )
        elif self.family == "execution_result":
            from .engine import PaperExecutionEngine

            fingerprint = sha256_json(PaperExecutionEngine()._canonical_records(frame))
        else:
            fingerprint = sha256_json(
                frame.sort_values("instrument", kind="mergesort").to_dict(orient="records")
            )
        if fingerprint != manifest["logical_fingerprint"]:
            raise ContractError("v2 paper payload logical fingerprint mismatch")


class _PaperV3TaxStore(_PaperV2ActionStore):
    """Replay issuer-reviewed cash and FIFO tax alongside the paper action book."""

    tax_review_path: Path

    def _state_store(self):
        return PaperPortfolioStateV3Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
            tax_review_path=self.tax_review_path,
        )

    def _settled_opening(self, config: dict[str, Any], source_book: Any):
        from .corporate_action_book import PaperCorporateActionBook
        from .paper_tax_book import PaperDomesticIndividualTaxBook

        decision_day, execution_day = config["decision_date"], config["execution_date"]
        dates = source_book.trading_dates
        if (decision_day not in dates or execution_day not in dates
                or dates.index(execution_day) != dates.index(decision_day) + 1):
            raise ContractError("v3 paper transition must advance one governed session")
        previous = config["input_state_binding"]
        prior_action = prior_tax = None
        if previous is None:
            if config["state_mode"] != "initial" or decision_day != dates[0]:
                raise ContractError("v3 initial paper decision must start the action calendar")
            base_holdings = config["initial_state"]["holdings"]
            base_cash = config["initial_state"]["cash"]
            if base_holdings:
                raise ContractError("v3 paper initial holdings lack reviewed acquisition lots")
        else:
            if config["state_mode"] != "continuation":
                raise ContractError("v3 paper continuation requires a prior state")
            prior_store = self._state_store()
            prior_manifest, prior_frame = PaperPortfolioStateStore.read(
                prior_store, previous["generation_id"]
            )
            if (prior_manifest["manifest_digest_sha256"] != previous["manifest_digest_sha256"]
                    or prior_manifest["state_date"] != decision_day):
                raise ContractError("v3 paper predecessor differs from the decision state")
            base_holdings = prior_frame.to_dict(orient="records")
            base_cash = prior_manifest["cash"]
            prior_action = prior_manifest["action_book_snapshot"]
            prior_tax = prior_manifest["dividend_tax_book_snapshot"]
        book = PaperCorporateActionBook(
            source_book.schedule, dates,
            panel_generation_id=source_book.panel_generation_id,
            panel_checksum_sha256=source_book.panel_checksum_sha256,
            snapshot=prior_action, tax_review=source_book.tax_review,
        )
        tax_book = PaperDomesticIndividualTaxBook(book, snapshot=prior_tax)
        if previous is None:
            book.open_session(decision_day)
            tax_book.open_session(decision_day, prior_holdings={}, cash_cny=base_cash)
            book.close_session(decision_day, {})
            tax_book.close_session(decision_day, closing_holdings={})
        prior_quantities = {
            str(row["instrument"]): int(row["quantity"]) for row in base_holdings
        }
        opened = book.open_portfolio_session(execution_day, base_holdings, base_cash)
        tax_open = tax_book.open_session(
            execution_day, prior_holdings=prior_quantities,
            cash_cny=opened["available_cash_cny"],
        )
        opened["available_cash_cny"] = tax_open["cash_after_tax_debit_cny"]
        opened["tax_book"] = tax_book
        opened["tax_open"] = tax_open
        opened["prior_holdings"] = base_holdings
        return book, opened


class ExecutionConfigV2Store(_PaperV2ActionStore, ExecutionConfigStore):
    """Own reviewed v2 paper config partitions with a complete action calendar."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="execution_config", directory="execution-configs-v2",
            contract_version=2,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)

    def publish(self, manifest: dict[str, Any], *, quality_decision: dict[str, Any],
                risk_decision: dict[str, Any],
                config_publication: "ConfigPublicationBinding") -> Path:
        self._require_publish_version(manifest)
        ModelContractLoader.validate(self.family, manifest)
        book = self._action_book(manifest)
        self._market_partitions(manifest, book.trading_dates)
        if manifest["state_mode"] == "continuation":
            previous = manifest["input_state_binding"]
            state, _ = self._state_store().read(previous["generation_id"])
            if (state["manifest_digest_sha256"] != previous["manifest_digest_sha256"]
                    or state["state_date"] != previous["as_of_date"]):
                raise ContractError("v2 paper config input state binding mismatch")
            self._match_action_lineage(manifest, state)
        return super().publish(
            manifest, quality_decision=quality_decision, risk_decision=risk_decision,
            config_publication=config_publication,
        )

    def read(self, generation_id: str) -> dict[str, Any]:
        manifest = super().read(generation_id)
        book = self._action_book(manifest)
        self._market_partitions(manifest, book.trading_dates)
        if manifest["state_mode"] == "continuation":
            previous = manifest["input_state_binding"]
            state, _ = self._state_store().read(previous["generation_id"])
            if (state["manifest_digest_sha256"] != previous["manifest_digest_sha256"]
                    or state["state_date"] != previous["as_of_date"]):
                raise ContractError("v2 paper config input state binding mismatch")
            self._match_action_lineage(manifest, state)
        return manifest


class OrderPlanV2Store(_PaperV2ActionStore, OrderPlanStore):
    """Own reviewed v2 order plans, including the published action lineage."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="order_plan", directory="order-plans-v2",
            contract_version=2,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)

    def _config_store(self) -> ExecutionConfigV2Store:
        return ExecutionConfigV2Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
        )

    def _validate_config_lineage(self, manifest: dict[str, Any],
                                 config: dict[str, Any]) -> None:
        self._match_action_lineage(manifest, config)
        self._match_parent_fields(
            manifest, config,
            ("execution_id", "state_mode", "decision_date", "execution_date",
             "target_weights_binding", "input_state_binding", "calendar_binding",
             "suspension_binding", "risk_decision_binding", "run_id", "created_at"),
        )
        expected_market = {
            "family": config["market_data_binding"]["dataset_family"],
            "generation_id": config["market_data_binding"]["generation_id"],
            "manifest_digest_sha256": config["market_data_binding"]["manifest_digest_sha256"],
        }
        if manifest["market_data_binding"] != expected_market:
            raise ContractError("v2 paper market data binding differs from config")
        expected_execution_market = {
            "family": config["execution_market_binding"]["dataset_family"],
            "generation_id": config["execution_market_binding"]["generation_id"],
            "manifest_digest_sha256": config["execution_market_binding"]["manifest_digest_sha256"],
        }
        if manifest["execution_market_binding"] != expected_execution_market:
            raise ContractError("v2 paper execution market binding differs from config")
        expected_provenance = (
            config["initial_state"]["provenance_sha256"]
            if config["state_mode"] == "initial" else None
        )
        if manifest["initial_state_provenance_sha256"] != expected_provenance:
            raise ContractError("v2 paper initial state provenance differs from config")

    def publish(self, manifest: dict[str, Any], frame: Any, *,
                quality_decision: dict[str, Any], risk_decision: dict[str, Any]) -> Path:
        self._require_publish_version(manifest)
        ModelContractLoader.validate(self.family, manifest)
        parent = self._config_store().read(manifest["execution_config_generation_id"])
        self._validate_config_lineage(manifest, parent)
        self._validate_frame_metadata(manifest, frame, key="plan_sequence")
        self._action_book(manifest)
        return super().publish(
            manifest, frame, quality_decision=quality_decision, risk_decision=risk_decision,
        )

    def read(self, generation_id: str) -> tuple[dict[str, Any], Any]:
        manifest, frame = super().read(generation_id)
        parent = self._config_store().read(manifest["execution_config_generation_id"])
        self._validate_config_lineage(manifest, parent)
        self._validate_frame_metadata(manifest, frame, key="plan_sequence")
        return manifest, frame


class ExecutionResultV2Store(_PaperV2ActionStore, ExecutionResultStore):
    """Own reviewed v2 fills bound to an exact v2 order plan."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="execution_result", directory="execution-results-v2",
            contract_version=2,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)

    def _plan_store(self) -> OrderPlanV2Store:
        return OrderPlanV2Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
        )

    @staticmethod
    def _validate_result_accounting(manifest: dict[str, Any], frame: Any,
                                    plan_frame: Any) -> None:
        from .state import PaperPortfolioStateBuilder

        PaperPortfolioStateBuilder._validate_result_payload(manifest, frame, plan_frame)
        PaperPortfolioStateBuilder._validate_plan_mapping(plan_frame, frame)
        PaperPortfolioStateBuilder._validate_reconciliation(plan_frame, frame, manifest)
        if not math.isclose(
            manifest["opening_cash"] + manifest["aggregate_reconciliation"]["net_cash_movement"],
            manifest["closing_cash"], rel_tol=0.0, abs_tol=1e-6,
        ):
            raise ContractError("v2 paper result closing cash does not reconcile")
        for field in ("decision_date", "execution_date"):
            if not frame[field].dt.strftime("%Y-%m-%d").eq(manifest[field]).all():
                raise ContractError(f"v2 paper result {field} payload mismatch")

    def _validate_bound_market_replay(self, manifest: dict[str, Any], frame: Any,
                                      plan: dict[str, Any], plan_frame: Any) -> None:
        """Reject a self-consistent fill that the bound execution inputs cannot produce."""
        from .engine import PaperExecutionEngine
        from .market_dataset_publisher import MarketDatasetPublisher

        plan_store = self._plan_store()
        _, config = plan_store._config_store()._read_manifest(
            plan["execution_config_generation_id"]
        )
        publisher = MarketDatasetPublisher(self.market_root)
        day = date.fromisoformat(manifest["execution_date"])
        bars_manifest, bars = publisher.read_partition_frame(
            "bars_daily_v2", day,
            required_columns={"instrument", *PaperExecutionEngine.REQUIRED_MARKET_COLUMNS},
        )
        expected_bar_binding = manifest["execution_market_binding"]
        if (bars_manifest["generation_id"] != expected_bar_binding["generation_id"]
                or bars_manifest["manifest_digest_sha256"]
                != expected_bar_binding["manifest_digest_sha256"]):
            raise ContractError("v2 paper result execution bars differ from its binding")
        suspension_manifest, suspension = publisher.read_partition_frame(
            "suspension_snapshot_v1", day, required_columns={"instrument"},
        )
        expected_suspension_binding = manifest["suspension_binding"]
        if (suspension_manifest["generation_id"]
                != expected_suspension_binding["generation_id"]
                or suspension_manifest["manifest_digest_sha256"]
                != expected_suspension_binding["manifest_digest_sha256"]):
            raise ContractError("v2 paper result suspension differs from its binding")
        if (bars["instrument"].astype(str).duplicated().any()
                or suspension["instrument"].astype(str).duplicated().any()):
            raise ContractError("v2 paper result market inputs have duplicate instruments")
        book = self._action_book(manifest)
        rights_excluded = set(book.schedule["excluded_instruments"])
        _, opening = self._settled_opening(config, book)
        if not math.isclose(
            opening["available_cash_cny"], manifest["opening_cash"],
            rel_tol=0.0, abs_tol=1e-6,
        ):
            raise ContractError("v2 paper result opening cash differs from action settlement")
        market = {
            str(row["instrument"]): row for row in bars.to_dict(orient="records")
        }
        suspended = set(suspension["instrument"].astype(str))
        engine = PaperExecutionEngine()
        replayed = engine._execute_orders(
            config, plan_frame, market, suspended, rights_excluded,
            float(manifest["opening_cash"]),
        )
        replayed_frame = pd.DataFrame(
            replayed, columns=engine.COLUMNS,
        ).astype(engine.DTYPES)
        if engine._canonical_records(replayed_frame) != engine._canonical_records(frame):
            raise ContractError("v2 paper fills differ from bound market replay")

    def publish(self, manifest: dict[str, Any], frame: Any, *,
                quality_decision: dict[str, Any]) -> Path:
        self._require_publish_version(manifest)
        ModelContractLoader.validate(self.family, manifest)
        plan, plan_frame = self._plan_store().read(manifest["order_plan_generation_id"])
        self._match_action_lineage(manifest, plan)
        self._match_parent_fields(
            manifest, plan,
            ("execution_id", "state_mode", "decision_date", "execution_date",
             "target_weights_binding", "input_state_binding", "calendar_binding",
             "suspension_binding", "risk_decision_binding", "market_data_binding",
             "execution_market_binding", "initial_state_provenance_sha256"),
        )
        self._validate_frame_metadata(manifest, frame, key="plan_sequence")
        self._validate_result_accounting(manifest, frame, plan_frame)
        self._validate_bound_market_replay(manifest, frame, plan, plan_frame)
        return super().publish(manifest, frame, quality_decision=quality_decision)

    def read(self, generation_id: str) -> tuple[dict[str, Any], Any]:
        manifest, frame = super().read(generation_id)
        plan, plan_frame = self._plan_store().read(manifest["order_plan_generation_id"])
        self._match_action_lineage(manifest, plan)
        self._match_parent_fields(
            manifest, plan,
            ("execution_id", "state_mode", "decision_date", "execution_date",
             "target_weights_binding", "input_state_binding", "calendar_binding",
             "suspension_binding", "risk_decision_binding", "market_data_binding",
             "execution_market_binding", "initial_state_provenance_sha256"),
        )
        self._validate_result_accounting(manifest, frame, plan_frame)
        self._validate_bound_market_replay(manifest, frame, plan, plan_frame)
        return manifest, frame


class PaperPortfolioStateV2Store(_PaperV2ActionStore, PaperPortfolioStateStore):
    """Read back claims against the event schedule before publishing v2 state."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="paper_portfolio_state", directory="paper-states-v2",
            contract_version=2,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)

    def _result_store(self) -> ExecutionResultV2Store:
        return ExecutionResultV2Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
        )

    def _plan_store(self) -> OrderPlanV2Store:
        return OrderPlanV2Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
        )

    def _validate_state_actions(self, manifest: dict[str, Any]):
        book = self._action_book(manifest, snapshot=manifest["action_book_snapshot"])
        if book.snapshot() != manifest["action_book_snapshot"]:
            raise ContractError("v2 paper action book snapshot changed on readback")
        if book.expected_closed_ledger() != manifest["corporate_action_ledger"]:
            raise ContractError("v2 paper action ledger does not match the complete session schedule")
        return book

    def _validate_state_accounting(self, manifest: dict[str, Any], frame: Any,
                                   book: Any) -> None:
        self._validate_frame_metadata(manifest, frame, key="instrument")
        for row in frame.itertuples(index=False):
            if (int(row.quantity) <= 0 or int(row.buy_locked_quantity) < 0
                    or int(row.sellable_quantity) != int(row.quantity) - int(row.buy_locked_quantity)
                    or not math.isfinite(float(row.average_cost)) or float(row.average_cost) < 0
                    or not math.isfinite(float(row.market_value)) or float(row.market_value) <= 0):
                raise ContractError("v2 paper state contains an invalid holding")
        if not math.isclose(
            float(frame["market_value"].sum()), manifest["holdings_value_cny"],
            rel_tol=0.0, abs_tol=1e-6,
        ):
            raise ContractError("v2 paper state holdings value does not reconcile")
        if frame["instrument"].tolist() != sorted(frame["instrument"].tolist()):
            raise ContractError("v2 paper state holdings order mismatch")
        prices = manifest["valuation_prices"]
        names = [item["instrument"] for item in prices]
        if names != sorted(set(names)):
            raise ContractError("v2 paper valuation prices must be sorted and unique")
        price_by_name = {item["instrument"]: float(item["price"]) for item in prices}
        claim_names = {
            book.events[event_id]["instrument"]
            for event_id in book.stock_receivables
        }
        if set(names) != set(frame["instrument"].tolist()) | claim_names:
            raise ContractError("v2 paper valuation prices omit or add an instrument")
        for row in frame.itertuples(index=False):
            expected = int(row.quantity) * price_by_name[str(row.instrument)]
            if not math.isclose(float(row.market_value), expected,
                                rel_tol=0.0, abs_tol=1e-6):
                raise ContractError("v2 paper holding value differs from valuation price")
        claim_value = sum(
            shares * price_by_name[book.events[event_id]["instrument"]]
            for event_id, shares in book.stock_receivables.items()
        )
        if not math.isclose(claim_value, manifest["stock_receivable_value_cny"],
                            rel_tol=0.0, abs_tol=1e-6):
            raise ContractError("v2 paper stock claim value differs from valuation prices")

    def _validate_source_valuation(self, manifest: dict[str, Any], frame: Any,
                                   book: Any) -> None:
        from ..backtest.execution_facts import ExecutionFactsStore, facts_binding
        from .market_dataset_publisher import MarketDatasetPublisher
        from .v4_valuation import value_paper_v4_close

        day = manifest["state_date"]
        partition, bars = MarketDatasetPublisher(self.market_root).read_partition_frame(
            "bars_daily_v2", date.fromisoformat(day), required_columns={"instrument", "close"},
        )
        binding = manifest["execution_market_binding"]
        if (partition["generation_id"] != binding["generation_id"]
                or partition["manifest_digest_sha256"] != binding["manifest_digest_sha256"]):
            raise ContractError("v2 paper state execution market binding mismatch")
        _, fact_frame = ExecutionFactsStore(self.action_root).read(
            manifest["execution_facts_binding"]["generation_id"]
        )
        facts = {
            str(row["instrument"]): row
            for row in fact_frame.loc[fact_frame["date"] == day].to_dict(orient="records")
        }
        market = {
            str(row["instrument"]): row for row in bars.to_dict(orient="records")
        }
        previous_prices: dict[str, float] = {}
        previous = manifest["previous_state_binding"]
        if previous is not None:
            _, prior_manifest = self._read_manifest(previous["generation_id"])
            if prior_manifest["manifest_digest_sha256"] != previous["manifest_digest_sha256"]:
                raise ContractError("v2 paper previous state digest mismatch")
            previous_prices = {
                item["instrument"]: float(item["price"])
                for item in prior_manifest["valuation_prices"]
            }
        valuation = value_paper_v4_close(
            day=day,
            holdings={str(row["instrument"]): row for row in frame.to_dict(orient="records")},
            book=book, market=market, facts=facts,
            previous_prices=previous_prices,
        )
        if valuation.price_rows() != manifest["valuation_prices"]:
            raise ContractError("v2 paper valuation prices differ from bound market and facts")
        if (not math.isclose(valuation.holdings_value_cny, manifest["holdings_value_cny"],
                             rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(valuation.stock_receivable_value_cny,
                                    manifest["stock_receivable_value_cny"],
                                    rel_tol=0.0, abs_tol=1e-6)):
            raise ContractError("v2 paper valuation totals differ from bound market and facts")

    @staticmethod
    def _validate_previous_state(manifest: dict[str, Any], result: dict[str, Any]) -> None:
        input_binding = result["input_state_binding"]
        previous = manifest["previous_state_binding"]
        expected = None if input_binding is None else {
            key: input_binding[key]
            for key in ("family", "generation_id", "manifest_digest_sha256")
        }
        if previous != expected:
            raise ContractError("v2 paper state previous state binding differs from result")
        # The result's plan/config read path has already verified the prior
        # state and its as-of date. Reading it again here would duplicate the
        # entire ancestor chain for every paper session.

    def _validate_state_transition(self, manifest: dict[str, Any], frame: Any,
                                   result: dict[str, Any], result_frame: Any,
                                   closed_book: Any) -> tuple[Any, dict[str, Any], dict[str, Any]]:
        """Rebuild the close from an independently verified opening state and fills."""
        from .engine import PaperExecutionEngine

        plan_store = self._plan_store()
        _, plan = plan_store._read_manifest(result["order_plan_generation_id"])
        config_store = plan_store._config_store()
        _, config = config_store._read_manifest(plan["execution_config_generation_id"])
        execution_day = result["execution_date"]
        book, opening = self._settled_opening(config, closed_book)
        if not math.isclose(
            opening["available_cash_cny"], result["opening_cash"],
            rel_tol=0.0, abs_tol=1e-6,
        ):
            raise ContractError("v2 paper result opening cash differs from action settlement")

        holdings = {
            str(item["instrument"]): item for item in opening["holdings"]
        }
        sellable = {
            name: int(item["sellable_quantity"]) for name, item in holdings.items()
        }
        events = result_frame.to_dict(orient="records")
        for event in events:
            if event["order_state"] != "filled" or event["side"] != "sell":
                continue
            name = str(event["instrument"])
            quantity = int(event["filled_quantity"])
            if quantity > sellable.get(name, 0):
                raise ContractError("v2 paper filled sell exceeds day-open sellable shares")
            sellable[name] -= quantity
        closing = PaperExecutionEngine()._closing_holdings(
            holdings, events, same_session_prior_state=True,
        )
        actual = {str(row["instrument"]): row for row in frame.to_dict(orient="records")}
        if set(actual) != set(closing):
            raise ContractError("v2 paper transition holdings differ from published state")
        for name, expected in closing.items():
            row = actual[name]
            quantity = int(expected["quantity"])
            locked = int(expected["buy_locked_quantity"])
            if (locked > quantity
                    or int(row["quantity"]) != quantity
                    or int(row["buy_locked_quantity"]) != locked
                    or int(row["sellable_quantity"]) != quantity - locked
                    or not math.isclose(float(row["average_cost"]),
                                        float(expected["average_cost"]),
                                        rel_tol=0.0, abs_tol=1e-9)):
                raise ContractError("v2 paper transition holdings differ from published state")
        closed = book.close_session(
            execution_day, {name: int(item["quantity"]) for name, item in closing.items()}
        )
        if (closed["snapshot"] != manifest["action_book_snapshot"]
                or opening["effects"]["ledger"] + closed["ledger"]
                != manifest["corporate_action_ledger"]):
            raise ContractError("v2 paper state action transition differs from published ledger")
        return book, opening, closing

    def publish(self, manifest: dict[str, Any], frame: Any, *,
                quality_decision: dict[str, Any]) -> Path:
        self._require_publish_version(manifest)
        ModelContractLoader.validate(self.family, manifest)
        result, result_frame = self._result_store().read(
            manifest["execution_result_binding"]["generation_id"]
        )
        self._match_action_lineage(manifest, result)
        self._match_parent_fields(
            manifest, result,
            ("execution_id", "state_mode", "target_weights_binding",
             "risk_decision_binding", "market_data_binding", "execution_market_binding"),
        )
        if (manifest["state_date"] != result["execution_date"]
                or manifest["execution_result_binding"]["manifest_digest_sha256"]
                != result["manifest_digest_sha256"]):
            raise ContractError("v2 paper state result binding does not match published result")
        if (not math.isclose(manifest["cash"], result["closing_cash"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(manifest["portfolio_value_cny"], result["closing_portfolio_value"],
                                    rel_tol=0.0, abs_tol=1e-6)):
            raise ContractError("v2 paper state cash or NAV differs from published result")
        book = self._validate_state_actions(manifest)
        self._validate_state_accounting(manifest, frame, book)
        self._validate_source_valuation(manifest, frame, book)
        self._validate_previous_state(manifest, result)
        self._validate_state_transition(manifest, frame, result, result_frame, book)
        return super().publish(manifest, frame, quality_decision=quality_decision)

    def read(self, generation_id: str) -> tuple[dict[str, Any], Any]:
        manifest, frame = super().read(generation_id)
        result, result_frame = self._result_store().read(
            manifest["execution_result_binding"]["generation_id"]
        )
        self._match_action_lineage(manifest, result)
        self._match_parent_fields(
            manifest, result,
            ("execution_id", "state_mode", "target_weights_binding",
             "risk_decision_binding", "market_data_binding", "execution_market_binding"),
        )
        if (manifest["state_date"] != result["execution_date"]
                or manifest["execution_result_binding"]["manifest_digest_sha256"]
                != result["manifest_digest_sha256"]):
            raise ContractError("v2 paper state result binding does not match published result")
        if (not math.isclose(manifest["cash"], result["closing_cash"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(manifest["portfolio_value_cny"], result["closing_portfolio_value"],
                                    rel_tol=0.0, abs_tol=1e-6)):
            raise ContractError("v2 paper state cash or NAV differs from published result")
        book = self._validate_state_actions(manifest)
        self._validate_state_accounting(manifest, frame, book)
        self._validate_source_valuation(manifest, frame, book)
        self._validate_previous_state(manifest, result)
        self._validate_state_transition(manifest, frame, result, result_frame, book)
        return manifest, frame


class ExecutionConfigV3Store(_PaperV3TaxStore, ExecutionConfigV2Store):
    """Publish reviewed gross-cash paper configs without changing v2 partitions."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str, tax_review_path: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="execution_config", directory="execution-configs-v3",
            contract_version=3,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)
        self.tax_review_path = Path(tax_review_path)


class OrderPlanV3Store(_PaperV3TaxStore, OrderPlanV2Store):
    """Bind v3 paper plans to the tax-adjusted execution opening."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str, tax_review_path: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="order_plan", directory="order-plans-v3",
            contract_version=3,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)
        self.tax_review_path = Path(tax_review_path)

    def _config_store(self) -> ExecutionConfigV3Store:
        return ExecutionConfigV3Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
            tax_review_path=self.tax_review_path,
        )

    def _validate_config_lineage(self, manifest: dict[str, Any],
                                 config: dict[str, Any]) -> None:
        super()._validate_config_lineage(manifest, config)
        _, opening = self._settled_opening(config, self._action_book(config))
        if not math.isclose(
            manifest["opening_tax_debit_cny"], opening["tax_open"]["tax_debited_cny"],
            rel_tol=0.0, abs_tol=1e-6,
        ):
            raise ContractError("v3 paper plan tax debit differs from reviewed opening")


class ExecutionResultV3Store(_PaperV3TaxStore, ExecutionResultV2Store):
    """Replay v3 fills and sale tax from the reviewed prior account state."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str, tax_review_path: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="execution_result", directory="execution-results-v3",
            contract_version=3,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)
        self.tax_review_path = Path(tax_review_path)

    def _plan_store(self) -> OrderPlanV3Store:
        return OrderPlanV3Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
            tax_review_path=self.tax_review_path,
        )

    def _validate_bound_market_replay(self, manifest: dict[str, Any], frame: Any,
                                      plan: dict[str, Any], plan_frame: Any) -> None:
        from .engine import PaperExecutionEngine

        super()._validate_bound_market_replay(manifest, frame, plan, plan_frame)
        _, config = self._plan_store()._config_store()._read_manifest(
            plan["execution_config_generation_id"]
        )
        book, opening = self._settled_opening(config, self._action_book(config))
        engine = PaperExecutionEngine()
        holdings = {str(row["instrument"]): row for row in opening["holdings"]}
        closing = engine._closing_holdings(
            holdings, frame.to_dict(orient="records"), same_session_prior_state=True,
        )
        quantities = {name: int(row["quantity"]) for name, row in closing.items()}
        book.close_session(manifest["execution_date"], quantities)
        tax_close = opening["tax_book"].close_session(
            manifest["execution_date"], closing_holdings=quantities,
        )
        accrued = math.fsum(row["tax_cny"] for row in tax_close["ledger"])
        if (not math.isclose(manifest["opening_tax_debit_cny"],
                             opening["tax_open"]["tax_debited_cny"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(manifest["opening_tax_debit_cny"],
                                    plan["opening_tax_debit_cny"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(manifest["sale_day_tax_accrual_cny"],
                                    accrued, rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(manifest["closing_tax_payable_cny"],
                                    tax_close["tax_payable_cny"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(manifest["total_dividend_tax_cny"],
                                    tax_close["total_dividend_tax_cny"], rel_tol=0.0, abs_tol=1e-6)
                or manifest["closing_cash"] + 1e-9 < tax_close["tax_payable_cny"]):
            raise ContractError("v3 paper result tax debit or accrual differs from replay")


class PaperPortfolioStateV3Store(_PaperV3TaxStore, PaperPortfolioStateV2Store):
    """Sign and recheck v3 paper holdings, claims, tax lots and payable."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str, tax_review_path: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="paper_portfolio_state", directory="paper-states-v3",
            contract_version=3,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)
        self.tax_review_path = Path(tax_review_path)

    def _plan_store(self) -> OrderPlanV3Store:
        return OrderPlanV3Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
            tax_review_path=self.tax_review_path,
        )

    def _result_store(self) -> ExecutionResultV3Store:
        return ExecutionResultV3Store(
            self.root, action_root=self.action_root, market_root=self.market_root,
            tax_review_path=self.tax_review_path,
        )

    def _validate_state_actions(self, manifest: dict[str, Any]):
        from .paper_tax_book import PaperDomesticIndividualTaxBook

        book = super()._validate_state_actions(manifest)
        tax = PaperDomesticIndividualTaxBook(
            book, snapshot=manifest["dividend_tax_book_snapshot"],
        )
        if tax.snapshot() != manifest["dividend_tax_book_snapshot"]:
            raise ContractError("v3 paper tax snapshot differs from reviewed schedule")
        return book

    def _validate_state_transition(self, manifest: dict[str, Any], frame: Any,
                                   result: dict[str, Any], result_frame: Any,
                                   closed_book: Any) -> None:
        book, opening, closing = super()._validate_state_transition(
            manifest, frame, result, result_frame, closed_book,
        )
        day = result["execution_date"]
        quantities = {name: int(row["quantity"]) for name, row in closing.items()}
        tax_close = opening["tax_book"].close_session(day, closing_holdings=quantities)
        expected_ledger = opening["tax_open"]["ledger"] + tax_close["ledger"]
        if (tax_close["snapshot"] != manifest["dividend_tax_book_snapshot"]
                or expected_ledger != manifest["dividend_tax_ledger"]
                or not math.isclose(tax_close["tax_payable_cny"],
                                    manifest["dividend_tax_payable_cny"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(tax_close["total_dividend_tax_cny"],
                                    manifest["total_dividend_tax_cny"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(manifest["cash"] - tax_close["tax_payable_cny"],
                                    manifest["spendable_cash_cny"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(result["closing_tax_payable_cny"],
                                    tax_close["tax_payable_cny"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(result["total_dividend_tax_cny"],
                                    tax_close["total_dividend_tax_cny"], rel_tol=0.0, abs_tol=1e-6)):
            raise ContractError("v3 paper tax state differs from replayed fills and issuer review")


class ExecutionConfigV4Store(_PaperV3TaxStore, ExecutionConfigV2Store):
    """Own reviewed execution-config v4 semantics in an isolated store."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str, tax_review_path: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="execution_config", directory="execution-configs-v4",
            contract_version=4,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)
        self.tax_review_path = Path(tax_review_path)

    def _state_store(self) -> "PaperPortfolioStateV4Store":
        return PaperPortfolioStateV4Store(
            self.root, action_root=self.action_root,
            market_root=self.market_root, tax_review_path=self.tax_review_path,
        )

    def publish(
        self, manifest: dict[str, Any], *, quality_decision: dict[str, Any],
        risk_decision: dict[str, Any],
        config_publication: "ConfigPublicationBinding",
    ) -> Path:
        from .kernel import ExecutionModel

        ExecutionModel.from_paper_v4_config(manifest)
        return super().publish(
            manifest,
            quality_decision=quality_decision,
            risk_decision=risk_decision,
            config_publication=config_publication,
        )

    def read(self, generation_id: str) -> dict[str, Any]:
        from .kernel import ExecutionModel

        manifest = super().read(generation_id)
        ExecutionModel.from_paper_v4_config(manifest)
        return manifest


class OrderPlanV4Store(OrderPlanV3Store):
    """Bind v4 plans to the shared-kernel execution model and tax opening."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str, tax_review_path: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="order_plan", directory="order-plans-v4",
            contract_version=4,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)
        self.tax_review_path = Path(tax_review_path)

    def _config_store(self) -> ExecutionConfigV4Store:
        return ExecutionConfigV4Store(
            self.root, action_root=self.action_root,
            market_root=self.market_root, tax_review_path=self.tax_review_path,
        )

    def _state_store(self) -> "PaperPortfolioStateV4Store":
        return PaperPortfolioStateV4Store(
            self.root, action_root=self.action_root,
            market_root=self.market_root, tax_review_path=self.tax_review_path,
        )

    def _validate_config_lineage(self, manifest: dict[str, Any],
                                 config: dict[str, Any]) -> None:
        super()._validate_config_lineage(manifest, config)
        if manifest["execution_model"] != config["execution_model"]:
            raise ContractError("v4 paper plan execution model differs from config")

    @staticmethod
    def _validate_plan_columns(frame: Any) -> None:
        from .v4_kernel import PaperExecutionKernelV4

        if (
            list(frame.columns) != PaperExecutionKernelV4.PLAN_COLUMNS
            or any(
                str(frame[name].dtype) != dtype
                for name, dtype in PaperExecutionKernelV4.PLAN_DTYPES.items()
            )
        ):
            raise ContractError("v4 paper order plan payload contract mismatch")

    def publish(
        self, manifest: dict[str, Any], frame: Any, *,
        quality_decision: dict[str, Any], risk_decision: dict[str, Any],
    ) -> Path:
        self._validate_plan_columns(frame)
        return super().publish(
            manifest, frame,
            quality_decision=quality_decision,
            risk_decision=risk_decision,
        )

    def read(self, generation_id: str) -> tuple[dict[str, Any], Any]:
        manifest, frame = super().read(generation_id)
        self._validate_plan_columns(frame)
        return manifest, frame


class ExecutionResultV4Store(ExecutionResultV3Store):
    """Replay partial fills, costs and tax through the shared v4 kernel."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str, tax_review_path: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="execution_result", directory="execution-results-v4",
            contract_version=4,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)
        self.tax_review_path = Path(tax_review_path)

    def _plan_store(self) -> OrderPlanV4Store:
        return OrderPlanV4Store(
            self.root, action_root=self.action_root,
            market_root=self.market_root, tax_review_path=self.tax_review_path,
        )

    def _state_store(self) -> "PaperPortfolioStateV4Store":
        return PaperPortfolioStateV4Store(
            self.root, action_root=self.action_root,
            market_root=self.market_root, tax_review_path=self.tax_review_path,
        )

    @staticmethod
    def _validate_result_accounting(
        manifest: dict[str, Any], frame: Any, plan_frame: Any,
    ) -> None:
        from .v4_kernel import PaperExecutionKernelV4

        if frame.columns.tolist() != PaperExecutionKernelV4.RESULT_COLUMNS:
            raise ContractError("v4 paper result column contract mismatch")
        if len(frame) != len(plan_frame):
            raise ContractError("v4 paper result and plan row counts differ")
        plan = plan_frame.set_index("plan_sequence", drop=False)
        result = frame.set_index("plan_sequence", drop=False)
        if plan.index.tolist() != list(range(1, len(plan) + 1)):
            raise ContractError("v4 paper plan sequence mismatch")
        if result.index.tolist() != plan.index.tolist():
            raise ContractError("v4 paper result sequence differs from plan")
        for sequence, row in result.iterrows():
            requested = int(row["requested_quantity"])
            filled = int(row["filled_quantity"])
            if (
                row["instrument"] != plan.loc[sequence, "instrument"]
                or row["side"] != plan.loc[sequence, "side"]
                or requested != int(plan.loc[sequence, "requested_quantity"])
                or filled < 0
                or filled > requested
            ):
                raise ContractError("v4 paper result does not map to its order plan")
            expected_state = (
                "rejected" if filled == 0
                else "partially_filled" if filled < requested
                else "filled"
            )
            if row["order_state"] != expected_state:
                raise ContractError("v4 paper result order state is inconsistent")
        movement = math.fsum(float(value) for value in frame["net_cash_amount"])
        if not math.isclose(
            manifest["opening_cash"] + movement,
            manifest["closing_cash"],
            rel_tol=0.0,
            abs_tol=1e-6,
        ):
            raise ContractError("v4 paper result closing cash does not reconcile")
        aggregate = manifest["aggregate_reconciliation"]
        if (
            aggregate["filled_buy_quantity"]
            != int(frame.loc[frame["side"].eq("buy"), "filled_quantity"].sum())
            or aggregate["filled_sell_quantity"]
            != int(frame.loc[frame["side"].eq("sell"), "filled_quantity"].sum())
            or not math.isclose(
                aggregate["total_fee_amount"],
                float(frame["total_fee"].sum()),
                rel_tol=0.0,
                abs_tol=1e-6,
            )
            or not math.isclose(
                aggregate["net_cash_movement"],
                movement,
                rel_tol=0.0,
                abs_tol=1e-6,
            )
        ):
            raise ContractError("v4 paper result aggregate reconciliation mismatch")
        for field in ("decision_date", "execution_date"):
            if not frame[field].dt.strftime("%Y-%m-%d").eq(manifest[field]).all():
                raise ContractError(f"v4 paper result {field} payload mismatch")

    def _validate_bound_market_replay(
        self, manifest: dict[str, Any], frame: Any,
        plan: dict[str, Any], plan_frame: Any,
    ) -> None:
        from ..backtest.execution_facts import ExecutionFactsStore, facts_binding
        from .market_dataset_publisher import MarketDatasetPublisher
        from .v4_kernel import PaperExecutionKernelV4

        plan_store = self._plan_store()
        _, config = plan_store._config_store()._read_manifest(
            plan["execution_config_generation_id"]
        )
        if (
            plan["execution_model"] != config["execution_model"]
            or manifest["execution_model"] != config["execution_model"]
        ):
            raise ContractError("v4 paper result plan execution model differs from config")
        publisher = MarketDatasetPublisher(self.market_root)
        decision_day = date.fromisoformat(manifest["decision_date"])
        execution_day = date.fromisoformat(manifest["execution_date"])
        decision_manifest, decision_bars = publisher.read_partition_frame(
            "bars_daily_v2", decision_day,
            required_columns={"instrument", "volume"},
        )
        execution_manifest, execution_bars = publisher.read_partition_frame(
            "bars_daily_v2", execution_day,
            required_columns={"instrument", *PaperExecutionKernelV4.REQUIRED_MARKET_COLUMNS},
        )
        expected_decision = config["market_data_binding"]
        expected_execution = config["execution_market_binding"]
        if (
            decision_manifest["generation_id"] != expected_decision["generation_id"]
            or decision_manifest["manifest_digest_sha256"]
            != expected_decision["manifest_digest_sha256"]
            or execution_manifest["generation_id"] != expected_execution["generation_id"]
            or execution_manifest["manifest_digest_sha256"]
            != expected_execution["manifest_digest_sha256"]
        ):
            raise ContractError("v4 paper market bindings differ from config")
        suspension_manifest, suspension = publisher.read_partition_frame(
            "suspension_snapshot_v1", execution_day,
            required_columns={"instrument"},
        )
        binding = manifest["suspension_binding"]
        if (
            suspension_manifest["generation_id"] != binding["generation_id"]
            or suspension_manifest["manifest_digest_sha256"]
            != binding["manifest_digest_sha256"]
        ):
            raise ContractError("v4 paper suspension differs from its binding")
        book = self._action_book(manifest)
        _, opening = self._settled_opening(config, book)
        fact_manifest, fact_frame = ExecutionFactsStore(self.action_root).read(
            config["execution_facts_binding"]["generation_id"]
        )
        if facts_binding(fact_manifest) != config["execution_facts_binding"]:
            raise ContractError("v4 paper execution facts binding mismatch")
        facts = {
            str(row["instrument"]): row
            for row in fact_frame.loc[
                fact_frame["date"] == manifest["execution_date"]
            ].to_dict(orient="records")
        }
        replayed, _events, cash = PaperExecutionKernelV4().execute(
            config,
            plan_frame,
            holdings=opening["holdings"],
            opening_cash=float(manifest["opening_cash"]),
            decision_market={
                str(row["instrument"]): row
                for row in decision_bars.to_dict(orient="records")
            },
            execution_market={
                str(row["instrument"]): row
                for row in execution_bars.to_dict(orient="records")
            },
            execution_facts=facts,
            suspended=(
                set(suspension["instrument"].astype(str))
                | set(book.schedule["excluded_instruments"])
            ),
        )
        try:
            pd.testing.assert_frame_equal(
                replayed.reset_index(drop=True),
                frame.reset_index(drop=True),
                check_dtype=False,
                check_exact=True,
            )
        except AssertionError as exc:
            raise ContractError("v4 paper fills differ from bound market replay") from exc
        if not math.isclose(cash, manifest["closing_cash"], rel_tol=0.0, abs_tol=1e-6):
            raise ContractError("v4 paper replay cash differs from result")


class PaperPortfolioStateV4Store(PaperPortfolioStateV3Store):
    """Sign and recheck v4 holdings, claims, tax lots and payable."""

    def __init__(self, root: Path | str, *, action_root: Path | str,
                 market_root: Path | str, tax_review_path: Path | str) -> None:
        _ImmutablePaperManifestStore.__init__(
            self, root, family="paper_portfolio_state", directory="paper-states-v4",
            contract_version=4,
        )
        self.action_root = Path(action_root)
        self.market_root = Path(market_root)
        self.tax_review_path = Path(tax_review_path)

    def _plan_store(self) -> OrderPlanV4Store:
        return OrderPlanV4Store(
            self.root, action_root=self.action_root,
            market_root=self.market_root, tax_review_path=self.tax_review_path,
        )

    def _state_store(self) -> "PaperPortfolioStateV4Store":
        return self

    def _result_store(self) -> ExecutionResultV4Store:
        return ExecutionResultV4Store(
            self.root, action_root=self.action_root,
            market_root=self.market_root, tax_review_path=self.tax_review_path,
        )

    def _validate_state_transition(
        self, manifest: dict[str, Any], frame: Any,
        result: dict[str, Any], result_frame: Any, closed_book: Any,
    ) -> tuple[Any, dict[str, Any], dict[str, Any]]:
        from .engine import PaperExecutionEngine
        from .paper_tax_book import PaperDomesticIndividualTaxBook

        plan_store = self._plan_store()
        _, plan = plan_store._read_manifest(result["order_plan_generation_id"])
        _, config = plan_store._config_store()._read_manifest(
            plan["execution_config_generation_id"]
        )
        if (
            plan["execution_model"] != config["execution_model"]
            or result["execution_model"] != config["execution_model"]
            or manifest["execution_model"] != config["execution_model"]
        ):
            raise ContractError("v4 paper state execution model differs from config")
        book, opening = self._settled_opening(config, closed_book)
        if not math.isclose(
            opening["available_cash_cny"],
            result["opening_cash"],
            rel_tol=0.0,
            abs_tol=1e-6,
        ):
            raise ContractError("v4 paper result opening cash differs from action settlement")
        holdings = {
            str(item["instrument"]): item for item in opening["holdings"]
        }
        compatible_events = [
            {
                "instrument": str(row["instrument"]),
                "side": str(row["side"]),
                "order_state": str(row["order_state"]),
                "reject_reason": str(row["reject_reason"]),
                "filled_quantity": int(row["filled_quantity"]),
                "requested_quantity": int(row["requested_quantity"]),
                "price": float(row["net_price"]),
                "gross_amount": float(row["gross_amount"]),
                "fee_amount": float(row["total_fee"]),
                "net_amount": float(row["net_cash_amount"]),
                "plan_sequence": int(row["plan_sequence"]),
            }
            for row in result_frame.to_dict(orient="records")
        ]
        closing = PaperExecutionEngine()._closing_holdings(
            holdings, compatible_events, same_session_prior_state=True,
        )
        actual = {
            str(row["instrument"]): row
            for row in frame.to_dict(orient="records")
        }
        if set(actual) != set(closing):
            raise ContractError("v4 paper transition holdings differ from published state")
        for name, expected in closing.items():
            row = actual[name]
            quantity = int(expected["quantity"])
            locked = int(expected["buy_locked_quantity"])
            if (
                locked > quantity
                or int(row["quantity"]) != quantity
                or int(row["buy_locked_quantity"]) != locked
                or int(row["sellable_quantity"]) != quantity - locked
                or not math.isclose(
                    float(row["average_cost"]),
                    float(expected["average_cost"]),
                    rel_tol=0.0,
                    abs_tol=1e-9,
                )
            ):
                raise ContractError("v4 paper transition holdings differ from published state")
        quantities = {name: int(row["quantity"]) for name, row in closing.items()}
        closed = book.close_session(result["execution_date"], quantities)
        tax_close = opening["tax_book"].close_session(
            result["execution_date"], closing_holdings=quantities,
        )
        if (
            closed["snapshot"] != manifest["action_book_snapshot"]
            or opening["effects"]["ledger"] + closed["ledger"]
            != manifest["corporate_action_ledger"]
            or tax_close["snapshot"] != manifest["dividend_tax_book_snapshot"]
            or opening["tax_open"]["ledger"] + tax_close["ledger"]
            != manifest["dividend_tax_ledger"]
            or not math.isclose(
                tax_close["tax_payable_cny"],
                manifest["dividend_tax_payable_cny"],
                rel_tol=0.0,
                abs_tol=1e-6,
            )
            or not math.isclose(
                tax_close["total_dividend_tax_cny"],
                manifest["total_dividend_tax_cny"],
                rel_tol=0.0,
                abs_tol=1e-6,
            )
            or not math.isclose(
                result["closing_tax_payable_cny"],
                tax_close["tax_payable_cny"],
                rel_tol=0.0,
                abs_tol=1e-6,
            )
        ):
            raise ContractError(
                "v4 paper action or tax state differs from replayed fills and issuer review"
            )
        return book, opening, closing


def _require_paper_runtime() -> None:
    if current_runtime_mode() not in {"research", "production"}:
        raise ContractError("paper execution requires research or production runtime mode")


def _validate_exact_quality_checks(report: dict[str, Any], binding_type: str) -> None:
    from ..contracts.model_layer import ModelQualityReviewRegistry

    binding = ModelQualityReviewRegistry().bindings.get(binding_type)
    if not isinstance(binding, dict):
        raise ContractError(f"no reviewed quality policy for {binding_type}")
    expected = list(binding.get("allowed_checks", []))
    checks = report.get("checks")
    actual = [check.get("name") for check in checks or []]
    if sorted(actual) != sorted(expected) or len(actual) != len(set(actual)):
        raise ContractError(f"quality report checks do not exactly match reviewed policy for {binding_type}")


def _validate_decision_visibility(decision: dict[str, Any], config: dict[str, Any]) -> None:
    as_of = date.fromisoformat(decision["as_of_date"])
    visible_through = datetime.fromisoformat(decision["visible_through"])
    if visible_through.tzinfo is None:
        raise ContractError("risk decision visibility timestamp is not timezone-aware")
    if as_of != date.fromisoformat(config["decision_date"]):
        raise ContractError("risk decision as-of date does not match execution decision date")
    if visible_through.date() < as_of:
        raise ContractError("risk decision is expired for paper execution")


def _validate_executable_risk_decision(
    decision: dict[str, Any], manifest: dict[str, Any]
) -> None:
    from ..contracts.gate_contracts import validate_contract
    from ..risk.contracts import EXECUTABLE_ACTIONS, risk_contract_identities

    validate_contract("risk_decision.v1.json", decision)
    if decision.get("binding_config_generation_id") != manifest.get("generation_id"):
        raise ContractError("risk decision is not bound to this execution config generation")
    _validate_decision_visibility(decision, manifest)
    decision_generation, decision_digest = risk_contract_identities(
        decision, schema_name="risk_decision"
    )
    binding = manifest.get("risk_decision_binding")
    if (
        binding is None
        or binding.get("family") != "risk_decision_v1"
        or binding.get("generation_id") != decision_generation
        or binding.get("manifest_digest_sha256") != decision_digest
    ):
        raise ContractError("risk decision does not bind this execution config")
    if decision.get("decision_scope") != "order_submission":
        raise ContractError("paper execution requires an order_submission risk decision")
    if decision.get("action") not in EXECUTABLE_ACTIONS:
        raise ContractError(f"paper execution risk decision is not executable: {decision.get('action')}")


def _validate_bound_quality_report(root: Path, manifest: dict[str, Any], binding_type: str) -> dict[str, Any]:
    report = read_verified_quality_report(root, manifest)
    if report["binding_type"] != binding_type:
        raise ContractError(f"paper quality report binding mismatch: expected {binding_type}")
    if report["bound_generation_id"] != manifest["generation_id"]:
        raise ContractError("paper quality report is bound to another generation")
    if report["subject_content_sha256"] != manifest["generation_id"]:
        raise ContractError("paper quality report subject digest mismatch")
    _validate_exact_quality_checks(report, binding_type)
    return report


def read_verified_quality_report(root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    from ..contracts.model_layer import ModelQualityReviewRegistry, verify_reviewed_quality_report_signature

    checksum = manifest["quality_report_checksum_sha256"]
    review_root = Path(root).resolve(strict=True)
    path = review_root / "external_quality_reviews" / f"{checksum}.json"
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ContractError("paper quality report is missing or inaccessible") from exc
    if review_root not in resolved.parents:
        raise ContractError("paper quality report path escapes storage root")
    reject_symlinks_within(review_root, path, label="paper quality report path")
    if not resolved.is_file():
        raise ContractError("paper quality report is missing")
    report = json.loads(resolved.read_text(encoding="utf-8"))
    expected = sha256_json({key: value for key, value in report.items() if key != "report_checksum_sha256"})
    if expected != checksum:
        raise ContractError("paper quality report canonical checksum mismatch")
    ModelContractLoader.validate("model_quality_report", report)
    ModelQualityReviewRegistry().validate_report(report)
    verify_reviewed_quality_report_signature(report)
    return report
