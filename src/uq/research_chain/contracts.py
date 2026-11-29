from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID
from typing import Any, Mapping, Protocol, Sequence

from ..contracts.model_layer import RESEARCH_STAGE_ORDER_V1, canonical_json
from ..errors import ContractError
from ..runtime import require_production_review_key


_QUALITY_BINDING_TYPES = {
    "label_set_v1", "model_dataset_v1", "model_definition_v1", "model_run_v1",
    "model_artifact_v1", "feature_preprocessing_v1", "sample_construction_v1", "qlib_dataset_export_v1",
    "qlib_init_receipt_v1", "prediction_set_v1", "portfolio_definition_v1",
    "target_weights_v1", "backtest_config_v1", "backtest_result_v1", "factor_v1",
    "research_run_request_v1", "research_run_state_v1", "research_run_result_v1",
    "execution_config_v1", "order_plan_v1", "execution_result_v1",
    "paper_portfolio_state_v1",
    "execution_config_v2", "order_plan_v2", "execution_result_v2",
    "paper_portfolio_state_v2",
}


@dataclass(frozen=True)
class ProviderConfig:
    provider_id: str
    trust_anchor_id: str
    config_path: str


class QualityDecisionProvider(Protocol):
    def resolve(
        self,
        *,
        binding_type: str,
        subject_generation_id: str,
        subject_manifest_digest_sha256: str | None,
        output_family: str,
        provider_config_ref: str,
    ) -> Mapping[str, Any]:
        """Return an immutable owning-layer decision; implementations never sign."""


@dataclass(frozen=True)
class PublishedRequest:
    manifest_path: Path
    manifest_digest_sha256: str


@dataclass(frozen=True)
class StateSummary:
    stage: str
    manifest_digest_sha256: str
    status: str


@dataclass(frozen=True)
class PublishedState:
    manifest_path: Path
    manifest_digest_sha256: str


@dataclass(frozen=True)
class PublishedResult:
    manifest_path: Path
    manifest_digest_sha256: str


class ResearchRunStore(Protocol):
    def publish_request(self, manifest: Mapping[str, Any], *, path_policy: str) -> PublishedRequest:
        """Atomically publish the attempt-local request manifest."""

    def read_request(
        self,
        request_content_generation_id: str,
        manifest_digest_sha256: str,
        run_id: str,
    ) -> Mapping[str, Any]:
        """Manifest-first readback for one run; reject digest and identity mismatches."""

    def publish_state(self, manifest: Mapping[str, Any], *, stage: str) -> PublishedState:
        """Atomically publish an append-forward state snapshot."""

    def read_state(
        self,
        request_content_generation_id: str,
        run_id: str,
        stage: str,
        manifest_digest_sha256: str,
    ) -> Mapping[str, Any]:
        """Read a verified state snapshot without accepting it as a downstream input."""

    def list_state_snapshots(
        self, request_content_generation_id: str, run_id: str
    ) -> list[StateSummary]:
        """List complete snapshots in normative stage order."""

    def publish_result(self, manifest: Mapping[str, Any], *, path_policy: str) -> PublishedResult:
        """Atomically publish a successful result; implemented in Phase 5."""

    def read_result(self, result_generation_id: str, manifest_digest_sha256: str) -> Mapping[str, Any]:
        """Read a verified successful result and its evidence bindings."""



_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _validate_layout_common(candidate: Path) -> Path:
    if candidate.is_absolute():
        raise ContractError("research path must be relative")
    if "\\" in str(candidate):
        raise ContractError("research path must not contain backslashes")
    if any(part in {"", ".", ".."} for part in candidate.parts):
        raise ContractError("research path must not traverse")
    if any(part.startswith(".") for part in candidate.parts):
        raise ContractError("research path must not contain hidden segments")
    return candidate


def validate_research_layout(
    path: Path | str,
    *,
    data_root: Path,
    kind: str,
    request_generation_id: str,
    run_id: str,
    stage: str | None = None,
    result_generation_id: str | None = None,
    require_parent: bool = True,
    stage_order: Sequence[str] | None = None,
) -> Path:
    """Validate the frozen physical path without creating or accepting it."""
    # CI 38053013828: the stage number depends on the request contract
    # version (V3 inserts paper_execution before result_reconciliation), so
    # the previously hardcoded V3 order expected every V1/V2 state at
    # result_reconciliation under stage=09 while the writers number it 08 —
    # a failed run's state publish then raised "research path does not match
    # state layout" and masked the original failure. State writers must pass
    # the document's own plan (stage_plan_for_request); the V1 default only
    # covers version-blind probes and matches every executable request (the
    # V3 runtime is disabled — runner._validate_plan).
    if stage_order is None:
        stage_order = RESEARCH_STAGE_ORDER_V1
    if not isinstance(request_generation_id, str) or not _SHA256_PATTERN.fullmatch(request_generation_id):
        raise ContractError("invalid request generation in research path")
    try:
        UUID(run_id, version=4)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ContractError("invalid run id in research path") from exc
    if kind == "request":
        expected = Path("research_runs/requests") / f"request={request_generation_id}" / f"run={run_id}" / "manifest.json"
    elif kind == "state":
        if stage not in stage_order:
            raise ContractError("invalid stage in research path")
        stage_number = f"{stage_order.index(stage):02d}"
        expected = Path("research_runs/states") / f"request={request_generation_id}" / f"run={run_id}" / f"stage={stage_number}" / "manifest.json"
    elif kind == "result":
        if not isinstance(result_generation_id, str) or not _SHA256_PATTERN.fullmatch(result_generation_id):
            raise ContractError("invalid result generation in research path")
        expected = Path("research_runs/results") / f"request={request_generation_id}" / f"run={run_id}" / f"result={result_generation_id}" / "manifest.json"
    else:
        raise ContractError("unknown research layout kind")
    candidate = Path(path)
    relative = candidate
    if candidate.is_absolute():
        try:
            relative = candidate.relative_to(data_root.absolute())
        except ValueError as exc:
            raise ContractError("research path escapes data root") from exc
    else:
        candidate = data_root.absolute() / candidate
    relative = _validate_layout_common(relative)
    if relative != expected:
        raise ContractError(f"research path does not match {kind} layout")
    if candidate.exists() or candidate.is_symlink():
        raise ContractError("research path overwrite is rejected")
    root_resolved = data_root.resolve(strict=True)
    if require_parent:
        if not candidate.parent.exists() or candidate.parent.is_symlink():
            raise ContractError("research path parent is missing or symlinked")
        parent_resolved = candidate.parent.resolve(strict=True)
    else:
        parent_resolved = root_resolved / relative.parent
    try:
        contained = parent_resolved.is_relative_to(root_resolved)
    except ValueError:
        contained = False
    if not contained:
        raise ContractError("research path escapes data root")
    return candidate


def validate_provider_config_ref(
    config_ref: str,
    *,
    trust_root: Path,
    registered_names: set[str],
    allowed_trust_anchor_ids: set[str],
) -> ProviderConfig:
    """Validate a registered relative provider config path against the CLI trust root."""
    if "\\" in config_ref:
        raise ContractError("provider configuration path must not contain backslashes")
    candidate = Path(config_ref)
    if candidate.is_absolute():
        raise ContractError("provider configuration path must be relative")
    if any(part in {"", ".", ".."} for part in candidate.parts):
        raise ContractError("provider configuration path must not traverse")
    if any(part.startswith(".") for part in candidate.parts):
        raise ContractError("provider configuration path must not contain hidden segments")
    if config_ref not in registered_names:
        raise ContractError("provider configuration is not registered")
    resolved = (trust_root / candidate).resolve(strict=True)
    trust_resolved = trust_root.resolve(strict=True)
    try:
        contained = resolved.is_relative_to(trust_resolved)
    except ValueError:
        contained = False
    if not contained or not resolved.is_file():
        raise ContractError("provider configuration is missing or escapes trust root")
    try:
        config = json.loads(resolved.read_text(encoding="utf-8"), parse_constant=lambda value: (
            (_ for _ in ()).throw(ContractError("provider configuration contains non-finite JSON"))
        ))
    except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        raise ContractError("provider configuration is unavailable or malformed") from exc
    if not isinstance(config, dict) or set(config) != {
        "provider_id", "trust_anchor_id", "supported_binding_types"
    }:
        raise ContractError("provider configuration has unexpected or missing fields")
    provider_id = config.get("provider_id")
    trust_anchor_id = config.get("trust_anchor_id")
    supported_binding_types = config.get("supported_binding_types")
    identity_pattern = re.compile(r"^[a-z][a-z0-9_.-]{2,127}$")
    if not isinstance(provider_id, str) or not identity_pattern.fullmatch(provider_id):
        raise ContractError("provider configuration has invalid provider id")
    if not isinstance(trust_anchor_id, str) or trust_anchor_id not in allowed_trust_anchor_ids:
        raise ContractError("provider configuration uses an unregistered trust anchor")
    if not isinstance(supported_binding_types, list) or not supported_binding_types:
        raise ContractError("provider configuration must support at least one binding type")
    if not all(isinstance(value, str) and identity_pattern.fullmatch(value) for value in supported_binding_types):
        raise ContractError("provider configuration has invalid supported binding types")
    if not set(supported_binding_types).issubset(_QUALITY_BINDING_TYPES):
        raise ContractError("provider configuration has unsupported quality binding types")
    return ProviderConfig(provider_id=provider_id, trust_anchor_id=trust_anchor_id, config_path=str(resolved))


_STAGE_PLAN_REVIEW_FIELDS = (
    "review_type", "subject_generation_id", "subject_manifest_digest_sha256",
    "review_status", "reviewer", "key_id",
)
_STAGE_PLAN_REVIEW_TYPES = {
    "research_stage_plan_v2_activation",
    "research_stage_plan_v3_activation",
    "research_stage_plan_v4_activation",
    "research_stage_plan_v5_activation",
    "research_stage_plan_v6_activation",
}


def verify_stage_plan_review(review: Mapping[str, Any], *, stage_plan_sha256: str) -> None:
    """Verify the externally signed stage-plan activation review."""
    if not isinstance(review, Mapping):
        raise ContractError("research stage plan review is invalid")
    if set(review) != set(_STAGE_PLAN_REVIEW_FIELDS) | {"review_signature_sha256"}:
        raise ContractError("research stage plan review fields mismatch")
    if review["review_type"] not in _STAGE_PLAN_REVIEW_TYPES:
        raise ContractError("research stage plan review type mismatch")
    if review["review_status"] != "approved":
        raise ContractError("research stage plan is not approved")
    if (
        review["subject_generation_id"] != stage_plan_sha256
        or review["subject_manifest_digest_sha256"] != stage_plan_sha256
    ):
        raise ContractError("research stage plan review subject mismatch")
    anchor_suffix = {
        "research_stage_plan_v3_activation": "v3",
        "research_stage_plan_v4_activation": "v4",
        "research_stage_plan_v5_activation": "v5",
        "research_stage_plan_v6_activation": "v6",
    }.get(review["review_type"], "v1")
    anchor_path = Path(__file__).parents[3] / f"config/research-stage-plan-review-anchor.{anchor_suffix}.json"
    anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
    if review["key_id"] != anchor["key_id"] or anchor["review_type"] != review["review_type"]:
        raise ContractError("research stage plan review trust anchor mismatch")
    require_production_review_key(
        anchor["public_key_hex"], context="research stage-plan review trust anchor"
    )
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    unsigned = {key: review[key] for key in _STAGE_PLAN_REVIEW_FIELDS}
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(anchor["public_key_hex"]))
        key.verify(bytes.fromhex(review["review_signature_sha256"]), canonical_json(unsigned))
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise ContractError("research stage plan review signature mismatch") from exc


def research_request_schema_name(request: Mapping[str, Any]) -> str:
    version = request.get("contract_version")
    if version == 1:
        return "research_run_request"
    if version == 2:
        return "research_run_request_v2"
    if version == 3:
        return "research_run_request_v3"
    if version == 4:
        return "research_run_request_v4"
    if version == 5:
        return "research_run_request_v5"
    if version == 6:
        return "research_run_request_v6"
    if version == 7:
        return "research_run_request_v7"
    if version == 8:
        return "research_run_request_v8"
    if version == 9:
        return "research_run_request_v9"
    if version == 10:
        return "research_run_request_v10"
    if version == 11:
        return "research_run_request_v11"
    if version == 12:
        return "research_run_request_v12"
    raise ContractError(f"unsupported research request contract version: {version}")
