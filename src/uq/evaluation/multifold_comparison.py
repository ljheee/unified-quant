"""Recomputable independent-fold comparison with explicit reinvestment semantics."""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import date
from pathlib import Path

import pandas as pd

from ..contracts.canonical_v2 import fsync_dir
from ..contracts.gate_contracts import canonical_json, sha256_json, validate_contract
from ..contracts.paths import reject_symlinks_within
from ..errors import ContractError
from .metrics import evaluate_returns
from .report import EvaluationReportStore
from .walk_forward import WalkForwardStore

_ECONOMICS = ('contract_version', 'schema_version', 'cost_model', 'execution_model',
              'limit_rules', 'initial_capital', 'risk_constraints')
_CAPITAL = 'independent_fold_reset_and_reinvest; no_cross_fold_execution_or_continuous_pnl'


class MultifoldComparisonStore:
    """Bind every fold's reports and results; recompute on each read.

    Fold returns may be compounded only as an explicitly hypothetical
    liquidation/reinvestment series. No cross-fold trades or costs are inferred.
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def _path(self, generation: str) -> Path:
        if not isinstance(generation, str) or not re.fullmatch(r'[0-9a-f]{64}', generation):
            raise ContractError('invalid multifold comparison generation')
        path = self.root / 'walk_forward' / 'multifold_comparisons' / f'comparison={generation}.json'
        reject_symlinks_within(self.root, path, label='multifold comparison')
        return path

    @staticmethod
    def _recompute(source: dict) -> dict:
        try:
            plan_root = Path(source['plan_root'])
            store = WalkForwardStore(plan_root)
            plan = store.read_plan(source['plan_generation_id'])
            attempts = [store.read_attempt(source[key]) for key in
                        ('baseline_attempt_path', 'candidate_attempt_path')]
            reports = source['fold_reports']
            if (len(reports) != len(plan['folds']) or not reports
                    or any(attempt['status'] != 'passed'
                           or attempt['plan_generation_id'] != plan['generation_id']
                           for attempt in attempts)):
                raise ContractError('multifold requires complete passed attempts for one plan')
            daily_parts, folds, economics = [], [], None
            for fold, baseline, candidate, report_binding in zip(
                plan['folds'], attempts[0]['fold_records'], attempts[1]['fold_records'], reports
            ):
                if set(report_binding) != {'root', 'generation_id'}:
                    raise ContractError('multifold report binding is malformed')
                generation = report_binding['generation_id']
                report, frames = EvaluationReportStore(Path(report_binding['root'])).read(generation)
                daily = frames['daily']
                if daily['date'].tolist() != fold['test_dates']:
                    raise ContractError('multifold report sessions differ from planned fold')
                comparison = report['input_bindings'].get('model_comparison')
                if not isinstance(comparison, dict):
                    raise ContractError('multifold requires a governed model comparison per fold')
                for name, record in (('baseline', baseline), ('candidate', candidate)):
                    binding = comparison.get(name)
                    if not isinstance(binding, dict) or any(binding.get(key) != record.get(record_key)
                        for key, record_key in (
                            ('result_generation_id', 'result_content_generation_id'),
                            ('result_manifest_digest_sha256', 'result_manifest_digest_sha256'),
                            ('dataset_generation_id', 'dataset_generation_id'),
                            ('backtest_generation_id', 'backtest_generation_id'),
                        )):
                        raise ContractError(f'multifold {name} result binding differs from passed attempt')
                sides = (report['input_bindings'].get('benchmark'),
                         report['input_bindings'].get('strategy'))
                if (not all(isinstance(side, dict) for side in sides)
                        or comparison['baseline'].get('algorithm') != 'qlib_linear'
                        or comparison['candidate'].get('algorithm') != 'qlib_lightgbm'
                        or comparison['baseline'].get('dataset_data_checksum_sha256')
                        != comparison['candidate'].get('dataset_data_checksum_sha256')
                        or sides[0].get('generation_id') != baseline['backtest_generation_id']
                        or sides[1].get('generation_id') != candidate['backtest_generation_id']):
                    raise ContractError('multifold model algorithms, dataset bytes or report sides disagree')
                if (comparison.get('protocol') != 'same_governed_dataset_and_costed_portfolio_v1'
                        or comparison.get('candidate_is_strategy_side') is not True
                        or comparison.get('same_training_data_split_features_and_label') is not True
                        or comparison.get('same_portfolio_and_requested_window') is not True
                        or comparison.get('oos_sessions') != len(daily)):
                    raise ContractError('multifold report parity attestation is incomplete')
                config = report['input_bindings'].get('comparison_config')
                if not isinstance(config, dict) or any(key not in config for key in _ECONOMICS):
                    raise ContractError('multifold report omits cost/capital protocol')
                current_economics = {key: config[key] for key in _ECONOMICS}
                if economics is not None and canonical_json(current_economics) != canonical_json(economics):
                    raise ContractError('multifold cost/capital protocol drifts across folds')
                economics = current_economics
                if baseline.get('data_root') != candidate.get('data_root'):
                    raise ContractError('multifold baseline/candidate data roots differ')
                summary = evaluate_returns(daily)['overall']
                folds.append({
                    'fold_id': fold['fold_id'], 'first_session': daily['date'].iloc[0],
                    'last_session': daily['date'].iloc[-1], 'sessions': len(daily),
                    'report_generation_id': generation,
                    'report_manifest_digest_sha256': sha256_json(report),
                    'baseline_result_generation_id': baseline['result_content_generation_id'],
                    'candidate_result_generation_id': candidate['result_content_generation_id'],
                    'metrics': summary,
                })
                daily_parts.append(daily)
            combined = pd.concat(daily_parts, ignore_index=True)
            if combined['date'].tolist() != [day for fold in plan['folds'] for day in fold['test_dates']]:
                raise ContractError('multifold reports are not a contiguous planned OOS sequence')
            overall = evaluate_returns(combined)
            span = (date.fromisoformat(combined['date'].iloc[-1])
                    - date.fromisoformat(combined['date'].iloc[0])).days + 1
            return {
                'record_version': 1, 'kind': 'walk_forward_multifold_comparison',
                'publication_scope': 'diagnostic_only_no_quality_authorization',
                'capital_semantics': _CAPITAL,
                'source': source, 'economics': economics, 'folds': folds,
                'qualification': {
                    'oos_sessions': len(combined), 'oos_calendar_days': span,
                    'one_year_coverage_met': plan['qualification']['one_year_coverage_met'],
                    'historical_pit_completeness_verified': False,
                    'market_regimes_verified': False,
                },
                'reinvested_metrics': overall,
            }
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            if isinstance(exc, ContractError):
                raise
            raise ContractError('multifold source bindings are malformed') from exc

    def publish(self, *, plan_root: Path | str, plan_generation_id: str,
                baseline_attempt_path: Path | str, candidate_attempt_path: Path | str,
                fold_reports: list[dict[str, str]]) -> dict:
        source = {
            'plan_root': str(Path(plan_root).absolute()),
            'plan_generation_id': plan_generation_id,
            'baseline_attempt_path': str(Path(baseline_attempt_path).absolute()),
            'candidate_attempt_path': str(Path(candidate_attempt_path).absolute()),
            'fold_reports': [{'root': str(Path(item['root']).absolute()),
                              'generation_id': item['generation_id']} for item in fold_reports],
        }
        document = self._recompute(source)
        generation = sha256_json(document)
        document['generation_id'] = generation
        validate_contract('walk_forward_multifold_comparison.v1.json', document)
        path = self._path(generation)
        reject_symlinks_within(self.root, path.parent, label='multifold comparison')
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = canonical_json(document) + b'\n'
        descriptor, temporary = tempfile.mkstemp(prefix='.multifold-', dir=path.parent)
        try:
            with os.fdopen(descriptor, 'wb') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
                fsync_dir(path.parent)
            except FileExistsError:
                existing = self.read(generation)
                if existing != document:
                    raise ContractError('multifold comparison identity collision')
            return document
        finally:
            Path(temporary).unlink(missing_ok=True)

    def read(self, generation: str) -> dict:
        path = self._path(generation)
        try:
            document = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ContractError('multifold comparison unavailable or malformed') from exc
        validate_contract('walk_forward_multifold_comparison.v1.json', document)
        if document['generation_id'] != generation or sha256_json({
            key: value for key, value in document.items() if key != 'generation_id'
        }) != generation:
            raise ContractError('multifold comparison identity mismatch')
        recomputed = self._recompute(document['source'])
        recomputed['generation_id'] = sha256_json(recomputed)
        if canonical_json(recomputed) != canonical_json(document):
            raise ContractError('multifold comparison no longer agrees with bound sources')
        return document
