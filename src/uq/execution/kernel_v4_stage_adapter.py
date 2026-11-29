"""Advance the shared-kernel paper v4 chain across governed sessions."""

from __future__ import annotations

from typing import Any

from ..contracts.model_layer import ModelContractLoader
from ..errors import ContractError
from .market_source import PublishedPaperV5MarketData
from .v4_stage_adapter import PaperV4StageAdapter


class PaperExecutionKernelV4StageAdapter(PaperV4StageAdapter):
    """Run every decision session with execution-config v4 semantics."""

    def _verify_v4_template(self, market: Any) -> None:
        if not isinstance(market, PublishedPaperV5MarketData):
            raise ContractError(
                "shared-kernel paper v4 requires an issuer-reviewed market source"
            )
        ModelContractLoader.validate("paper_execution_template_v5", self.template)
        super()._verify_v4_template(market)
        if (
            self.template["dividend_tax_review_binding"]
            != market.v5_tax_review_binding()
        ):
            raise ContractError(
                "shared-kernel paper template issuer review differs from owning source"
            )
