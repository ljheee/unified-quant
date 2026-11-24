"""Publish a reviewed domestic-individual paper chain through the v3 stores."""

from __future__ import annotations

from typing import Any, Mapping

from ..contracts.model_layer import ModelContractLoader, paper_execution_identities
from ..errors import ContractError
from .market_source import PublishedPaperV5MarketData
from .v4_stage_adapter import PaperV4StageAdapter


class PaperV5StageAdapter(PaperV4StageAdapter):
    """Advance one signed tax-aware account across every governed session."""

    def _verify_v4_template(self, market: Any) -> None:
        if not isinstance(market, PublishedPaperV5MarketData):
            raise ContractError('v5 paper stage requires an issuer-reviewed market source')
        ModelContractLoader.validate('paper_execution_template_v4', self.template)
        super()._verify_v4_template(market)
        if (self.template['dividend_tax_review_binding']
                != market.v5_tax_review_binding()):
            raise ContractError('v5 paper template issuer review differs from owning source')

    def _v4_config(self, **kwargs: Any) -> dict[str, Any]:
        config = super()._v4_config(**kwargs)
        config['contract_version'] = 3
        config['dividend_tax_review_binding'] = dict(
            self.template['dividend_tax_review_binding']
        )
        config['dividend_tax_account_model'] = dict(
            self.template['dividend_tax_account_model']
        )
        if config['input_state_binding'] is not None:
            config['input_state_binding']['family'] = 'paper_portfolio_state_v3'
        config['generation_id'], config['manifest_digest_sha256'] = paper_execution_identities(
            config, schema_name='execution_config',
        )
        return config
