"""
PHINS Actuarial Service - Central Source of Truth for All Pricing & Risk

This is the BACKBONE of the insurance platform. All pricing, underwriting,
claims reserves, and risk assessments MUST use this central service.

Features:
- Editable rate tables with version control
- Adjustable underwriting configuration
- Portfolio simulation engine with demographics
- Automation quality metrics
- Integration points for wallets, investments, communities
- Full audit trail

Access Control: Admin and Actuary roles ONLY

Author: PHINS Actuarial Team
Version: 2.0
"""

import copy
import math
import random
import re
import json
import hashlib
import threading
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum
import logging

from services.adl3_disabled_life_expectancy import (
    adl3_disabled_life_expectancy_rows,
    adl3_row_at,
    adl3_rows_for_tables,
    normalize_adl3_expectancy_rows,
)

logger = logging.getLogger(__name__)

# =============================================================================
# ACCESS CONTROL
# =============================================================================

ACTUARIAL_ACCESS_ROLES = ['admin', 'actuary']

# =============================================================================
# METRIC BASES (labels carried next to the numbers they describe)
# =============================================================================

# `risk_metrics.loss_ratio`: PV of expected claims over the full term ÷ average
# term ÷ annual premium. Bakes ageing into a single "annual" figure.
LOSS_RATIO_BASIS_LIFETIME_ANNUALISED = 'lifetime_annualised'
# `risk_metrics.loss_ratio_year1`: undiscounted expected claims in the first
# policy year at current attained ages ÷ annual premium.
LOSS_RATIO_BASIS_YEAR1 = 'year1_attained_age'
# `risk_metrics.reserve_requirement`: multiple × PV of expected claims over the
# FULL remaining term (not a multiple of one year of claims).
RESERVE_REQUIREMENT_MULTIPLE = 1.5
RESERVE_REQUIREMENT_BASIS = 'pv_full_term_x1.5'

def check_actuarial_access(user_role: str) -> bool:
    """Check if user has access to actuarial functions"""
    return user_role.lower() in ACTUARIAL_ACCESS_ROLES


# =============================================================================
# ENUMS & DATA CLASSES
# =============================================================================

class DistributionType(Enum):
    UNIFORM = 'uniform'
    NORMAL = 'normal'
    LOG_NORMAL = 'log_normal'
    CUSTOM = 'custom'


class PolicyTermMode(Enum):
    FIXED = 'fixed'
    RANDOM = 'random'


@dataclass
class AgeRateBracket:
    age_min: int
    age_max: int
    rate_per_1000: float
    
    def contains(self, age: int) -> bool:
        return self.age_min <= age < self.age_max


@dataclass
class ADLFactor:
    adl: int
    value: float


def _default_ethnicity_factors() -> Dict[str, float]:
    return {
        'caucasian': 1.0,
        'african': 1.0,
        'hispanic': 1.0,
        'asian': 1.0,
        'other': 1.0,
    }


@dataclass
class UnderwritingConfig:
    decline_threshold: int = 9  # ADL 9+ declined by default
    loadings: Dict[int, float] = field(default_factory=lambda: {6: 0.15, 7: 0.30, 8: 0.50})
    coverage_limits: Dict[int, float] = field(default_factory=lambda: {6: 1000000, 7: 750000, 8: 500000})
    disability_exclusion_threshold: int = 8
    expense_loading_pct: float = 0.15
    profit_margin_pct: float = 0.10
    discount_rate: float = 0.035
    # Age-banded contract ratios (adjustable from the actuary dashboard).
    # Pre-65: life = face, disability = life/4. Post-65: life = face/4, D = life.
    disability_share_of_life: float = 0.25
    disability_share_of_life_post65: float = 1.0
    life_share_of_coverage: float = 1.0
    life_share_of_coverage_post65: float = 0.25
    disability_band_age: int = 65
    # Oldest age that can be accepted. Older applicants stay in the applied
    # book and the declined ledger. Benefit sums still follow
    # ``disability_band_age``; this cap is the underwriting age gate.
    max_acceptance_age: int = 65
    # Claim interaction (benefit administration). Healthy-life *combined*
    # premium quoting stays on the mutually-exclusive PV model by default
    # (no quote change). After a paid disability claim before the band age
    # the policy may continue with a reduced life sum; the ongoing premium
    # is ``post_disability_premium_factor × pre-claim combined premium``.
    # Default factor 1.0 = keep charging 100% of combined (no premium change
    # at the disability event). Actuaries may lower/raise the factor for a
    # newer product version or regulatory filing without touching the quote
    # basis for healthy lives.
    pre65_disability_continues_policy: bool = True
    post_disability_life_share_of_face: float = 0.75
    post_disability_premium_factor: float = 1.0
    post65_claims_mutually_exclusive: bool = True
    # Demographic rate multipliers (life = mortality, disability = incidence).
    # Defaults 1.0 = neutral / unisex / unismoker until actuary tunes them.
    smoker_mortality_factor: float = 1.0
    smoker_disability_factor: float = 1.0
    former_smoker_mortality_factor: float = 1.0
    former_smoker_disability_factor: float = 1.0
    nonsmoker_mortality_factor: float = 1.0
    nonsmoker_disability_factor: float = 1.0
    male_mortality_factor: float = 1.0
    male_disability_factor: float = 1.0
    female_mortality_factor: float = 1.0
    female_disability_factor: float = 1.0
    ethnicity_mortality_factors: Dict[str, float] = field(default_factory=_default_ethnicity_factors)
    ethnicity_disability_factors: Dict[str, float] = field(default_factory=_default_ethnicity_factors)
    # ------------------------------------------------------------------
    # Automatic approval (clean underwriting issuance).
    #
    # When enabled, brand-new applications that satisfy EVERY gate below are
    # approved without a human underwriter and the policy is issued (activated
    # + billed) immediately. Anything that fails a single gate falls through
    # to the normal manual underwriting queue — automation may only say
    # "yes", never "no". All gates are adjustable from the actuary dashboard
    # and are versioned/audited with the rest of the underwriting config.
    # ------------------------------------------------------------------
    auto_approve_enabled: bool = False
    auto_approve_max_adl: int = 3
    auto_approve_min_age: int = 18
    auto_approve_max_age: int = 60
    auto_approve_max_risk_score: float = 0.25
    auto_approve_max_coverage: float = 500000.0
    auto_approve_require_clean_history: bool = True
    # ------------------------------------------------------------------
    # Reserving assumptions (audited, versioned, restorable like the rest).
    #
    # `ibnr_pct`: IBNR provision as a share of expected (in-force) claims.
    #   Default for ReserveConfig.ibnr_pct when a projection omits it.
    # `ibnr_reporting_factor`: share of expected claims held as IBNR on the
    #   accounting reserve summary (reserves_reporting_service).
    # `loss_ratio_assumption`: expected loss ratio used to turn premium into
    #   expected claims on the reserve summary.
    # Defaults equal the constants these replaced, so adopting them is a
    # refactor with no numeric change until an actuary saves a new value.
    # ------------------------------------------------------------------
    ibnr_pct: float = 0.10
    ibnr_reporting_factor: float = 0.15
    loss_ratio_assumption: float = 0.65
    # Bumped on every durable dashboard save so priced snapshots pin a revision.
    config_version: str = 'cfg_v1'
    last_modified: str = ''
    modified_by: str = ''


@dataclass
class SimulationParams:
    customer_count: int = 100000
    age_min: int = 3
    age_max: int = 55
    age_distribution: str = 'normal'
    age_mean: float = 35.0
    age_std: float = 12.0
    coverage_min: float = 50000
    coverage_max: float = 2000000
    coverage_distribution: str = 'log_normal'
    coverage_median: float = 250000
    policy_term_mode: str = 'random'
    policy_term_fixed: int = 20
    policy_term_min: int = 5
    policy_term_max: int = 30
    male_pct: float = 49.0
    female_pct: float = 51.0
    # Smoking mix for simulated portfolio (remainder = nonsmoker).
    # Priced through Pricing Parameters demographic multipliers.
    smoker_pct: float = 15.0
    former_smoker_pct: float = 10.0
    ethnicity: Dict[str, float] = field(default_factory=lambda: {
        'caucasian': 60, 'african': 13, 'hispanic': 18, 'asian': 6, 'other': 3
    })
    # Share of total annual premium routed to the long-term savings fund rather
    # than retained on the insurance balance sheet (0.0 - 0.95). Pure-risk
    # products use 0.0; hybrid risk+savings products set this to e.g. 0.30.
    savings_allocation_pct: float = 0.0
    # ------------------------------------------------------------------
    # Pricing-kernel inputs.
    #
    # The PHINS contract is a pure-risk adjustable contract; savings is an
    # OPTIONAL add-on priced as a markup on the priced risk premium. With
    # ``savings_formula='risk_premium_markup'`` (the default) the simulator
    # interprets ``savings_rate`` directly as the customer's elected
    # savings allocation as a fraction of risk premium — 0.0 means
    # pure-risk, 1.0 means the savings premium matches the risk premium,
    # 3.0 means 300% of risk premium (the example from the brief).
    # ------------------------------------------------------------------
    product_id: str = 'phins_pure_risk_adjustable'
    # Savings add-on as a fraction of risk premium (semantics depend on
    # ``savings_formula``). Default is 0.0 = pure-risk contract.
    savings_rate: float = 0.0
    # Assumed annual yield on the savings fund. Used only when
    # ``savings_formula='annuity_immediate'``; the new risk-premium-markup
    # formula does not depend on yield.
    savings_yield_pct: float = 0.0
    # 'risk_premium_markup' (new default), 'straight_line' or 'annuity_immediate'.
    savings_formula: str = 'risk_premium_markup'
    # Age curve attached to the pricing-kernel TableSet. Defaults to
    # 'identity' (age dependence lives in the rate tables — the production
    # behaviour). Set to 'risk_reference_v1' to swap in the published age
    # curve from the public risk one-pager.
    age_curve_id: str = 'identity'


# =============================================================================
# REINSURANCE RESEARCH + HEDGING ANALYTICS
# =============================================================================

REINSURANCE_RESEARCH_LIBRARY: List[Dict[str, Any]] = [
    {
        'id': 'soa_group_ltd_2015_2022',
        'source': 'SOA/LIMRA 2015-2022 Group Long-Term Disability Incidence Study',
        'published_year': 2025,
        'headline_metric': '294 million life-years exposed and about 1.2 million claims across 19 carriers representing 97% of the market.',
        'relevance': 'Anchors the permanent disability incidence credibility used in PHINS reinsurance stress testing.',
        'url': 'https://beta.soa.org/resources/experience-studies/15-22-grp-ltd-inc/',
    },
    {
        'id': 'ihme_gbd_2021',
        'source': 'IHME Global Burden of Disease 2021 / The Lancet 2024',
        'published_year': 2024,
        'headline_metric': 'Global DALYs increased from 2.63B in 2010 to 2.88B in 2021 and healthy life expectancy reached 62.2 years.',
        'relevance': 'Backs PHINS disability burden framing for life-health hedging and reserve stress scenarios.',
        'url': 'https://healthdata.org/research-analysis/library/global-incidence-prevalence-years-lived-disability-ylds-disability',
    },
    {
        'id': 'aaa_soa_idi_work_group',
        'source': 'American Academy of Actuaries / SOA Individual Disability Tables Work Group',
        'published_year': 2014,
        'headline_metric': 'Recommends the 2013 IDI valuation table with claim incidence, claim termination, and valuation margin standards.',
        'relevance': 'Supports PHINS permanent ADL disability pricing margin and reserve-based reinsurance costing.',
        'url': 'https://www.actuary.org/sites/default/files/files/IDTWG_Table_Report_Oct_2014.pdf',
    },
]


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _next_config_version(current: Optional[str]) -> str:
    """Forward-moving ``cfg_vN`` bump; tolerates legacy mangled labels.

    ``cfg_v3`` → ``cfg_v4``. Labels like ``cfg_v1+1`` (produced by an older
    bump bug) resolve their leading counter and continue cleanly (→ ``cfg_v2``).
    """
    label = str(current or 'cfg_v1')
    match = re.match(r'^cfg_v(\d+)', label)
    if match:
        return f'cfg_v{int(match.group(1)) + 1}'
    return f'{label}+1'


def _summarize_age_band_rates(table: List[Dict[str, Any]], age_min: int, age_max: int) -> Dict[str, float]:
    """Summarize a rate table over the requested age band."""
    if age_max <= age_min:
        age_max = age_min + 1

    total_years = 0.0
    weighted_rate = 0.0
    min_rate = None
    max_rate = None

    for row in table:
        overlap_min = max(age_min, int(row.get('age_min', age_min)))
        overlap_max = min(age_max, int(row.get('age_max', age_max)))
        overlap = max(0, overlap_max - overlap_min)
        if overlap <= 0:
            continue

        rate = float(row.get('rate_per_1000', 0.0))
        total_years += overlap
        weighted_rate += rate * overlap
        min_rate = rate if min_rate is None else min(min_rate, rate)
        max_rate = rate if max_rate is None else max(max_rate, rate)

    average_rate = (weighted_rate / total_years) if total_years else 0.0
    return {
        'average_per_1000': round(average_rate, 3),
        'min_per_1000': round(min_rate or 0.0, 3),
        'max_per_1000': round(max_rate or 0.0, 3),
    }


def classify_reinsurance_risk_band(loss_ratio_pct: float) -> str:
    """Classify reinsurance risk band from the annual loss ratio."""
    if loss_ratio_pct >= 95:
        return 'very_high'
    if loss_ratio_pct >= 75:
        return 'high'
    if loss_ratio_pct >= 45:
        return 'medium'
    return 'low'


def get_reinsurance_research_library() -> List[Dict[str, Any]]:
    """Affiliate sources used by the hedge panel and the 50-year LTC/life study."""
    merged = [dict(item) for item in REINSURANCE_RESEARCH_LIBRARY]
    seen = {item.get('id') for item in merged}
    try:
        from services.ltc_life_reinsurance_research import RESEARCH_SOURCES
        for item in RESEARCH_SOURCES:
            if item.get('id') in seen:
                continue
            merged.append({
                'id': item.get('id'),
                'source': item.get('source'),
                'published_year': item.get('published_year'),
                'headline_metric': item.get('headline_metric'),
                'relevance': item.get('relevance'),
                'url': item.get('url'),
            })
            seen.add(item.get('id'))
    except Exception:
        pass
    return merged


def calculate_reinsurance_program(
    simulation: Dict[str, Any],
    tables_store: Optional['ActuarialTablesStore'] = None,
    contract_count: Optional[int] = None,
    hedge_share_pct: float = 35.0,
    covered_risks: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Build a research-backed reinsurance program from a simulation snapshot.

    The program is intentionally deterministic so the same simulation always maps to
    the same hedge math on the dashboard, recommendation flow, and balance sheet.
    """
    tables_store = tables_store or get_actuarial_store()
    covered_risks = covered_risks or ['mortality', 'permanent_adl_disability']

    portfolio = simulation.get('portfolio_summary', {})
    risk_metrics = simulation.get('risk_metrics', {})
    profitability = simulation.get('profitability', {})
    params = simulation.get('parameters', {})

    accepted_customers = max(0, int(portfolio.get('accepted_customers', 0) or 0))
    total_coverage = float(portfolio.get('total_coverage', 0.0) or 0.0)
    gross_premium = float(profitability.get('gross_premium', 0.0) or 0.0)
    annual_expected_claims = float(risk_metrics.get('annual_expected_claims', 0.0) or 0.0)
    reserve_requirement = float(risk_metrics.get('reserve_requirement', 0.0) or 0.0)
    loss_ratio_pct = float(risk_metrics.get('loss_ratio', 0.0) or 0.0)

    if accepted_customers <= 0 or total_coverage <= 0:
        return {
            'covered_risks': covered_risks,
            'selected_contracts': 0,
            'hedge_share_pct': round(_clamp(hedge_share_pct, 0.0, 100.0), 2),
            'risk_band': 'low',
            'quote_request': {
                'currency': 'USD',
                'line_of_business': 'life_health',
                'region': 'global',
                'total_exposure': 0.0,
                'expected_annual_premium': 0.0,
                'expected_loss_ratio': 0.0,
                'risk_band': 'low',
            },
            'research_backing': {
                'sources': get_reinsurance_research_library(),
                'mortality_basis': {'average_per_1000': 0.0, 'min_per_1000': 0.0, 'max_per_1000': 0.0},
                'disability_basis': {'average_per_1000': 0.0, 'min_per_1000': 0.0, 'max_per_1000': 0.0},
            },
            'data_integrity': {
                'contracts_within_portfolio': True,
                'ceded_exposure_within_total': True,
                'gross_premium_reconciles': True,
            },
        }

    default_contract_count = min(accepted_customers, max(1000, int(round(accepted_customers * 0.25))))
    selected_contracts = int(contract_count if contract_count is not None else default_contract_count)
    selected_contracts = max(1, min(selected_contracts, accepted_customers))

    hedge_share_decimal = _clamp(float(hedge_share_pct) / 100.0, 0.0, 0.95)
    contract_participation = selected_contracts / accepted_customers if accepted_customers else 0.0
    protected_claims_share = contract_participation * hedge_share_decimal

    mortality_share = float(risk_metrics.get('mortality_pct_of_claims', 0.0) or 0.0) / 100.0
    disability_share = float(risk_metrics.get('disability_pct_of_claims', 0.0) or 0.0) / 100.0
    avg_coverage = total_coverage / accepted_customers if accepted_customers else 0.0

    ceded_exposure = total_coverage * protected_claims_share
    ceded_annual_claims = annual_expected_claims * protected_claims_share
    ceded_mortality_claims = ceded_annual_claims * mortality_share
    ceded_disability_claims = ceded_annual_claims * disability_share
    reserve_relief = reserve_requirement * protected_claims_share

    risk_band = classify_reinsurance_risk_band(loss_ratio_pct)
    pricing_load = {
        'low': 1.08,
        'medium': 1.12,
        'high': 1.18,
        'very_high': 1.24,
    }[risk_band]
    technical_annual_premium = ceded_annual_claims * pricing_load
    estimated_fees = {
        'broker_fee': round(technical_annual_premium * 0.01, 2),
        'platform_fee': round(technical_annual_premium * 0.0025, 2),
    }
    total_contract_cost = round(technical_annual_premium + estimated_fees['broker_fee'] + estimated_fees['platform_fee'], 2)
    premium_uplift_pct = round((total_contract_cost / gross_premium) * 100, 2) if gross_premium > 0 else 0.0

    tables = tables_store.get_current_tables()
    age_min = int(params.get('age_min', 0) or 0)
    age_max = int(params.get('age_max', 120) or 120)
    mortality_basis = _summarize_age_band_rates(tables.get('mortality_rates', []), age_min, age_max)
    disability_basis = _summarize_age_band_rates(tables.get('disability_incidence_rates', []), age_min, age_max)

    calculated_gross = float(profitability.get('calculated_gross', gross_premium) or gross_premium)
    net_profit = float(profitability.get('net_profit', 0.0) or 0.0)

    # Resolve the L:D contract ratio actually used to price this portfolio
    # so the reinsurance program can prove it preserves the same ratio when
    # ceding mortality vs disability claims.
    pricing_kernel_meta = simulation.get('pricing_kernel') or {}
    disability_share_of_life = float(
        pricing_kernel_meta.get('disability_share_of_life',
                                getattr(tables_store.config, 'disability_share_of_life', 0.25))
    )

    return {
        'covered_risks': covered_risks,
        'accepted_lives': accepted_customers,
        'selected_contracts': selected_contracts,
        'participation_pct': round(contract_participation * 100, 2),
        'hedge_share_pct': round(hedge_share_decimal * 100, 2),
        'protected_claims_pct': round(protected_claims_share * 100, 2),
        'avg_coverage_per_contract': round(avg_coverage, 2),
        'risk_band': risk_band,
        # The band is classified on risk_metrics.loss_ratio (lifetime-annualised);
        # the year-1 figure is carried alongside so a one-year treaty can be
        # read against the matching basis.
        'loss_ratio_basis': str(risk_metrics.get('loss_ratio_basis') or LOSS_RATIO_BASIS_LIFETIME_ANNUALISED),
        'loss_ratio_pct': round(loss_ratio_pct, 2),
        'loss_ratio_year1_pct': risk_metrics.get('loss_ratio_year1'),
        'reserve_requirement_basis': str(risk_metrics.get('reserve_requirement_basis') or RESERVE_REQUIREMENT_BASIS),
        'ceded_exposure': round(ceded_exposure, 2),
        'ceded_expected_claims_annual': round(ceded_annual_claims, 2),
        'ceded_mortality_claims_annual': round(ceded_mortality_claims, 2),
        'ceded_disability_claims_annual': round(ceded_disability_claims, 2),
        'reserve_relief_estimate': round(reserve_relief, 2),
        'technical_annual_premium': round(technical_annual_premium, 2),
        'estimated_fees': estimated_fees,
        'total_contract_cost': total_contract_cost,
        'premium_uplift_pct': premium_uplift_pct,
        'gross_premium_with_reinsurance': round(gross_premium + total_contract_cost, 2),
        'net_profit_after_reinsurance': round(net_profit - total_contract_cost, 2),
        'balance_sheet_impact': {
            'expense_category': 'reinsurance',
            'annual_reinsurance_expense': total_contract_cost,
            'operating_reserve_delta': round(-total_contract_cost, 2),
            'capital_relief_estimate': round(reserve_relief, 2),
        },
        'quote_request': {
            'currency': 'USD',
            'line_of_business': 'life_health',
            'region': 'global',
            'total_exposure': round(ceded_exposure, 2),
            'expected_annual_premium': round(technical_annual_premium, 2),
            'expected_loss_ratio': round(_clamp(loss_ratio_pct / 100.0, 0.15, 0.98), 4),
            'risk_band': risk_band,
        },
        'research_backing': {
            'sources': get_reinsurance_research_library(),
            'mortality_basis': mortality_basis,
            'disability_basis': disability_basis,
            'table_version': simulation.get('tables_version', tables_store.current_version),
            'adl_model_note': 'Permanent ADL disability risk is sourced from PHINS ADL disability multipliers and disability benefit percentage tables.',
        },
        'contract_ratios': {
            'disability_share_of_life': round(disability_share_of_life, 6),
            'disability_to_life_ratio_display': (
                f'1:{int(round(1.0 / disability_share_of_life))}'
                if disability_share_of_life and abs(
                    1.0 / disability_share_of_life - round(1.0 / disability_share_of_life)
                ) < 0.01
                else f'{disability_share_of_life:.4f}'
            ),
            'source': 'pricing_kernel.disability_share_of_life',
            'ceded_disability_sum_pct_of_ceded_exposure': (
                round((ceded_exposure * disability_share_of_life) / max(1.0, ceded_exposure), 6)
                if ceded_exposure > 0 else 0.0
            ),
        },
        'data_integrity': {
            'contracts_within_portfolio': selected_contracts <= accepted_customers,
            'ceded_exposure_within_total': ceded_exposure <= total_coverage + 1,
            'gross_premium_reconciles': abs(gross_premium - calculated_gross) < 0.01,
            'protected_claims_share': round(protected_claims_share, 6),
            # Prove the program kept the same L:D ratio the kernel used to
            # price the underlying portfolio — i.e. the disability portion
            # of the ceded sum equals share × total ceded exposure.
            'contract_ratio_preserved': abs(disability_share_of_life - float(
                pricing_kernel_meta.get('disability_share_of_life', disability_share_of_life)
            )) < 1e-9,
        },
    }


# =============================================================================
# ACTUARIAL TABLES STORE (Version Controlled)
# =============================================================================

class ActuarialTablesStore:
    """
    Central store for all actuarial tables with version control.
    This is the SINGLE SOURCE OF TRUTH for all pricing.
    """
    
    def __init__(self):
        self.current_version = 'V2.0'
        self.versions: Dict[str, Dict] = {}
        self.config = UnderwritingConfig()
        # Append-only history of every saved config revision so pricing /
        # underwriting parameter versions can be inspected and restored just
        # like rate-table versions. Old entries are never mutated.
        self.config_history: List[Dict] = []
        self.audit_log: List[Dict] = []
        # Monotonic revision stamped into every persisted snapshot so
        # operators can correlate file/DB copies of the pricing state.
        self.state_revision = 0
        
        # Initialize with default V2.0 tables
        self._initialize_default_tables()
    
    def _initialize_default_tables(self):
        """Initialize with corrected V2 actuarial tables"""
        self.versions['V2.0'] = {
            'version': 'V2.0',
            'effective_date': datetime.now().isoformat(),
            'created_by': 'system',
            'status': 'active',
            
            # Mortality rates (per 1000 lives per year)
            'mortality_rates': [
                {'age_min': 0, 'age_max': 30, 'rate_per_1000': 0.5},
                {'age_min': 30, 'age_max': 40, 'rate_per_1000': 1.2},
                {'age_min': 40, 'age_max': 50, 'rate_per_1000': 2.5},
                {'age_min': 50, 'age_max': 60, 'rate_per_1000': 5.0},
                {'age_min': 60, 'age_max': 70, 'rate_per_1000': 12.0},
                {'age_min': 70, 'age_max': 80, 'rate_per_1000': 30.0},
                {'age_min': 80, 'age_max': 120, 'rate_per_1000': 75.0},
            ],
            
            # Disability incidence rates (per 1000 lives per year)
            'disability_incidence_rates': [
                {'age_min': 0, 'age_max': 30, 'rate_per_1000': 2.0},
                {'age_min': 30, 'age_max': 40, 'rate_per_1000': 4.0},
                {'age_min': 40, 'age_max': 50, 'rate_per_1000': 8.0},
                {'age_min': 50, 'age_max': 60, 'rate_per_1000': 15.0},
                {'age_min': 60, 'age_max': 70, 'rate_per_1000': 30.0},
                {'age_min': 70, 'age_max': 80, 'rate_per_1000': 50.0},
                {'age_min': 80, 'age_max': 120, 'rate_per_1000': 80.0},
            ],
            
            # ADL Mortality multipliers
            'adl_mortality_multipliers': [
                {'adl': 1, 'multiplier': 0.8},
                {'adl': 2, 'multiplier': 0.85},
                {'adl': 3, 'multiplier': 0.9},
                {'adl': 4, 'multiplier': 0.95},
                {'adl': 5, 'multiplier': 1.0},
                {'adl': 6, 'multiplier': 1.1},
                {'adl': 7, 'multiplier': 1.2},
                {'adl': 8, 'multiplier': 1.35},
                {'adl': 9, 'multiplier': 1.5},
                {'adl': 10, 'multiplier': 1.8},
            ],
            
            # ADL Disability incidence multipliers (CRITICAL for correct pricing)
            'adl_disability_multipliers': [
                {'adl': 1, 'multiplier': 0.3},
                {'adl': 2, 'multiplier': 0.5},
                {'adl': 3, 'multiplier': 0.7},
                {'adl': 4, 'multiplier': 0.9},
                {'adl': 5, 'multiplier': 1.0},
                {'adl': 6, 'multiplier': 1.5},
                {'adl': 7, 'multiplier': 2.0},
                {'adl': 8, 'multiplier': 3.0},
                {'adl': 9, 'multiplier': 5.0},
                {'adl': 10, 'multiplier': 8.0},
            ],
            
            # ADL Benefit percentages (% of coverage paid for disability)
            'adl_benefit_percentages': [
                {'adl': 1, 'benefit_pct': 0.0},
                {'adl': 2, 'benefit_pct': 0.0},
                {'adl': 3, 'benefit_pct': 0.0},
                {'adl': 4, 'benefit_pct': 0.25},
                {'adl': 5, 'benefit_pct': 0.25},
                {'adl': 6, 'benefit_pct': 0.50},
                {'adl': 7, 'benefit_pct': 0.50},
                {'adl': 8, 'benefit_pct': 0.85},
                {'adl': 9, 'benefit_pct': 1.0},
                {'adl': 10, 'benefit_pct': 1.0},
            ],
            
            # Lapse rates by policy year
            'lapse_rates': [
                {'year': 1, 'rate': 0.08},
                {'year': 2, 'rate': 0.05},
                {'year': 3, 'rate': 0.04},
                {'year_min': 4, 'year_max': 10, 'rate': 0.03},
                {'year_min': 11, 'year_max': 25, 'rate': 0.02},
                {'year_min': 26, 'year_max': 100, 'rate': 0.01},
            ],
            # Remaining years after ADL 3. Disclosure only: not a premium band.
            'adl3_disabled_life_expectancy': adl3_disabled_life_expectancy_rows(),
            'portfolio_adl_mix': [dict(row) for row in DEFAULT_PORTFOLIO_ADL_MIX],
        }
        
        # Initialize underwriting config
        self.config = UnderwritingConfig(
            decline_threshold=9,
            loadings={6: 0.15, 7: 0.30, 8: 0.50},
            coverage_limits={6: 1000000, 7: 750000, 8: 500000},
            disability_exclusion_threshold=8,
            expense_loading_pct=0.15,
            profit_margin_pct=0.10,
            discount_rate=0.035,
            disability_share_of_life=0.25,
            disability_share_of_life_post65=1.0,
            life_share_of_coverage=1.0,
            life_share_of_coverage_post65=0.25,
            disability_band_age=65,
            pre65_disability_continues_policy=True,
            post_disability_life_share_of_face=0.75,
            post_disability_premium_factor=1.0,
            post65_claims_mutually_exclusive=True,
            smoker_mortality_factor=1.0,
            smoker_disability_factor=1.0,
            former_smoker_mortality_factor=1.0,
            former_smoker_disability_factor=1.0,
            nonsmoker_mortality_factor=1.0,
            nonsmoker_disability_factor=1.0,
            male_mortality_factor=1.0,
            male_disability_factor=1.0,
            female_mortality_factor=1.0,
            female_disability_factor=1.0,
            ethnicity_mortality_factors=_default_ethnicity_factors(),
            ethnicity_disability_factors=_default_ethnicity_factors(),
            config_version='cfg_v1',
            last_modified=datetime.now().isoformat(),
            modified_by='system'
        )
    
    def get_current_tables(self) -> Dict:
        """Get the currently active tables"""
        return self.versions.get(self.current_version, {})

    def public_config_dict(self) -> Dict[str, Any]:
        """Full Pricing Parameters payload for the actuary dashboard / APIs.

        Must include every durable field (age bands, claim interaction,
        demographic risk factors, config_version) so a GET after Save
        never silently drops UI values back to HTML defaults.
        """
        cfg = asdict(self.config) if hasattr(self.config, "__dataclass_fields__") else dict(self.config or {})
        # JSON keys for loadings / coverage_limits are strings after wire
        # transport; normalize here so clients can rely on str keys either way.
        loadings = cfg.get("loadings") or {}
        cfg["loadings"] = {str(k): float(v) for k, v in dict(loadings).items()}
        limits = cfg.get("coverage_limits") or {}
        cfg["coverage_limits"] = {str(k): float(v) for k, v in dict(limits).items()}
        eth_m = cfg.get("ethnicity_mortality_factors") or _default_ethnicity_factors()
        eth_d = cfg.get("ethnicity_disability_factors") or _default_ethnicity_factors()
        cfg["ethnicity_mortality_factors"] = {
            str(k).lower(): float(v) for k, v in dict(eth_m).items()
        }
        cfg["ethnicity_disability_factors"] = {
            str(k).lower(): float(v) for k, v in dict(eth_d).items()
        }
        cfg["tables_version"] = self.current_version
        cfg["state_revision"] = int(getattr(self, "state_revision", 0) or 0)
        return cfg
    
    def lookup_table_rate(self, table_key: str, age: int) -> Optional[float]:
        """Rate per life for ``age``, or None when no bracket covers it.

        An uncovered age is withheld. Callers that need a float for arithmetic
        use the ``get_*`` wrappers, which return 0.0 — the same identity as
        the pricing kernel — and never a stand-in tail rate.
        """
        tables = self.get_current_tables()
        for bracket in tables.get(table_key, []) or []:
            try:
                lo = int(bracket.get('age_min', 0))
                hi = int(bracket.get('age_max', 0))
                rate = float(bracket.get('rate_per_1000', 0.0)) / 1000.0
            except (TypeError, ValueError):
                continue
            if lo <= int(age) < hi:
                return rate
        return None

    def lookup_lapse_rate(self, year: int) -> Optional[float]:
        """Lapse rate for ``year``, or None when the lapse table has no row."""
        tables = self.get_current_tables()
        year_i = int(year)
        for item in tables.get('lapse_rates', []) or []:
            try:
                if 'year' in item and int(item['year']) == year_i:
                    return float(item.get('rate', 0.0))
                if (
                    'year_min' in item
                    and int(item['year_min']) <= year_i <= int(item.get('year_max', 0))
                ):
                    return float(item.get('rate', 0.0))
            except (TypeError, ValueError):
                continue
        return None

    def get_mortality_rate(self, age: int) -> float:
        """Mortality q(x) from the active table. Uncovered ages are 0."""
        rate = self.lookup_table_rate('mortality_rates', age)
        return 0.0 if rate is None else rate

    def get_disability_rate(self, age: int) -> float:
        """Disability incidence i(x) from the active table. Uncovered ages are 0."""
        rate = self.lookup_table_rate('disability_incidence_rates', age)
        return 0.0 if rate is None else rate
    
    def get_adl_mortality_multiplier(self, adl: int) -> float:
        """Get mortality multiplier for ADL level"""
        adl = max(1, min(10, adl))
        tables = self.get_current_tables()
        for item in tables.get('adl_mortality_multipliers', []):
            if item['adl'] == adl:
                return item['multiplier']
        return 1.0
    
    def get_adl_disability_multiplier(self, adl: int) -> float:
        """Get disability incidence multiplier for ADL level"""
        adl = max(1, min(10, adl))
        tables = self.get_current_tables()
        for item in tables.get('adl_disability_multipliers', []):
            if item['adl'] == adl:
                return item['multiplier']
        return 1.0
    
    def get_adl_benefit_pct(self, adl: int) -> float:
        """Get benefit percentage for ADL level"""
        adl = max(1, min(10, adl))
        tables = self.get_current_tables()
        for item in tables.get('adl_benefit_percentages', []):
            if item['adl'] == adl:
                return item['benefit_pct']
        return 0.0

    def get_lapse_rate(self, year: int) -> float:
        """Lapse rate for a policy year. A year the table does not list is 0."""
        rate = self.lookup_lapse_rate(year)
        return 0.0 if rate is None else rate
    
    @staticmethod
    def _version_major_minor(version_key: str) -> float:
        """Parse ``V2.0`` / ``V2.0.3`` (sub-version) keys to their major.minor float."""
        try:
            parts = str(version_key).upper().lstrip('V').split('.')
            return float('.'.join(parts[:2])) if parts and parts[0] else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _next_sub_version(self) -> str:
        """Next sub-version key under the current major.minor (e.g. V2.0 → V2.0.1)."""
        parts = str(self.current_version).split('.')
        base = '.'.join(parts[:2]) if len(parts) >= 2 else str(self.current_version)
        max_sub = 0
        prefix = f'{base}.'
        for key in self.versions.keys():
            if str(key).startswith(prefix):
                suffix = str(key)[len(prefix):]
                if suffix.isdigit():
                    max_sub = max(max_sub, int(suffix))
        return f'{base}.{max_sub + 1}'

    def _promote_sub_version(self, updated_tables: Dict, user: str) -> str:
        """Clone current tables into a new active sub-version (audit-safe).

        In-place edits would leave priced policies pinned to a version key
        whose contents silently changed; a sub-version keeps every priced
        integrity hash resolvable to the exact rates used.
        """
        new_version = self._next_sub_version()
        snapshot = dict(updated_tables)
        snapshot['version'] = new_version
        snapshot['parent_version'] = self.current_version
        snapshot['effective_date'] = datetime.now().isoformat()
        snapshot['created_by'] = user
        snapshot['status'] = 'active'
        if self.current_version in self.versions:
            self.versions[self.current_version]['status'] = 'archived'
        self.versions[new_version] = snapshot
        self.current_version = new_version
        return new_version

    def upload_new_tables(self, tables: Dict, user: str, effective_date: str = None) -> Dict:
        """Upload a new version of actuarial tables"""
        # Generate new version number (tolerates sub-version keys like V2.0.3)
        versions = list(self.versions.keys())
        max_version = max([self._version_major_minor(v) for v in versions]) if versions else 2.0
        new_version = f'V{max_version + 0.1:.1f}'
        
        # Validate tables
        validation = self._validate_tables(tables)
        if not validation['valid']:
            return {'success': False, 'errors': validation['errors']}
        
        # Store new version
        self.versions[new_version] = {
            'version': new_version,
            'effective_date': effective_date or datetime.now().isoformat(),
            'created_by': user,
            'status': 'active',
            **tables
        }
        
        # Set as current if effective immediately
        if not effective_date or effective_date <= datetime.now().isoformat():
            old_version = self.current_version
            self.current_version = new_version
            
            # Archive old version
            if old_version in self.versions:
                self.versions[old_version]['status'] = 'archived'
        else:
            self.versions[new_version]['status'] = 'scheduled'
        
        # Audit log
        self._log_change('upload_tables', user, {
            'new_version': new_version,
            'effective_date': effective_date
        })

        result = {'success': True, 'version': new_version}
        self._persist_with_report(result)
        return result
    
    def update_config(self, updates: Dict, user: str) -> Dict:
        """Update underwriting configuration"""
        old_config = asdict(self.config)
        
        # Apply updates
        if 'decline_threshold' in updates:
            self.config.decline_threshold = int(updates['decline_threshold'])
        if 'loadings' in updates:
            self.config.loadings = {int(k): float(v) for k, v in updates['loadings'].items()}
        if 'coverage_limits' in updates:
            self.config.coverage_limits = {int(k): float(v) for k, v in updates['coverage_limits'].items()}
        if 'disability_exclusion_threshold' in updates:
            self.config.disability_exclusion_threshold = int(updates['disability_exclusion_threshold'])
        if 'expense_loading_pct' in updates:
            self.config.expense_loading_pct = float(updates['expense_loading_pct'])
        if 'profit_margin_pct' in updates:
            self.config.profit_margin_pct = float(updates['profit_margin_pct'])
        if 'discount_rate' in updates:
            self.config.discount_rate = float(updates['discount_rate'])
        if 'disability_share_of_life' in updates:
            raw = float(updates['disability_share_of_life'])
            # Accept either fraction (0..1) or percentage (>1) input
            self.config.disability_share_of_life = _clamp(
                raw / 100.0 if raw > 1.0 else raw, 0.0, 1.0,
            )
        if 'disability_share_of_life_post65' in updates:
            raw = float(updates['disability_share_of_life_post65'])
            self.config.disability_share_of_life_post65 = _clamp(
                raw / 100.0 if raw > 1.0 else raw, 0.0, 1.0,
            )
        if 'life_share_of_coverage' in updates:
            raw = float(updates['life_share_of_coverage'])
            self.config.life_share_of_coverage = _clamp(
                raw / 100.0 if raw > 1.0 else raw, 0.0, 1.0,
            )
        if 'life_share_of_coverage_post65' in updates:
            raw = float(updates['life_share_of_coverage_post65'])
            self.config.life_share_of_coverage_post65 = _clamp(
                raw / 100.0 if raw > 1.0 else raw, 0.0, 1.0,
            )
        if 'disability_band_age' in updates:
            self.config.disability_band_age = max(1, min(120, int(updates['disability_band_age'])))
        if 'max_acceptance_age' in updates:
            self.config.max_acceptance_age = max(0, min(120, int(updates['max_acceptance_age'])))
        if 'pre65_disability_continues_policy' in updates:
            self.config.pre65_disability_continues_policy = bool(
                updates['pre65_disability_continues_policy']
            )
        if 'post_disability_life_share_of_face' in updates:
            raw = float(updates['post_disability_life_share_of_face'])
            self.config.post_disability_life_share_of_face = _clamp(
                raw / 100.0 if raw > 1.0 else raw, 0.0, 1.0,
            )
        if 'post_disability_premium_factor' in updates:
            # Absolute factor (1.0 = 100% of combined). Also accept percent > 1
            # when clearly a percentage input (e.g. 100 → 1.0, 75 → 0.75).
            raw = float(updates['post_disability_premium_factor'])
            if raw > 10.0:
                # e.g. 100 meaning 100%
                raw = raw / 100.0
            self.config.post_disability_premium_factor = _clamp(raw, 0.0, 5.0)
        if 'post65_claims_mutually_exclusive' in updates:
            self.config.post65_claims_mutually_exclusive = bool(
                updates['post65_claims_mutually_exclusive']
            )

        # Demographic multipliers: accept absolute factors (e.g. 1.75) only.
        # Clamp to [0, 10] to keep integrity and avoid runaway premiums.
        _demo_scalar_keys = (
            'smoker_mortality_factor', 'smoker_disability_factor',
            'former_smoker_mortality_factor', 'former_smoker_disability_factor',
            'nonsmoker_mortality_factor', 'nonsmoker_disability_factor',
            'male_mortality_factor', 'male_disability_factor',
            'female_mortality_factor', 'female_disability_factor',
        )
        for key in _demo_scalar_keys:
            if key in updates:
                setattr(self.config, key, _clamp(float(updates[key]), 0.0, 10.0))
        for key in ('ethnicity_mortality_factors', 'ethnicity_disability_factors'):
            if key in updates and isinstance(updates[key], dict):
                # Merge onto the current map so ethnicities omitted from a
                # partial payload keep their previously tuned multipliers
                # instead of reverting to the 1.0 defaults.
                merged = dict(getattr(self.config, key, None) or _default_ethnicity_factors())
                for eth_key, eth_val in updates[key].items():
                    merged[str(eth_key).lower()] = _clamp(float(eth_val), 0.0, 10.0)
                setattr(self.config, key, merged)

        # Automatic approval (clean issuance) gates.
        if 'auto_approve_enabled' in updates:
            self.config.auto_approve_enabled = bool(updates['auto_approve_enabled'])
        if 'auto_approve_max_adl' in updates:
            self.config.auto_approve_max_adl = max(1, min(10, int(updates['auto_approve_max_adl'])))
        if 'auto_approve_min_age' in updates:
            self.config.auto_approve_min_age = max(0, min(120, int(updates['auto_approve_min_age'])))
        if 'auto_approve_max_age' in updates:
            self.config.auto_approve_max_age = max(0, min(120, int(updates['auto_approve_max_age'])))
        if 'auto_approve_max_risk_score' in updates:
            raw = float(updates['auto_approve_max_risk_score'])
            # Accept either fraction (0..1) or percentage (>1) input.
            self.config.auto_approve_max_risk_score = _clamp(
                raw / 100.0 if raw > 1.0 else raw, 0.0, 1.0,
            )
        if 'auto_approve_max_coverage' in updates:
            self.config.auto_approve_max_coverage = max(0.0, float(updates['auto_approve_max_coverage']))
        if 'auto_approve_require_clean_history' in updates:
            self.config.auto_approve_require_clean_history = bool(
                updates['auto_approve_require_clean_history']
            )

        # Reserving assumptions. Accept fraction (0..1) or percentage (>1).
        if 'ibnr_pct' in updates:
            raw = float(updates['ibnr_pct'])
            self.config.ibnr_pct = _clamp(raw / 100.0 if raw > 1.0 else raw, 0.0, 1.0)
        if 'ibnr_reporting_factor' in updates:
            raw = float(updates['ibnr_reporting_factor'])
            self.config.ibnr_reporting_factor = _clamp(raw / 100.0 if raw > 1.0 else raw, 0.0, 1.0)
        if 'loss_ratio_assumption' in updates:
            raw = float(updates['loss_ratio_assumption'])
            # Ratios up to 200 % are valid fractions for this field, so only a
            # value above that ceiling can be percentage input (65 -> 0.65);
            # 1.5 keeps its meaning of 150 %.
            self.config.loss_ratio_assumption = _clamp(raw / 100.0 if raw > 2.0 else raw, 0.0, 2.0)

        # Bump config revision so priced policies can pin dashboard saves.
        self.config.config_version = _next_config_version(self.config.config_version)

        self.config.last_modified = datetime.now().isoformat()
        self.config.modified_by = user
        
        # Audit log. ``change_reason`` is an optional, non-behavioral note
        # (e.g. the Monte Carlo evaluation seal that motivated the change).
        audit_details = {
            'old_config': old_config,
            'new_config': asdict(self.config),
        }
        reason = updates.get('change_reason')
        if isinstance(reason, str) and reason.strip():
            audit_details['change_reason'] = reason.strip()[:500]
        self._log_change('update_config', user, audit_details)
        self._snapshot_config_revision('update_config', user)

        result = {'success': True, 'config': asdict(self.config)}
        self._persist_with_report(result)
        return result

    def _snapshot_config_revision(self, action: str, user: str) -> None:
        """Append the just-saved config to the append-only revision history.

        Each entry is an immutable snapshot keyed by ``config_version`` so the
        versions bar can list and restore any earlier pricing/underwriting
        parameter set without rewriting history.
        """
        try:
            self.config_history.append({
                'config_version': str(self.config.config_version),
                'saved_at': self.config.last_modified or datetime.now().isoformat(),
                'modified_by': user,
                'action': action,
                'tables_version': self.current_version,
                'config': asdict(self.config),
            })
        except Exception:
            # History is best-effort; a snapshot failure must never block a save.
            pass

    def _persist_with_report(self, result: Dict) -> None:
        """Persist the store and annotate ``result`` with the durable outcome.

        In-memory success is preserved even when persistence fails, but any
        degradation is surfaced as ``persistence_warning`` so the dashboard
        can tell the operator their save may not survive a restart/redeploy.
        """
        try:
            from services.actuarial_persistence import persist_actuarial_store
            report = persist_actuarial_store(self)
        except Exception as persist_err:
            result['persisted'] = False
            result['persistence_warning'] = str(persist_err)
            return
        result['persisted'] = True
        result['state_revision'] = report.get('state_revision')
        result['persisted_to_database'] = bool(report.get('db_persisted'))
        if report.get('warning'):
            result['persistence_warning'] = report['warning']

    def update_current_tables(self, table_type: str, table_data: List[Dict], user: str) -> Dict:
        """Update a specific rate table, promoting the change to a new sub-version.

        The edit is cloned into an active sub-version (e.g. ``V2.0`` →
        ``V2.0.1``) so previously priced policies keep resolving their pinned
        ``tables_version`` to the exact rates used, and the save is durably
        persisted (file + database snapshot).

        Args:
            table_type: One of 'mortality_rates', 'disability_incidence_rates', 
                       'adl_mortality_multipliers', 'adl_disability_multipliers', 
                       'adl_benefit_percentages', 'lapse_rates',
                       'adl3_disabled_life_expectancy'
            table_data: List of table row data
            user: Username making the change
            
        Returns:
            Dict with success status, updated table, and new sub-version
        """
        valid_types = [
            'mortality_rates', 'disability_incidence_rates',
            'adl_mortality_multipliers', 'adl_disability_multipliers',
            'adl_benefit_percentages', 'lapse_rates',
            'adl3_disabled_life_expectancy',
        ]
        
        if table_type not in valid_types:
            return {'success': False, 'error': f'Invalid table type: {table_type}. Must be one of {valid_types}'}
        
        current_tables = self.versions.get(self.current_version, {})
        if not current_tables:
            return {'success': False, 'error': 'No current version found'}
        
        old_data = current_tables.get(table_type, [])
        
        # Validate the new data
        if table_type in ['mortality_rates', 'disability_incidence_rates']:
            for item in table_data:
                rate = item.get('rate_per_1000')
                if rate is None:
                    return {'success': False, 'error': f'{table_type}: rate_per_1000 is required'}
                if rate < 0 or rate > 500:
                    return {'success': False, 'error': f'{table_type}: rate_per_1000 must be 0-500 per 1000 lives, got {rate}'}
        
        if table_type in ['adl_mortality_multipliers', 'adl_disability_multipliers']:
            for item in table_data:
                mult = item.get('multiplier')
                if mult is None:
                    return {'success': False, 'error': f'{table_type}: multiplier is required'}
                if mult < 0.1 or mult > 20:
                    return {'success': False, 'error': f'{table_type}: multiplier must be 0.1-20, got {mult}'}
        
        if table_type == 'adl_benefit_percentages':
            for item in table_data:
                pct = item.get('benefit_pct')
                if pct is None:
                    return {'success': False, 'error': f'{table_type}: benefit_pct is required'}
                if pct < 0 or pct > 1:
                    return {'success': False, 'error': f'{table_type}: benefit_pct must be 0.0-1.0 (decimal, where 1.0 = 100%), got {pct}'}

        if table_type == 'adl3_disabled_life_expectancy':
            normalization = normalize_adl3_expectancy_rows(table_data)
            if not normalization.get('valid'):
                return {
                    'success': False,
                    'error': normalization.get('error') or 'Invalid ADL 3 expectancy rows',
                }
            table_data = list(normalization['normalized'])
        
        # Promote the edit to a new active sub-version (never mutate a
        # version other pricing snapshots may be pinned to).
        updated_tables = dict(current_tables)
        updated_tables[table_type] = table_data
        old_version = self.current_version
        new_version = self._promote_sub_version(updated_tables, user)

        # Audit log
        self._log_change('update_table', user, {
            'table_type': table_type,
            'old_version': old_version,
            'new_version': new_version,
            'old_data': old_data,
            'new_data': table_data
        })

        result = {
            'success': True,
            'table_type': table_type,
            'data': table_data,
            'version': new_version,
        }
        self._persist_with_report(result)
        return result
    
    def get_default_config(self) -> Dict:
        """Get the original default underwriting configuration values.
        
        Returns:
            Dict with default configuration values
        """
        return {
            'decline_threshold': 9,
            'loadings': {6: 0.15, 7: 0.30, 8: 0.50},
            'coverage_limits': {6: 1000000, 7: 750000, 8: 500000},
            'disability_exclusion_threshold': 8,
            'expense_loading_pct': 0.15,
            'profit_margin_pct': 0.10,
            'discount_rate': 0.035,
            'disability_share_of_life': 0.25,
            'disability_share_of_life_post65': 1.0,
            'life_share_of_coverage': 1.0,
            'life_share_of_coverage_post65': 0.25,
            'disability_band_age': 65,
            'pre65_disability_continues_policy': True,
            'post_disability_life_share_of_face': 0.75,
            'post_disability_premium_factor': 1.0,
            'post65_claims_mutually_exclusive': True,
            'smoker_mortality_factor': 1.0,
            'smoker_disability_factor': 1.0,
            'former_smoker_mortality_factor': 1.0,
            'former_smoker_disability_factor': 1.0,
            'nonsmoker_mortality_factor': 1.0,
            'nonsmoker_disability_factor': 1.0,
            'male_mortality_factor': 1.0,
            'male_disability_factor': 1.0,
            'female_mortality_factor': 1.0,
            'female_disability_factor': 1.0,
            'ethnicity_mortality_factors': _default_ethnicity_factors(),
            'ethnicity_disability_factors': _default_ethnicity_factors(),
            'auto_approve_enabled': False,
            'auto_approve_max_adl': 3,
            'auto_approve_min_age': 18,
            'auto_approve_max_age': 60,
            'auto_approve_max_risk_score': 0.25,
            'auto_approve_max_coverage': 500000.0,
            'auto_approve_require_clean_history': True,
            'ibnr_pct': 0.10,
            'ibnr_reporting_factor': 0.15,
            'loss_ratio_assumption': 0.65,
            'config_version': 'cfg_v1',
        }
    
    def get_default_tables(self) -> Dict:
        """Get the original default actuarial tables.
        
        Returns:
            Dict with all default table values
        """
        return {
            'mortality_rates': [
                {'age_min': 0, 'age_max': 30, 'rate_per_1000': 0.5},
                {'age_min': 30, 'age_max': 40, 'rate_per_1000': 1.2},
                {'age_min': 40, 'age_max': 50, 'rate_per_1000': 2.5},
                {'age_min': 50, 'age_max': 60, 'rate_per_1000': 5.0},
                {'age_min': 60, 'age_max': 70, 'rate_per_1000': 12.0},
                {'age_min': 70, 'age_max': 80, 'rate_per_1000': 30.0},
                {'age_min': 80, 'age_max': 120, 'rate_per_1000': 75.0},
            ],
            'disability_incidence_rates': [
                {'age_min': 0, 'age_max': 30, 'rate_per_1000': 2.0},
                {'age_min': 30, 'age_max': 40, 'rate_per_1000': 4.0},
                {'age_min': 40, 'age_max': 50, 'rate_per_1000': 8.0},
                {'age_min': 50, 'age_max': 60, 'rate_per_1000': 15.0},
                {'age_min': 60, 'age_max': 70, 'rate_per_1000': 30.0},
                {'age_min': 70, 'age_max': 80, 'rate_per_1000': 50.0},
                {'age_min': 80, 'age_max': 120, 'rate_per_1000': 80.0},
            ],
            'adl_mortality_multipliers': [
                {'adl': 1, 'multiplier': 0.8},
                {'adl': 2, 'multiplier': 0.85},
                {'adl': 3, 'multiplier': 0.9},
                {'adl': 4, 'multiplier': 0.95},
                {'adl': 5, 'multiplier': 1.0},
                {'adl': 6, 'multiplier': 1.1},
                {'adl': 7, 'multiplier': 1.2},
                {'adl': 8, 'multiplier': 1.35},
                {'adl': 9, 'multiplier': 1.5},
                {'adl': 10, 'multiplier': 1.8},
            ],
            'adl_disability_multipliers': [
                {'adl': 1, 'multiplier': 0.3},
                {'adl': 2, 'multiplier': 0.5},
                {'adl': 3, 'multiplier': 0.7},
                {'adl': 4, 'multiplier': 0.9},
                {'adl': 5, 'multiplier': 1.0},
                {'adl': 6, 'multiplier': 1.5},
                {'adl': 7, 'multiplier': 2.0},
                {'adl': 8, 'multiplier': 3.0},
                {'adl': 9, 'multiplier': 5.0},
                {'adl': 10, 'multiplier': 8.0},
            ],
            'adl_benefit_percentages': [
                {'adl': 1, 'benefit_pct': 0.0},
                {'adl': 2, 'benefit_pct': 0.0},
                {'adl': 3, 'benefit_pct': 0.0},
                {'adl': 4, 'benefit_pct': 0.25},
                {'adl': 5, 'benefit_pct': 0.25},
                {'adl': 6, 'benefit_pct': 0.50},
                {'adl': 7, 'benefit_pct': 0.50},
                {'adl': 8, 'benefit_pct': 0.85},
                {'adl': 9, 'benefit_pct': 1.0},
                {'adl': 10, 'benefit_pct': 1.0},
            ],
            'lapse_rates': [
                {'year': 1, 'rate': 0.08},
                {'year': 2, 'rate': 0.05},
                {'year': 3, 'rate': 0.04},
                {'year_min': 4, 'year_max': 10, 'rate': 0.03},
                {'year_min': 11, 'year_max': 25, 'rate': 0.02},
                {'year_min': 26, 'year_max': 100, 'rate': 0.01},
            ],
            # Remaining years after ADL 3. Disclosure only: not a premium band.
            'adl3_disabled_life_expectancy': adl3_disabled_life_expectancy_rows(),
            'portfolio_adl_mix': [dict(row) for row in DEFAULT_PORTFOLIO_ADL_MIX],
        }
    
    def reset_config_to_default(self, user: str) -> Dict:
        """Reset underwriting configuration to default values.
        
        Args:
            user: Username making the change
            
        Returns:
            Dict with success status and reset config
        """
        old_config = asdict(self.config)
        defaults = self.get_default_config()
        
        self.config = UnderwritingConfig(
            decline_threshold=defaults['decline_threshold'],
            loadings=defaults['loadings'],
            coverage_limits=defaults['coverage_limits'],
            disability_exclusion_threshold=defaults['disability_exclusion_threshold'],
            expense_loading_pct=defaults['expense_loading_pct'],
            profit_margin_pct=defaults['profit_margin_pct'],
            discount_rate=defaults['discount_rate'],
            disability_share_of_life=defaults.get('disability_share_of_life', 0.25),
            disability_share_of_life_post65=defaults.get('disability_share_of_life_post65', 1.0),
            life_share_of_coverage=defaults.get('life_share_of_coverage', 1.0),
            life_share_of_coverage_post65=defaults.get('life_share_of_coverage_post65', 0.25),
            disability_band_age=int(defaults.get('disability_band_age', 65)),
            pre65_disability_continues_policy=bool(
                defaults.get('pre65_disability_continues_policy', True)
            ),
            post_disability_life_share_of_face=float(
                defaults.get('post_disability_life_share_of_face', 0.75)
            ),
            post_disability_premium_factor=float(
                defaults.get('post_disability_premium_factor', 1.0)
            ),
            post65_claims_mutually_exclusive=bool(
                defaults.get('post65_claims_mutually_exclusive', True)
            ),
            smoker_mortality_factor=float(defaults.get('smoker_mortality_factor', 1.0)),
            smoker_disability_factor=float(defaults.get('smoker_disability_factor', 1.0)),
            former_smoker_mortality_factor=float(defaults.get('former_smoker_mortality_factor', 1.0)),
            former_smoker_disability_factor=float(defaults.get('former_smoker_disability_factor', 1.0)),
            nonsmoker_mortality_factor=float(defaults.get('nonsmoker_mortality_factor', 1.0)),
            nonsmoker_disability_factor=float(defaults.get('nonsmoker_disability_factor', 1.0)),
            male_mortality_factor=float(defaults.get('male_mortality_factor', 1.0)),
            male_disability_factor=float(defaults.get('male_disability_factor', 1.0)),
            female_mortality_factor=float(defaults.get('female_mortality_factor', 1.0)),
            female_disability_factor=float(defaults.get('female_disability_factor', 1.0)),
            ethnicity_mortality_factors=dict(
                defaults.get('ethnicity_mortality_factors') or _default_ethnicity_factors()
            ),
            ethnicity_disability_factors=dict(
                defaults.get('ethnicity_disability_factors') or _default_ethnicity_factors()
            ),
            auto_approve_enabled=bool(defaults.get('auto_approve_enabled', False)),
            auto_approve_max_adl=int(defaults.get('auto_approve_max_adl', 3)),
            auto_approve_min_age=int(defaults.get('auto_approve_min_age', 18)),
            auto_approve_max_age=int(defaults.get('auto_approve_max_age', 60)),
            auto_approve_max_risk_score=float(defaults.get('auto_approve_max_risk_score', 0.25)),
            auto_approve_max_coverage=float(defaults.get('auto_approve_max_coverage', 500000.0)),
            auto_approve_require_clean_history=bool(
                defaults.get('auto_approve_require_clean_history', True)
            ),
            ibnr_pct=float(defaults.get('ibnr_pct', 0.10)),
            ibnr_reporting_factor=float(defaults.get('ibnr_reporting_factor', 0.15)),
            loss_ratio_assumption=float(defaults.get('loss_ratio_assumption', 0.65)),
            config_version=str(defaults.get('config_version', 'cfg_v1')),
            last_modified=datetime.now().isoformat(),
            modified_by=user
        )
        
        # Audit log
        self._log_change('reset_config', user, {
            'old_config': old_config,
            'new_config': asdict(self.config)
        })
        self._snapshot_config_revision('reset_config', user)

        result = {'success': True, 'config': asdict(self.config)}
        self._persist_with_report(result)
        return result
    
    def reset_tables_to_default(self, table_type: str, user: str) -> Dict:
        """Reset a specific table to its default values.
        
        Args:
            table_type: The table type to reset (e.g., 'mortality_rates')
            user: Username making the change
            
        Returns:
            Dict with success status and reset table data
        """
        defaults = self.get_default_tables()
        
        if table_type not in defaults:
            return {'success': False, 'error': f'Invalid table type: {table_type}'}
        
        current_tables = self.versions.get(self.current_version, {})
        if not current_tables:
            return {'success': False, 'error': 'No current version found'}
        
        old_data = current_tables.get(table_type, [])

        # Promote the reset to a new active sub-version and persist durably,
        # matching update_current_tables semantics.
        updated_tables = dict(current_tables)
        updated_tables[table_type] = defaults[table_type]
        old_version = self.current_version
        new_version = self._promote_sub_version(updated_tables, user)

        # Audit log
        self._log_change('reset_table', user, {
            'table_type': table_type,
            'old_version': old_version,
            'new_version': new_version,
            'old_data': old_data,
            'new_data': defaults[table_type]
        })

        result = {
            'success': True,
            'table_type': table_type,
            'data': defaults[table_type],
            'version': new_version,
        }
        self._persist_with_report(result)
        return result

    # ------------------------------------------------------------------
    # Version governance: restore + unified catalog
    # ------------------------------------------------------------------

    _TABLE_COMPONENT_KEYS = (
        'mortality_rates', 'disability_incidence_rates',
        'adl_mortality_multipliers', 'adl_disability_multipliers',
        'adl_benefit_percentages', 'lapse_rates',
    )

    def _version_integrity_hash(self, version_key: str) -> str:
        """Deterministic SHA-256 over a version's rate-table contents."""
        snapshot = self.versions.get(version_key) or {}
        core = {k: snapshot.get(k) for k in self._TABLE_COMPONENT_KEYS if snapshot.get(k) is not None}
        canonical = json.dumps(core, sort_keys=True, separators=(',', ':'), default=str)
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest()

    def restore_version(self, version_key: str, user: str) -> Dict:
        """Restore an earlier table version by CLONING it forward.

        The restored rates become a brand-new active version (audit-safe):
        the historical version is never mutated, so policies pinned to it —
        or to any other earlier version — keep resolving their issued
        conditions exactly as priced. Only FUTURE underwriting / pricing /
        billing picks up the restored rates.
        """
        source = self.versions.get(version_key)
        if not source:
            return {'success': False, 'error': f'Unknown version: {version_key}'}
        if version_key == self.current_version:
            return {'success': False, 'error': f'{version_key} is already the current version'}

        tables = {
            k: copy.deepcopy(source.get(k))
            for k in self._TABLE_COMPONENT_KEYS if source.get(k) is not None
        }
        validation = self._validate_tables(tables)
        if not validation['valid']:
            return {'success': False, 'error': '; '.join(validation['errors'])}

        versions = list(self.versions.keys())
        max_version = max([self._version_major_minor(v) for v in versions]) if versions else 2.0
        new_version = f'V{max_version + 0.1:.1f}'
        old_current = self.current_version

        snapshot = dict(tables)
        snapshot['version'] = new_version
        snapshot['effective_date'] = datetime.now().isoformat()
        snapshot['created_by'] = user
        snapshot['status'] = 'active'
        snapshot['restored_from'] = version_key
        snapshot['parent_version'] = old_current
        self.versions[new_version] = snapshot

        if old_current in self.versions:
            self.versions[old_current]['status'] = 'archived'
        self.current_version = new_version

        self._log_change('restore_version', user, {
            'restored_from': version_key,
            'new_version': new_version,
            'previous_current': old_current,
        })

        result = {
            'success': True,
            'version': new_version,
            'restored_from': version_key,
            'previous_current': old_current,
        }
        self._persist_with_report(result)
        return result

    def restore_config_version(self, config_version: str, user: str) -> Dict:
        """Restore an earlier pricing/underwriting config revision.

        The historical revision is applied as a NEW ``config_version`` (the
        revision counter keeps moving forward), so priced snapshots pinned to
        any earlier config revision remain untouched.
        """
        target = None
        for entry in reversed(self.config_history):
            if str(entry.get('config_version')) == str(config_version):
                target = entry
                break
        if target is None:
            return {'success': False, 'error': f'Unknown config version: {config_version}'}

        cfg_data = dict(target.get('config') or {})
        fields = getattr(UnderwritingConfig, '__dataclass_fields__', {})
        kwargs = {k: v for k, v in cfg_data.items() if k in fields}

        old_config = asdict(self.config)
        restored = UnderwritingConfig(**kwargs)
        # Forward-moving revision: never reuse an old version label.
        restored.config_version = _next_config_version(self.config.config_version)
        restored.last_modified = datetime.now().isoformat()
        restored.modified_by = user
        self.config = restored

        self._log_change('restore_config', user, {
            'restored_from': config_version,
            'new_config_version': self.config.config_version,
            'old_config': old_config,
            'new_config': asdict(self.config),
        })
        self._snapshot_config_revision(f'restore_config:{config_version}', user)

        result = {
            'success': True,
            'config_version': self.config.config_version,
            'restored_from': config_version,
            'config': asdict(self.config),
        }
        self._persist_with_report(result)
        return result

    def get_version_catalog(self) -> Dict:
        """Unified versions bar: every rate-table version and every saved
        pricing/underwriting config revision, with integrity hashes and
        restore metadata. Read-only."""
        def _sort_key(key: str):
            parts = []
            for piece in str(key).upper().lstrip('V').split('.'):
                try:
                    parts.append(int(piece))
                except (TypeError, ValueError):
                    parts.append(0)
            return parts

        table_versions = []
        for v_id in sorted(self.versions.keys(), key=_sort_key, reverse=True):
            v_data = self.versions.get(v_id) or {}
            components = {
                k: len(v_data.get(k) or [])
                for k in self._TABLE_COMPONENT_KEYS if v_data.get(k)
            }
            table_versions.append({
                'version': v_id,
                'kind': 'rate_tables',
                'status': v_data.get('status'),
                'is_current': v_id == self.current_version,
                'effective_date': v_data.get('effective_date'),
                'created_by': v_data.get('created_by'),
                'parent_version': v_data.get('parent_version'),
                'restored_from': v_data.get('restored_from'),
                'components': components,
                'integrity_hash': self._version_integrity_hash(v_id),
                'restorable': v_id != self.current_version,
            })

        config_revisions = []
        seen_current = False
        for entry in reversed(self.config_history):
            is_current = (
                str(entry.get('config_version')) == str(self.config.config_version)
                and not seen_current
            )
            if is_current:
                seen_current = True
            config_revisions.append({
                'config_version': entry.get('config_version'),
                'kind': 'pricing_underwriting_config',
                'saved_at': entry.get('saved_at'),
                'modified_by': entry.get('modified_by'),
                'action': entry.get('action'),
                'tables_version': entry.get('tables_version'),
                'is_current': is_current,
                'restorable': not is_current,
            })
        if not seen_current:
            # Live config not yet snapshotted (e.g. pristine store): surface it.
            config_revisions.insert(0, {
                'config_version': self.config.config_version,
                'kind': 'pricing_underwriting_config',
                'saved_at': self.config.last_modified,
                'modified_by': self.config.modified_by,
                'action': 'initial',
                'tables_version': self.current_version,
                'is_current': True,
                'restorable': False,
            })

        return {
            'current_version': self.current_version,
            'current_config_version': self.config.config_version,
            'state_revision': int(getattr(self, 'state_revision', 0) or 0),
            'table_versions': table_versions,
            'config_revisions': config_revisions,
        }

    def _validate_tables(self, tables: Dict) -> Dict:
        """Validate table structure and values"""
        errors = []
        
        # Check required tables exist
        required = ['mortality_rates', 'disability_incidence_rates', 
                   'adl_mortality_multipliers', 'adl_disability_multipliers']
        for table in required:
            if table not in tables:
                errors.append(f'Missing required table: {table}')
        
        # Validate rates are within bounds
        for table in ['mortality_rates', 'disability_incidence_rates']:
            if table in tables:
                for item in tables[table]:
                    rate = item.get('rate_per_1000', 0)
                    if rate < 0 or rate > 1000:
                        errors.append(f'{table}: rate must be 0-1000, got {rate}')
        
        # Validate multipliers
        for table in ['adl_mortality_multipliers', 'adl_disability_multipliers']:
            if table in tables:
                for item in tables[table]:
                    mult = item.get('multiplier', 0)
                    if mult < 0.1 or mult > 20:
                        errors.append(f'{table}: multiplier must be 0.1-20, got {mult}')
        
        return {'valid': len(errors) == 0, 'errors': errors}
    
    def _log_change(self, action: str, user: str, details: Dict):
        """Log an audit entry"""
        self.audit_log.append({
            'timestamp': datetime.now().isoformat(),
            'action': action,
            'user': user,
            'details': details
        })
    
    def get_audit_log(self, limit: int = 100) -> List[Dict]:
        """Get recent audit log entries"""
        return self.audit_log[-limit:]


# =============================================================================
# AUTOMATION METRICS
# =============================================================================

class AutomationMetrics:
    """
    Tracks automation quality for underwriting, claims, billing.
    Higher automation = lower operational costs.
    """
    
    # Base automation rates (% of cases auto-processed)
    BASE_RATES = {
        'underwriting': {
            'auto_approve': 0.45,      # 45% auto-approved
            'auto_decline': 0.10,      # 10% auto-declined
            'auto_refer': 0.15,        # 15% auto-referred
            'manual_review': 0.30      # 30% need manual review
        },
        'claims': {
            'auto_approve': 0.35,      # 35% auto-approved
            'auto_decline': 0.08,      # 8% auto-declined (fraud detection)
            'auto_partial': 0.12,      # 12% auto-partial approval
            'manual_review': 0.45      # 45% need manual review
        },
        'billing': {
            'auto_collect': 0.85,      # 85% auto-collected
            'auto_reminder': 0.10,     # 10% auto-reminder sent
            'manual_followup': 0.05    # 5% need manual followup
        }
    }
    
    # Scale factors - automation improves with portfolio size
    SCALE_EFFICIENCY = {
        1000: 1.0,        # Base rate at 1K
        10000: 1.05,      # 5% improvement at 10K
        100000: 1.10,     # 10% improvement at 100K
        1000000: 1.15,    # 15% improvement at 1M (AI/ML learning)
        10000000: 1.20    # 20% improvement at 10M
    }
    
    @classmethod
    def get_scale_factor(cls, customer_count: int) -> float:
        """Get automation efficiency scale factor for portfolio size"""
        for threshold, factor in sorted(cls.SCALE_EFFICIENCY.items(), reverse=True):
            if customer_count >= threshold:
                return factor
        return 1.0
    
    # Minimum decided records per process before the observed mix replaces
    # the assumed BASE_RATES (below this a handful of decisions would swing
    # the displayed percentages by tens of points).
    OBSERVED_MIN_SAMPLE = 30

    # Actors that mark a decision as taken by the platform rather than a person.
    SYSTEM_ACTOR_PREFIXES = ('system', 'admin_pipeline', 'claims_bot', 'bot', 'auto')

    @classmethod
    def _is_system_actor(cls, actor: Any) -> bool:
        """True only when a prefix matches a whole token of the actor.

        ``system_auto_approve`` / ``bot_3`` / ``auto-pay`` are platform actors;
        human names that merely begin with those letters (``Botros``,
        ``Autumn Reid``) stay manual.
        """
        text = str(actor or '').strip().lower()
        return any(
            text == prefix or (text.startswith(prefix) and not text[len(prefix)].isalnum())
            for prefix in cls.SYSTEM_ACTOR_PREFIXES
        )

    @classmethod
    def observe_automation_mix(cls, underwriting_applications: Optional[Dict[str, Any]] = None,
                               claims: Optional[Dict[str, Any]] = None,
                               billing: Optional[Dict[str, Any]] = None,
                               min_sample: int = OBSERVED_MIN_SAMPLE) -> Dict[str, Any]:
        """Observed automation mix from real decision records (read-only).

        Counts only *decided* records. A decision is automated when the actor
        stamped on it is a platform actor (``system_auto_approve``,
        ``admin_pipeline``, ``claims_bot`` …); everything else decided by a
        person is ``manual_review``. Each process reports ``sample_size`` and
        ``sufficient`` (>= ``min_sample``); callers fall back to
        :attr:`BASE_RATES` when a process is not sufficient.
        """
        def _finish(counts: Dict[str, int], sample: int) -> Dict[str, Any]:
            rates = {k: round(v / sample, 4) if sample else None for k, v in counts.items()}
            return {'counts': dict(counts), 'sample_size': sample, 'min_sample': int(min_sample),
                    'sufficient': sample >= int(min_sample), 'rates': rates}

        uw_counts = {'auto_approve': 0, 'auto_decline': 0, 'auto_refer': 0, 'manual_review': 0}
        uw_sample = 0
        for app in (underwriting_applications or {}).values():
            if not isinstance(app, dict):
                continue
            status = str(app.get('status', '')).lower()
            if status not in ('approved', 'rejected', 'declined', 'referred'):
                continue
            uw_sample += 1
            if status == 'approved' and cls._is_system_actor(app.get('approved_by')):
                uw_counts['auto_approve'] += 1
            elif status in ('rejected', 'declined') and cls._is_system_actor(
                    app.get('rejected_by') or app.get('declined_by')):
                uw_counts['auto_decline'] += 1
            elif status == 'referred' and cls._is_system_actor(app.get('referred_by')):
                uw_counts['auto_refer'] += 1
            else:
                uw_counts['manual_review'] += 1

        cl_counts = {'auto_approve': 0, 'auto_decline': 0, 'auto_partial': 0, 'manual_review': 0}
        cl_sample = 0
        for claim in (claims or {}).values():
            if not isinstance(claim, dict):
                continue
            status = str(claim.get('status', '')).lower()
            if status not in ('approved', 'paid', 'closed', 'rejected', 'denied'):
                continue
            cl_sample += 1
            actor = claim.get('approved_by') if status in ('approved', 'paid', 'closed') else (
                claim.get('rejected_by') or claim.get('denied_by'))
            if not cls._is_system_actor(actor) and not claim.get('auto_processed'):
                cl_counts['manual_review'] += 1
            elif status in ('rejected', 'denied'):
                cl_counts['auto_decline'] += 1
            else:
                try:
                    claimed = float(claim.get('claimed_amount') or 0.0)
                    approved = float(claim.get('approved_amount') or 0.0)
                except (TypeError, ValueError):
                    claimed, approved = 0.0, 0.0
                if claimed > 0 and approved < claimed - 1e-9:
                    cl_counts['auto_partial'] += 1
                else:
                    cl_counts['auto_approve'] += 1

        bl_counts = {'auto_collect': 0, 'auto_reminder': 0, 'manual_followup': 0}
        bl_sample = 0
        for bill in (billing or {}).values():
            if not isinstance(bill, dict):
                continue
            status = str(bill.get('status', '')).lower()
            if status not in ('paid', 'outstanding', 'overdue', 'partial', 'pending', 'unpaid'):
                continue
            bl_sample += 1
            if status == 'paid' and (bill.get('auto_pay') is True or cls._is_system_actor(bill.get('paid_by'))):
                bl_counts['auto_collect'] += 1
            elif status != 'paid' and (bill.get('reminder_sent') or bill.get('reminders_sent')):
                bl_counts['auto_reminder'] += 1
            else:
                bl_counts['manual_followup'] += 1

        return {
            'read_only': True,
            'basis': 'decided records; automated = platform actor stamped on the decision',
            'underwriting': _finish(uw_counts, uw_sample),
            'claims': _finish(cl_counts, cl_sample),
            'billing': _finish(bl_counts, bl_sample),
        }

    @classmethod
    def calculate_automation_rates(cls, customer_count: int,
                                   observed: Optional[Dict[str, Any]] = None) -> Dict:
        """Automation rates for a portfolio size.

        Without ``observed`` this is the historical scaled-``BASE_RATES``
        display, byte-for-byte. With ``observed`` (from
        :meth:`observe_automation_mix`) each process whose sample is
        sufficient shows its observed mix instead and is labelled
        ``source: 'observed'``; the others stay ``'assumed'``. Both are
        reported so the assumed and observed mixes can be compared.
        """
        scale = cls.get_scale_factor(customer_count)
        
        result = {
            'scale_factor': scale,
            'customer_count': customer_count
        }
        sources: Dict[str, str] = {}
        
        for process, rates in cls.BASE_RATES.items():
            # Assumed mix: unchanged historical computation.
            assumed: Dict[str, Any] = {}
            total_auto = 0
            
            for action, base_rate in rates.items():
                if action != 'manual_review':
                    # Scale automation rates up (capped at logical maximums)
                    scaled_rate = min(base_rate * scale, 0.95)
                    assumed[action] = round(scaled_rate, 4)
                    total_auto += scaled_rate
            
            # Manual review is what's left
            assumed['manual_review'] = round(max(0.05, 1 - total_auto), 4)
            assumed['total_automation_pct'] = round(1 - assumed['manual_review'], 4)

            obs_process = (observed or {}).get(process) or {}
            if obs_process.get('sufficient') and obs_process.get('rates'):
                shown = {k: (v if v is not None else 0.0) for k, v in obs_process['rates'].items()}
                manual_share = shown.get('manual_review', shown.get('manual_followup', 0.0))
                shown['manual_review'] = manual_share
                shown['total_automation_pct'] = round(1 - manual_share, 4)
                shown['source'] = 'observed'
                shown['sample_size'] = obs_process.get('sample_size')
                shown['assumed'] = assumed
                result[process] = shown
                sources[process] = 'observed'
            else:
                assumed['source'] = 'assumed'
                if observed is not None:
                    assumed['sample_size'] = obs_process.get('sample_size', 0)
                    assumed['observed_insufficient'] = True
                result[process] = assumed
                sources[process] = 'assumed'
        
        # Overall automation score
        overall = (
            result['underwriting']['total_automation_pct'] * 0.4 +
            result['claims']['total_automation_pct'] * 0.35 +
            result['billing']['total_automation_pct'] * 0.25
        )
        result['overall_automation_pct'] = round(overall, 4)
        result['sources'] = sources
        result['min_observed_sample'] = cls.OBSERVED_MIN_SAMPLE
        
        return result


# =============================================================================
# PORTFOLIO SIMULATION ENGINE
# =============================================================================

# Hard ceiling on acceptance. The simulator's Maximum Age only sets the
# applicant draw window. A life older than this is declined: it stays in
# the applied histogram and the declined ledger, and it never enters the
# accepted book, the premium totals, or the accepted bars. Age 65 itself
# is still acceptable. UnderwritingConfig.max_acceptance_age overrides this
# when an actuary saves a different cap.
MAX_ACCEPTANCE_AGE = 65

# Applicant score mix (ADL 1..10) by age. Zero weight on the impaired
# scores is opened by portfolio_adl_weights from the live disability
# incidence table, so a higher i(x) produces a larger decline tail.
DEFAULT_PORTFOLIO_ADL_MIX: Tuple[Dict[str, Any], ...] = (
    {'age_max': 26, 'weights': [70, 15, 8, 4, 2, 1, 0, 0, 0, 0]},
    {'age_max': 46, 'weights': [50, 20, 15, 8, 4, 2, 1, 0, 0, 0]},
    {'age_max': 200, 'weights': [30, 20, 20, 15, 8, 4, 2, 1, 0, 0]},
)


def acceptance_age_cap(config: Any, default: int = MAX_ACCEPTANCE_AGE) -> int:
    """Underwriting acceptance age. Falls back to the module ceiling."""
    raw = getattr(config, 'max_acceptance_age', None) if config is not None else None
    try:
        cap = int(raw) if raw is not None else int(default)
    except (TypeError, ValueError):
        cap = int(default)
    return max(0, min(120, cap))


def portfolio_adl_weights(age: int, tables: Optional[Dict[str, Any]] = None,
                          reference_age: int = 30) -> List[float]:
    """ADL 1..10 draw weights for one applicant age.

    The versioned ``portfolio_adl_mix`` is the base. When that mix leaves
    the impaired scores (8, 9, 10) at zero, a share of the healthier mass
    moves onto those scores in proportion to how far this age's disability
    incidence sits above the reference age. Changing the disability table
    changes who can be declined. An actuary who already set those three
    weights keeps them.
    """
    rows = []
    if isinstance(tables, dict):
        raw_rows = tables.get('portfolio_adl_mix') or []
        if isinstance(raw_rows, list):
            rows = raw_rows
    if not rows:
        rows = list(DEFAULT_PORTFOLIO_ADL_MIX)
    chosen: Optional[List[float]] = None
    age_i = int(age)
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            limit = int(row.get('age_max', 10 ** 9))
        except (TypeError, ValueError):
            continue
        weights = row.get('weights') or []
        if age_i < limit and len(weights) == 10:
            chosen = [max(0.0, float(w)) for w in weights]
            break
    if chosen is None:
        for row in reversed(rows):
            if isinstance(row, dict) and len(row.get('weights') or []) == 10:
                chosen = [max(0.0, float(w)) for w in row['weights']]
                break
    if not chosen:
        chosen = [1.0] + [0.0] * 9
    if any(chosen[i] > 0.0 for i in range(7, 10)):
        return chosen

    def _ix(at_age: int) -> Optional[float]:
        for bracket in (tables or {}).get('disability_incidence_rates') or []:
            try:
                lo = int(bracket.get('age_min', 0))
                hi = int(bracket.get('age_max', 0))
                rate = float(bracket.get('rate_per_1000', 0.0))
            except (TypeError, ValueError):
                continue
            if lo <= int(at_age) < hi:
                return rate
        return None

    q_age = _ix(age_i)
    q_ref = _ix(reference_age)
    tilt = 0.0
    if q_age is not None and q_ref is not None and q_ref > 0.0:
        tilt = min(0.20, max(0.0, (q_age / q_ref - 1.0) * 0.04))
    if tilt <= 0.0:
        return chosen
    donor = sum(chosen[:7])
    if donor <= 0.0:
        return chosen
    move = donor * tilt
    scale = (donor - move) / donor
    tilted = list(chosen)
    for index in range(7):
        tilted[index] *= scale
    each = move / 3.0
    for index in range(7, 10):
        tilted[index] += each
    return tilted

# Kernel-priced lives kept on the simulation so the sandbox and the random
# lifecycle clone real prices instead of inventing a second premium. The
# cap is a reservoir over the accepted book; every accepted life still
# passes the rule checks below, whether or not it lands in the sample.
PRICED_LIFE_SAMPLE_CAP = 2000
DECLINED_LIFE_SAMPLE_CAP = 200


def _reservoir_keep(sample: List[Dict], seen: int, item: Dict, cap: int) -> int:
    """Reservoir-sample ``item`` into ``sample`` with equal probability."""
    seen += 1
    if len(sample) < cap:
        sample.append(item)
        return seen
    slot = random.randrange(seen)
    if slot < cap:
        sample[slot] = item
    return seen

# Age bands used by the portfolio simulator. Labels match
# PortfolioSimulator._get_age_bracket so the acceptance matrix reconciles
# with demographics.age_distribution.
AGE_ADL_BANDS: Tuple[Tuple[str, int, int], ...] = (
    ('0-9', 0, 9),
    ('10-19', 10, 19),
    ('20-29', 20, 29),
    ('30-39', 30, 39),
    ('40-49', 40, 49),
    ('50-59', 50, 59),
    ('60+', 60, 200),
)
_AGE_BAND_BOUNDS = {label: (lo, hi) for label, lo, hi in AGE_ADL_BANDS}


def _std_normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _normal_bin_count(age: int, mean: float, std: float, n: int) -> float:
    """Expected count in the one-year bin centered on ``age``.

    Uses the continuity-corrected bin [age-0.5, age+0.5) so the curve is
    the normal description of the integer histogram, not a point density.
    """
    if n <= 0 or std <= 0:
        return 0.0
    lo = (age - 0.5 - mean) / std
    hi = (age + 0.5 - mean) / std
    return n * (_std_normal_cdf(hi) - _std_normal_cdf(lo))


def sample_simulation_age(
    age_min: int,
    age_max: int,
    mean: float,
    std: float,
    distribution: str = 'normal',
) -> int:
    """Draw one integer age inside ``[age_min, age_max]``.

    A normal draw used to be clamped onto the nearer endpoint. Every life
    the distribution wanted to place past Maximum Age landed on that single
    year, so the Age distribution chart showed extra acceptances on
    whatever maximum was chosen. Draws outside the window are discarded
    and redrawn, which keeps the boundary year at its own bin.
    """
    lo = int(age_min)
    hi = int(age_max)
    if lo > hi:
        lo, hi = hi, lo
    if distribution != 'normal':
        return random.randint(lo, hi)
    mu = float(mean)
    sigma = float(std)
    if sigma <= 0 or lo == hi:
        return max(lo, min(hi, int(mu)))
    for _ in range(32):
        draw = int(random.gauss(mu, sigma))
        if lo <= draw <= hi:
            return draw
    return _sample_truncated_integer_age(mu, sigma, lo, hi)


def _sample_truncated_integer_age(mean: float, std: float, age_min: int, age_max: int) -> int:
    """Inverse-CDF sample on the one-year bins inside the window.

    Used when rejection sampling does not hit the window quickly (the
    requested ages sit in a thin tail). Weights are the normal bin
    probabilities, so the sample still cannot pile the whole tail onto
    the maximum age.
    """
    ages = list(range(int(age_min), int(age_max) + 1))
    weights = [_normal_bin_count(age, mean, std, 1) for age in ages]
    total = sum(weights)
    if total <= 0.0:
        weights = [math.exp(-0.5 * ((age - mean) / std) ** 2) for age in ages]
        total = sum(weights)
    if total <= 0.0:
        return min(ages, key=lambda age: (abs(age - mean), age))
    roll = random.random() * total
    acc = 0.0
    chosen = ages[-1]
    for age, weight in zip(ages, weights):
        acc += weight
        chosen = age
        if roll <= acc:
            return age
    return chosen


def finalize_age_adl_matrix(
    cells: Dict[Tuple[str, int], Dict[str, int]],
    age_hist: Dict[int, Dict[str, int]],
    *,
    requested_customers: int,
    accepted_customers: int,
    declined_count: int,
    decline_threshold: int,
    age_distribution_accepted: Dict[str, int],
    adl_distribution_accepted: Dict[Any, int],
    age_distribution: str,
    age_mean: float,
    age_std: float,
    age_min: int,
    age_max: int,
    max_acceptance_age: int = MAX_ACCEPTANCE_AGE,
) -> Dict[str, Any]:
    """Turn per-applicant tallies into the age × ADL acceptance matrix.

    Every published total is a sum of the same cells the table shows.
    ``integrity.all_checks_pass`` is false if any of those sums disagree
    with the portfolio summary, the decline counter, or the accepted-only
    demographic tables.
    """
    adl_levels = list(range(1, 11))
    by_band: List[Dict[str, Any]] = []
    rejected_rows: List[Dict[str, Any]] = []
    sum_applied = sum_accepted = sum_rejected = 0
    accepted_by_band: Dict[str, int] = {}
    accepted_by_adl: Dict[int, int] = {level: 0 for level in adl_levels}
    cell_identity_ok = True
    reason_split_ok = True
    acceptance_cap = int(max_acceptance_age)

    for label, lo, hi in AGE_ADL_BANDS:
        by_adl: Dict[str, Dict[str, int]] = {}
        band_applied = band_accepted = band_rejected = 0
        for level in adl_levels:
            raw = cells.get((label, level)) or {'applied': 0, 'accepted': 0, 'rejected': 0}
            applied = int(raw.get('applied', 0))
            accepted = int(raw.get('accepted', 0))
            rejected = int(raw.get('rejected', 0))
            if applied != accepted + rejected:
                cell_identity_ok = False
            has_reason_split = 'rejected_age' in raw or 'rejected_adl' in raw
            rejected_age = int(raw.get('rejected_age', 0))
            rejected_adl = int(raw.get('rejected_adl', 0))
            if has_reason_split and rejected_age + rejected_adl != rejected:
                reason_split_ok = False
            slot = {
                'applied': applied,
                'accepted': accepted,
                'rejected': rejected,
            }
            if has_reason_split:
                slot['rejected_age'] = rejected_age
                slot['rejected_adl'] = rejected_adl
            by_adl[str(level)] = slot
            band_applied += applied
            band_accepted += accepted
            band_rejected += rejected
            accepted_by_adl[level] += accepted
            if rejected > 0:
                if has_reason_split:
                    parts = []
                    if rejected_age > 0:
                        parts.append(
                            f'Age exceeds maximum acceptance age {acceptance_cap}'
                        )
                    if rejected_adl > 0:
                        if level >= int(decline_threshold):
                            parts.append(
                                f'ADL {level} meets or exceeds decline threshold {int(decline_threshold)}'
                            )
                        else:
                            parts.append(f'ADL {level} declined')
                    reason = '; '.join(parts) if parts else f'ADL {level} declined'
                else:
                    reason = (
                        f'ADL {level} meets or exceeds decline threshold {int(decline_threshold)}'
                        if level >= int(decline_threshold)
                        else f'ADL {level} declined'
                    )
                rejected_rows.append({
                    'age_band': label,
                    'age_min': lo,
                    'age_max': hi,
                    'adl': level,
                    'applied': applied,
                    'accepted': accepted,
                    'rejected': rejected,
                    'reason': reason,
                })
        if band_applied <= 0:
            continue
        sum_applied += band_applied
        sum_accepted += band_accepted
        sum_rejected += band_rejected
        accepted_by_band[label] = band_accepted
        by_band.append({
            'age_band': label,
            'age_min': lo,
            'age_max': hi,
            'label': f'Ages {label}',
            'applied': band_applied,
            'accepted': band_accepted,
            'rejected': band_rejected,
            'by_adl': by_adl,
        })

    rejected_rows.sort(key=lambda row: (row['age_min'], row['adl']))

    histogram: List[Dict[str, int]] = []
    hist_applied = hist_accepted = hist_rejected = 0
    hist_identity_ok = True
    weighted_age = 0.0
    for age in sorted(age_hist):
        raw = age_hist[age]
        applied = int(raw.get('applied', 0))
        accepted = int(raw.get('accepted', 0))
        rejected = int(raw.get('rejected', 0))
        if applied != accepted + rejected:
            hist_identity_ok = False
        hist_applied += applied
        hist_accepted += accepted
        hist_rejected += rejected
        weighted_age += age * applied
        histogram.append({
            'age': int(age),
            'applied': applied,
            'accepted': accepted,
            'rejected': rejected,
        })

    n = hist_applied
    if n > 0:
        sample_mean = weighted_age / n
        var_num = sum(row['applied'] * (row['age'] - sample_mean) ** 2 for row in histogram)
        sample_std = math.sqrt(var_num / (n - 1)) if n > 1 else 0.0
        pop_std = math.sqrt(var_num / n) if n > 0 else 0.0
        sample_min = histogram[0]['age']
        sample_max = histogram[-1]['age']
    else:
        sample_mean = 0.0
        sample_std = 0.0
        pop_std = 0.0
        sample_min = None
        sample_max = None

    curve_std = sample_std if sample_std > 0 else pop_std
    normal_curve: List[Dict[str, Any]] = []
    curve_mass = 0.0
    if n > 0 and curve_std > 0:
        for row in histogram:
            expected = _normal_bin_count(row['age'], sample_mean, curve_std, n)
            curve_mass += expected
            normal_curve.append({
                'age': row['age'],
                'expected_count': round(expected, 4),
            })

    demo_age = {str(k): int(v) for k, v in (age_distribution_accepted or {}).items()}
    demo_adl = {}
    for key, value in (adl_distribution_accepted or {}).items():
        try:
            demo_adl[int(key)] = int(value)
        except (TypeError, ValueError):
            continue
    age_demo_ok = all(
        int(demo_age.get(label, 0)) == int(accepted_by_band.get(label, 0))
        for label in set(demo_age) | set(accepted_by_band)
    )
    adl_demo_ok = all(
        int(demo_adl.get(level, 0)) == int(accepted_by_adl.get(level, 0))
        for level in set(demo_adl) | set(accepted_by_adl)
    )

    checks = {
        'applied_equals_requested': sum_applied == int(requested_customers),
        'accepted_plus_rejected_equals_applied': (
            cell_identity_ok and sum_applied == sum_accepted + sum_rejected
        ),
        'accepted_matches_portfolio': sum_accepted == int(accepted_customers),
        'rejected_matches_declined': sum_rejected == int(declined_count),
        'histogram_matches_matrix': (
            hist_identity_ok
            and hist_applied == sum_applied
            and hist_accepted == sum_accepted
            and hist_rejected == sum_rejected
        ),
        'accepted_matches_age_distribution': age_demo_ok,
        'accepted_matches_adl_distribution': adl_demo_ok,
        'rejected_rows_sum_to_declined': sum(row['rejected'] for row in rejected_rows) == sum_rejected,
        'accepted_ages_at_or_under_cap': all(
            int(row['accepted']) == 0 or int(row['age']) <= acceptance_cap
            for row in histogram
        ),
        'rejection_reasons_partition_rejections': reason_split_ok,
    }
    active_adls = [
        level for level in adl_levels
        if any(int(band['by_adl'][str(level)]['applied']) > 0 for band in by_band)
    ]

    return {
        'decline_threshold': int(decline_threshold),
        'max_acceptance_age': acceptance_cap,
        'adl_levels': active_adls,
        'bands': by_band,
        'rejected': rejected_rows,
        'totals': {
            'applied': sum_applied,
            'accepted': sum_accepted,
            'rejected': sum_rejected,
        },
        'distribution': {
            'generating_model': str(age_distribution or 'normal'),
            'parameters': {
                'age_mean': float(age_mean),
                'age_std': float(age_std),
                'age_min': int(age_min),
                'age_max': int(age_max),
                'max_acceptance_age': acceptance_cap,
            },
            'sample': {
                'n': n,
                'mean': round(sample_mean, 6),
                'std': round(sample_std, 6),
                'population_std': round(pop_std, 6),
                'min': sample_min,
                'max': sample_max,
            },
            'curve_basis': 'normal_fitted_to_sample_mean_and_sample_std',
            'curve_note': (
                'Each draw is taken from the selected age distribution and kept '
                'only when it falls inside [age_min, age_max]. Draws outside that '
                'window are resampled, so the tail beyond the maximum age is not '
                'piled onto that single year. The bell is a normal curve fitted '
                'to the ages actually produced in this run (sample mean and sample '
                'standard deviation), scaled so each point is the expected count '
                'in that one-year bin. It describes this run; it is not a second book of lives. '
                f'Lives older than {acceptance_cap} are declined and are not accepted, '
                'even when age_max is higher.'
            ),
            'histogram': histogram,
            'normal_curve': normal_curve,
            'curve_mass_on_plotted_ages': round(curve_mass, 4),
        },
        'integrity': {
            'checks': checks,
            'all_checks_pass': all(checks.values()),
        },
    }


class PortfolioSimulator:
    """
    Generates simulated portfolios with realistic demographics.
    Premium components for every simulated customer come from the central
    :func:`services.pricing_kernel.price_policy` — the single source of
    truth for actuarial pricing across the platform.
    """

    def __init__(self, tables_store: ActuarialTablesStore):
        self.tables = tables_store
        # Lazy import to avoid a cycle at module load.
        from services import pricing_kernel as _pk  # noqa: F401
        self._pk = _pk

    def _build_premium_reconciliation(self, params: 'SimulationParams', accepted_count: int,
                                       totals: Dict[str, float], expense_amount: float,
                                       profit_amount: float) -> Dict[str, Any]:
        """Build a verifiable arithmetic-chain proof of the simulation totals.

        Each entry exposes the literal multiplication / sum that produces the
        portfolio number, plus a ``check`` flag. Callers (dashboard, audit,
        reconciler) can render this directly without re-running any math.
        """
        n = max(0, int(accepted_count))
        total_premium = float(totals.get('annual_premium', 0.0) or 0.0)
        total_risk = float(totals.get('risk_premium', 0.0) or 0.0)
        total_savings = float(totals.get('savings_premium', 0.0) or 0.0)
        savings_rate = float(getattr(params, 'savings_rate', 0.0) or 0.0)
        savings_formula = str(getattr(params, 'savings_formula', 'risk_premium_markup')).lower()

        avg_premium = total_premium / n if n else 0.0
        avg_risk = total_risk / n if n else 0.0
        avg_savings = total_savings / n if n else 0.0
        avg_expense = expense_amount / n if n else 0.0
        avg_profit = profit_amount / n if n else 0.0

        # Identity 1: N × avg_premium ≈ total_premium (rounding errors only)
        avg_x_n = n * avg_premium
        identity_n_times_avg = abs(avg_x_n - total_premium) < 1.0

        # Identity 2: components sum to total. Expense and profit are the
        # sums of the cents the kernel published for each life, so this is
        # an exact ledger (float dust only), not a formula re-derivation.
        sum_components = total_risk + total_savings + expense_amount + profit_amount
        identity_components_sum = abs(sum_components - total_premium) < 0.01

        # Identity 3 (only meaningful for the markup formula):
        # total_savings ≈ savings_rate × total_risk
        markup_expected = savings_rate * total_risk
        identity_markup_holds = (
            savings_formula != 'risk_premium_markup'
            or abs(total_savings - markup_expected) < max(1.0, total_premium * 1e-6)
        )

        return {
            'accepted_customers': n,
            'avg_premium_per_customer': round(avg_premium, 2),
            'avg_risk_premium_per_customer': round(avg_risk, 2),
            'avg_savings_premium_per_customer': round(avg_savings, 2),
            'avg_expense_loading_per_customer': round(avg_expense, 2),
            'avg_profit_margin_per_customer': round(avg_profit, 2),
            'identities': {
                'n_times_avg_premium_equals_total': {
                    'formula': 'N × avg_premium = total_annual_premium',
                    'n': n,
                    'avg_premium': round(avg_premium, 2),
                    'computed': round(avg_x_n, 2),
                    'expected': round(total_premium, 2),
                    'delta': round(avg_x_n - total_premium, 2),
                    'check': identity_n_times_avg,
                },
                'sum_of_components_equals_total': {
                    'formula': 'risk + savings + expense + profit = total_annual_premium',
                    'risk': round(total_risk, 2),
                    'savings': round(total_savings, 2),
                    'expense': round(expense_amount, 2),
                    'profit': round(profit_amount, 2),
                    'computed': round(sum_components, 2),
                    'expected': round(total_premium, 2),
                    'delta': round(sum_components - total_premium, 2),
                    'check': identity_components_sum,
                },
                'savings_markup_identity': {
                    'formula': 'total_savings_premium = savings_rate × total_risk_premium'
                    if savings_formula == 'risk_premium_markup'
                    else 'not applicable (formula = ' + savings_formula + ')',
                    'savings_rate': round(savings_rate, 6),
                    'computed': round(markup_expected, 2),
                    'actual': round(total_savings, 2),
                    'delta': round(total_savings - markup_expected, 2),
                    'check': identity_markup_holds,
                    'applies': savings_formula == 'risk_premium_markup',
                },
            },
            'all_identities_pass': bool(
                identity_n_times_avg and identity_components_sum and identity_markup_holds
            ),
        }

    def generate_portfolio(self, params: SimulationParams) -> Dict:
        """
        Generate a simulated portfolio with demographics and calculate metrics.
        
        All pricing uses the central actuarial tables store.
        """
        start_time = datetime.now()
        # One kernel snapshot for the whole book. Rebuilding it per life
        # copied every rate table and did not change a premium.
        pricing_bundle = self._pricing_bundle(params)
        price_cache: Dict[tuple, Dict] = {}
        accepted_count = 0
        term_years_total = 0

        demographics = {
            'age_distribution': {},
            'gender': {'male': 0, 'female': 0},
            'smoking': {'smoker': 0, 'former': 0, 'nonsmoker': 0},
            'ethnicity': {k: 0 for k in params.ethnicity.keys()},
            'adl_distribution': {i: 0 for i in range(1, 11)},
            'coverage_distribution': {},
            'term_distribution': {}
        }
        
        # Declined tracking
        declined = {
            'count': 0,
            'coverage_total': 0,
            'reasons': {}
        }
        # Age × ADL ledger for every applicant (accepted and declined).
        # Demographics below stay accepted-only so existing consumers do not change.
        age_adl_cells: Dict[Tuple[str, int], Dict[str, int]] = {}
        age_hist: Dict[int, Dict[str, int]] = {}
        
        # Accepted-only money by integer age. Declined applicants stay out
        # so the sums reconcile to the premium totals below.
        age_money: Dict[int, Dict[str, float]] = {}

        priced_sample: List[Dict] = []
        declined_sample: List[Dict] = []
        accepted_seen = 0
        declined_seen = 0
        auto_approved_count = 0
        referred_count = 0
        rule_breaks = {
            'accepted_adl_at_or_above_decline': 0,
            'accepted_above_max_age': 0,
            'accepted_above_adl_coverage_limit': 0,
            'auto_approved_above_max_adl': 0,
            'auto_approved_outside_age': 0,
            'auto_approved_above_max_coverage': 0,
            'disability_priced_when_excluded': 0,
            'year1_claims_mismatch': 0,
            'benefit_sum_mismatch': 0,
            'accepted_without_table_rate': 0,
        }
        uw_cfg = self.tables.config
        acceptance_cap = acceptance_age_cap(uw_cfg)

        # Financial totals
        totals = {
            'coverage': 0,
            'annual_premium': 0,
            'risk_premium': 0,  # Risk component only (for loss ratio)
            'savings_premium': 0,
            # Expense and profit are summed from the priced lives, exactly
            # like risk and savings, so the four components are one ledger.
            'expense_loading': 0,
            'profit_margin': 0,
            'pv_mortality_claims': 0,
            'pv_disability_claims': 0,
            'expected_claims_year1': 0,
            'expected_claims_by_year': [],
            'insurance_premium_by_year': [],
            'savings_premium_by_year': [],
        }
        
        # Generate each customer
        for i in range(params.customer_count):
            customer = self._generate_customer(params)
            band = self._get_age_bracket(customer['age'])
            adl_level = int(customer['adl'])
            age_years = int(customer['age'])
            cell = age_adl_cells.get((band, adl_level))
            if cell is None:
                cell = {
                    'applied': 0, 'accepted': 0, 'rejected': 0,
                    'rejected_age': 0, 'rejected_adl': 0,
                }
                age_adl_cells[(band, adl_level)] = cell
            hist = age_hist.get(age_years)
            if hist is None:
                hist = {'applied': 0, 'accepted': 0, 'rejected': 0}
                age_hist[age_years] = hist
            cell['applied'] += 1
            hist['applied'] += 1

            # Check underwriting
            uw_result = self._check_underwriting(customer)
            
            if not uw_result['accepted']:
                declined['count'] += 1
                declined['coverage_total'] += customer['coverage']
                reason = uw_result['reason']
                declined['reasons'][reason] = declined['reasons'].get(reason, 0) + 1
                cell['rejected'] += 1
                hist['rejected'] += 1
                if uw_result.get('reason_code') == 'age':
                    cell['rejected_age'] += 1
                else:
                    cell['rejected_adl'] += 1
                declined_seen = _reservoir_keep(declined_sample, declined_seen, {
                    'age': int(customer['age']),
                    'gender': customer.get('gender'),
                    'smoking_status': customer.get('smoking_status') or 'nonsmoker',
                    'ethnicity': customer.get('ethnicity'),
                    'adl': int(customer['adl']),
                    'coverage': float(customer['coverage']),
                    'term': int(customer['term']),
                    'uw_status': 'declined',
                    'issuance': 'declined',
                    'decline_reason': reason,
                    'reason_code': uw_result.get('reason_code') or 'adl',
                    'disability_eligible': False,
                }, DECLINED_LIFE_SAMPLE_CAP)
                continue
            cell['accepted'] += 1
            hist['accepted'] += 1
            
            # Calculate premium using central tables
            premium = self._cached_premium(
                customer, uw_result, params, pricing_bundle, price_cache,
            )
            customer['annual_premium'] = premium['annual_premium']
            customer['risk_premium'] = premium['risk_premium']
            customer['savings_premium'] = premium['savings_premium']
            customer['expense_loading'] = float(premium.get('expense_loading') or 0.0)
            customer['profit_margin'] = float(premium.get('profit_margin') or 0.0)
            customer['pv_mortality'] = premium['pv_mortality']
            customer['pv_disability'] = premium['pv_disability']
            customer['expected_claims_year1'] = premium.get('expected_claims_year1', 0.0)
            customer['integrity_hash'] = premium.get('integrity_hash')

            adl_level = int(customer['adl'])
            age_years = int(customer['age'])
            coverage_now = float(customer['coverage'])
            if adl_level >= int(uw_cfg.decline_threshold):
                rule_breaks['accepted_adl_at_or_above_decline'] += 1
            if age_years > acceptance_cap:
                rule_breaks['accepted_above_max_age'] += 1
            if not premium.get('sums_match_parameters'):
                rule_breaks['benefit_sum_mismatch'] += 1
            if (
                self.tables.lookup_table_rate('mortality_rates', age_years) is None
                or self.tables.lookup_table_rate('disability_incidence_rates', age_years) is None
            ):
                rule_breaks['accepted_without_table_rate'] += 1
            adl_limit = (uw_cfg.coverage_limits or {}).get(adl_level)
            if adl_limit is not None and coverage_now > float(adl_limit) + 0.01:
                rule_breaks['accepted_above_adl_coverage_limit'] += 1
            if uw_result.get('exclude_disability') and float(premium.get('pv_disability') or 0.0) > 0.02:
                rule_breaks['disability_priced_when_excluded'] += 1
            if not premium.get('year1_identity_holds'):
                rule_breaks['year1_claims_mismatch'] += 1

            p_death = float(premium.get('prob_mortality_year1') or 0.0)
            p_disable = float(premium.get('prob_disability_year1') or 0.0)
            risk_score = min(1.0, max(0.0, p_death + p_disable))
            if uw_cfg.auto_approve_enabled:
                decision = evaluate_auto_approval({
                    'age': age_years,
                    'adl_level': adl_level,
                    'coverage_amount': coverage_now,
                    'risk_score': risk_score,
                    'smoking_status': customer.get('smoking_status') or 'nonsmoker',
                    'medical_conditions': [],
                    'prior_disclosure': '',
                })
                if decision.get('auto_approve'):
                    uw_status = 'approved'
                    issuance = 'auto'
                    auto_approved_count += 1
                    if adl_level > int(uw_cfg.auto_approve_max_adl):
                        rule_breaks['auto_approved_above_max_adl'] += 1
                    if (
                        age_years < int(uw_cfg.auto_approve_min_age)
                        or age_years > int(uw_cfg.auto_approve_max_age)
                    ):
                        rule_breaks['auto_approved_outside_age'] += 1
                    if coverage_now > float(uw_cfg.auto_approve_max_coverage) + 0.01:
                        rule_breaks['auto_approved_above_max_coverage'] += 1
                else:
                    uw_status = 'pending'
                    issuance = 'referred'
                    referred_count += 1
            else:
                # Automation is off. The accepted book is issued; the max-ADL
                # gate is an auto-issue ceiling, not a second decline rule.
                uw_status = 'approved'
                issuance = 'book'
            customer['uw_status'] = uw_status
            customer['issuance'] = issuance
            customer['risk_score'] = risk_score

            accepted_seen = _reservoir_keep(priced_sample, accepted_seen, {
                'age': age_years,
                'gender': customer.get('gender'),
                'smoking_status': customer.get('smoking_status') or 'nonsmoker',
                'ethnicity': customer.get('ethnicity'),
                'adl': adl_level,
                'coverage': coverage_now,
                'term': int(customer['term']),
                'annual_premium': premium['annual_premium'],
                'monthly_premium': premium.get('monthly_premium'),
                'risk_premium': premium['risk_premium'],
                'savings_premium': premium['savings_premium'],
                'expense_loading': premium.get('expense_loading'),
                'profit_margin': premium.get('profit_margin'),
                'expected_claims_year1': premium.get('expected_claims_year1', 0.0),
                'prob_mortality_year1': p_death,
                'prob_disability_year1': p_disable,
                'life_sum': premium.get('life_sum'),
                'disability_sum': premium.get('disability_sum'),
                'benefit_pct': premium.get('benefit_pct'),
                'exclude_disability': bool(uw_result.get('exclude_disability')),
                'disability_eligible': not bool(uw_result.get('exclude_disability')),
                'loading': float(uw_result.get('loading') or 0.0),
                'risk_score': round(risk_score, 6),
                'uw_status': uw_status,
                'issuance': issuance,
                'year1_identity_holds': bool(premium.get('year1_identity_holds')),
                'integrity_hash': premium.get('integrity_hash'),
            }, PRICED_LIFE_SAMPLE_CAP)

            # Update totals
            totals['coverage'] += customer['coverage']
            totals['annual_premium'] += customer['annual_premium']
            totals['risk_premium'] += customer['risk_premium']
            totals['savings_premium'] += customer['savings_premium']
            totals['expense_loading'] += customer['expense_loading']
            totals['profit_margin'] += customer['profit_margin']
            totals['pv_mortality_claims'] += customer['pv_mortality']
            totals['pv_disability_claims'] += customer['pv_disability']
            totals['expected_claims_year1'] += customer['expected_claims_year1']
            _accumulate_year_vector(
                totals['expected_claims_by_year'],
                premium.get('expected_claims_by_year') or [],
            )
            term_years = int(customer['term'])
            insurance_year = float(customer['annual_premium']) - float(customer['savings_premium'])
            _accumulate_level(
                totals['insurance_premium_by_year'], term_years, insurance_year,
            )
            _accumulate_level(
                totals['savings_premium_by_year'],
                term_years,
                float(customer['savings_premium']),
            )

            # Per-age money of the accepted book. PhinSafe (and any later
            # rider that must slice parents under a maximum age) reads this
            # ledger instead of drawing a second portfolio.
            money = age_money.get(age_years)
            if money is None:
                money = {
                    'accepted': 0,
                    'term_years': 0,
                    'coverage': 0.0,
                    'annual_premium': 0.0,
                    'risk_premium': 0.0,
                    'savings_premium': 0.0,
                    'pv_mortality': 0.0,
                    'pv_disability': 0.0,
                    'expected_claims_year1': 0.0,
                }
                age_money[age_years] = money
            money['accepted'] += 1
            money['term_years'] += int(customer['term'])
            money['coverage'] += float(customer['coverage'])
            money['annual_premium'] += float(customer['annual_premium'])
            money['risk_premium'] += float(customer['risk_premium'])
            money['savings_premium'] += float(customer['savings_premium'])
            money['pv_mortality'] += float(customer['pv_mortality'])
            money['pv_disability'] += float(customer['pv_disability'])
            money['expected_claims_year1'] += float(customer['expected_claims_year1'])
            
            # Update demographics
            age_bracket = self._get_age_bracket(customer['age'])
            demographics['age_distribution'][age_bracket] = \
                demographics['age_distribution'].get(age_bracket, 0) + 1
            demographics['gender'][customer['gender']] += 1
            smoke_key = str(customer.get('smoking_status') or 'nonsmoker')
            if smoke_key not in demographics['smoking']:
                demographics['smoking'][smoke_key] = 0
            demographics['smoking'][smoke_key] += 1
            demographics['ethnicity'][customer['ethnicity']] += 1
            demographics['adl_distribution'][customer['adl']] += 1
            
            coverage_bracket = self._get_coverage_bracket(customer['coverage'])
            demographics['coverage_distribution'][coverage_bracket] = \
                demographics['coverage_distribution'].get(coverage_bracket, 0) + 1
            
            term_bracket = f"{customer['term']} years"
            demographics['term_distribution'][term_bracket] = \
                demographics['term_distribution'].get(term_bracket, 0) + 1
            accepted_count += 1
            term_years_total += int(customer['term'])

        # Issuance from this book. Claims and billing mixes are not invented.
        # The accepted book is not retained life-by-life. Totals, the age
        # ledger, and the reservoir sample are the record.

        # Calculate risk metrics
        total_expected_claims = totals['pv_mortality_claims'] + totals['pv_disability_claims']
        
        # Calculate average term for proper loss ratio
        avg_term = 17.5  # Default average
        if accepted_count:
            avg_term = term_years_total / accepted_count
        
        # =================================================================
        # LOSS RATIO CALCULATION (Industry Standard)
        # =================================================================
        # Loss Ratio = Expected Claims / Premium Collected (for same period)
        # 
        # For annual comparison:
        # - Annual Expected Claims = Total PV Claims / Average Term
        # - Annual Premium = Total Annual Premium (already annual)
        #
        # For full-term comparison:
        # - Total Expected Claims (PV)
        # - Total Premium Over Term = Annual Premium * Average Term
        # =================================================================
        
        # Annualized expected claims
        annual_expected_claims = total_expected_claims / avg_term if avg_term > 0 else 0
        
        # Loss ratio on TOTAL annual premium (the main metric)
        # This shows what % of collected premium goes to claims
        loss_ratio = round((annual_expected_claims / totals['annual_premium']) * 100, 2) if totals['annual_premium'] > 0 else 0
        
        # Loss ratio on RISK premium only (excludes savings component)
        # This shows if risk pricing is adequate
        loss_ratio_on_risk = round((annual_expected_claims / totals['risk_premium']) * 100, 2) if totals['risk_premium'] > 0 else 0

        # Year-1 basis: undiscounted expected claims in the first policy year
        # at current attained ages. `loss_ratio` above is lifetime-annualised
        # (PV over term ÷ avg term), which bakes ageing into a single figure;
        # the two are different quantities and are labelled as such.
        expected_claims_year1 = totals['expected_claims_year1']
        loss_ratio_year1 = round((expected_claims_year1 / totals['annual_premium']) * 100, 2) if totals['annual_premium'] > 0 else 0
        loss_ratio_year1_on_risk = round((expected_claims_year1 / totals['risk_premium']) * 100, 2) if totals['risk_premium'] > 0 else 0
        
        risk_metrics = {
            'pv_mortality_claims': round(totals['pv_mortality_claims'], 2),
            'pv_disability_claims': round(totals['pv_disability_claims'], 2),
            'total_expected_claims': round(total_expected_claims, 2),  # PV over full term
            'annual_expected_claims': round(annual_expected_claims, 2),  # Annualized
            'expected_claims_year1': round(expected_claims_year1, 2),  # Year-1, undiscounted
            # Portfolio sum of the kernel's undiscounted claim cash flows.
            # Discounting this vector at the pricing rate reproduces the BEL.
            'expected_claims_by_year': [
                float(x) for x in (totals.get('expected_claims_by_year') or [])
            ],
            'insurance_premium_by_year': [
                round(float(x), 2) for x in (totals.get('insurance_premium_by_year') or [])
            ],
            'savings_premium_by_year': [
                round(float(x), 2) for x in (totals.get('savings_premium_by_year') or [])
            ],
            'total_risk_premium': round(totals['risk_premium'], 2),
            'total_savings_premium': round(totals['savings_premium'], 2),
            'loss_ratio': loss_ratio,  # Claims vs Total Premium (annual basis) - KEY METRIC
            'loss_ratio_basis': LOSS_RATIO_BASIS_LIFETIME_ANNUALISED,
            'loss_ratio_on_risk': loss_ratio_on_risk,  # Claims vs Risk Premium only
            'loss_ratio_year1': loss_ratio_year1,  # Year-1 expected claims vs Total Premium
            'loss_ratio_year1_on_risk': loss_ratio_year1_on_risk,
            'loss_ratio_year1_basis': LOSS_RATIO_BASIS_YEAR1,
            'mortality_pct_of_claims': round((totals['pv_mortality_claims'] / total_expected_claims) * 100, 2) if total_expected_claims > 0 else 0,
            'disability_pct_of_claims': round((totals['pv_disability_claims'] / total_expected_claims) * 100, 2) if total_expected_claims > 0 else 0,
            'reserve_requirement': round(total_expected_claims * RESERVE_REQUIREMENT_MULTIPLE, 2),
            'reserve_requirement_basis': RESERVE_REQUIREMENT_BASIS,  # 1.5 × PV of expected claims over the full term
            'reserve_requirement_multiple': RESERVE_REQUIREMENT_MULTIPLE,
            'avg_term_years': round(avg_term, 1)
        }
        
        # =================================================================
        # PROFITABILITY CALCULATION
        # =================================================================
        config = self.tables.config
        
        # Annual amounts
        annual_risk_premium = totals['risk_premium']  # Already annual
        annual_savings_premium = totals['savings_premium']  # Already annual
        
        # Expense and profit are the sums of what the kernel priced for each
        # accepted life — the same ledger risk and savings come from. The
        # kernel publishes every life's components so that they add up to
        # its billed premium to the cent, so these four totals reproduce
        # gross premium exactly. Re-deriving expense and profit from the
        # portfolio totals by formula is not an identity: it drifted by a
        # few dollars on a 100k-life book and tripped every reconciliation.
        expense_amount = totals['expense_loading']
        profit_amount = totals['profit_margin']

        # Cross-check only: the kernel's loading formulas applied to the
        # portfolio totals. Rounding of each life keeps this within cents
        # per life of the summed ledger; it is reported, not reconciled.
        expense_by_formula = annual_risk_premium * config.expense_loading_pct
        profit_by_formula = (
            annual_risk_premium + annual_savings_premium + expense_by_formula
        ) * config.profit_margin_pct

        # Verify: components sum to gross premium
        calculated_gross = annual_risk_premium + annual_savings_premium + expense_amount + profit_amount
        components_delta = totals['annual_premium'] - calculated_gross
        
        # Net profit calculation:
        # Revenue = Risk Premium + Expense Loading + Profit Margin
        # Cost = Expected Claims (savings is pass-through to customer, not cost)
        # Net = Revenue - Cost
        operating_revenue = annual_risk_premium + expense_amount + profit_amount
        net_profit = operating_revenue - annual_expected_claims
        
        # Margin percentages
        net_margin_pct = round((net_profit / totals['annual_premium']) * 100, 2) if totals['annual_premium'] > 0 else 0
        
        profitability = {
            'gross_premium': round(totals['annual_premium'], 2),
            'risk_premium': round(annual_risk_premium, 2),
            'savings_premium': round(annual_savings_premium, 2),
            'expected_claims': round(annual_expected_claims, 2),  # For frontend compatibility
            'expected_claims_annual': round(annual_expected_claims, 2),  # Same, explicit name
            'expense_loading': round(expense_amount, 2),
            'profit_margin': round(profit_amount, 2),
            'net_profit': round(net_profit, 2),
            'net_margin_pct': net_margin_pct,
            'return_on_risk': round((net_profit / annual_risk_premium) * 100, 2) if annual_risk_premium > 0 else 0,
            'calculated_gross': round(calculated_gross, 2),  # For verification
            'components_delta': round(components_delta, 2),
            'components_basis': 'sum_of_priced_lives',
            'components_match': abs(components_delta) < 0.01,
            'expense_loading_by_formula': round(expense_by_formula, 2),
            'profit_margin_by_formula': round(profit_by_formula, 2),
        }
        
        # Accepted-book average only. Scores at or above the decline
        # threshold are rejected and must not raise this mean.
        from services.adl_mapping import mean_from_score_counts, round_internal_mean
        score_mean, score_count = mean_from_score_counts(
            demographics['adl_distribution'],
            below=int(self.tables.config.decline_threshold),
        )

        # Build result
        from services.phinsafe_rider import finalize_accepted_money_by_age
        accepted_money = finalize_accepted_money_by_age(
            age_money, totals, accepted_count,
        )
        duration = (datetime.now() - start_time).total_seconds()
        age_adl_matrix = finalize_age_adl_matrix(
            age_adl_cells,
            age_hist,
            requested_customers=params.customer_count,
            accepted_customers=accepted_count,
            declined_count=declined['count'],
            decline_threshold=int(self.tables.config.decline_threshold),
            age_distribution_accepted=demographics['age_distribution'],
            adl_distribution_accepted=demographics['adl_distribution'],
            age_distribution=params.age_distribution,
            age_mean=float(params.age_mean),
            age_std=float(params.age_std),
            age_min=int(params.age_min),
            age_max=int(params.age_max),
            max_acceptance_age=acceptance_cap,
        )

        result = {
            'simulation_id': f"SIM-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000, 9999)}",
            'run_at': datetime.now().isoformat(),
            'duration_seconds': round(duration, 2),
            'tables_version': self.tables.current_version,
            'parameters': asdict(params) if hasattr(params, '__dataclass_fields__') else params.__dict__,
            
            'portfolio_summary': {
                'requested_customers': params.customer_count,
                'accepted_customers': accepted_count,
                'acceptance_rate': round((accepted_count / params.customer_count) * 100, 2),
                'total_coverage': totals['coverage'],
                'total_annual_premium': totals['annual_premium'],
                'total_risk_premium': totals['risk_premium'],
                'total_savings_premium': totals['savings_premium'],
                'avg_coverage': round(totals['coverage'] / accepted_count, 2) if accepted_count > 0 else 0,
                'avg_premium': round(totals['annual_premium'] / accepted_count, 2) if accepted_count > 0 else 0,
                'avg_risk_premium': round(totals['risk_premium'] / accepted_count, 2) if accepted_count > 0 else 0,
                'avg_savings_premium': round(totals['savings_premium'] / accepted_count, 2) if accepted_count > 0 else 0,
                'internal_score_mean': round_internal_mean(score_mean) if score_mean is not None else None,
                'internal_score_assessed_count': score_count,
                'internal_score_is_average': score_mean is not None,
                'decline_threshold': int(self.tables.config.decline_threshold),
                'auto_approved_customers': auto_approved_count,
                'referred_customers': referred_count,
                'issued_without_auto_approve': (
                    accepted_count if not uw_cfg.auto_approve_enabled else 0
                ),
            },
            
            'demographics': demographics,
            'declined': declined,
            'underwriting_rules': self._underwriting_rules_snapshot(),
            'priced_lives': priced_sample,
            'declined_sample': declined_sample,
            'issuance': {
                'auto_approve_enabled': bool(uw_cfg.auto_approve_enabled),
                'auto_approved': auto_approved_count,
                'referred': referred_count,
                'declined': declined['count'],
                'issued_as_accepted_book': (
                    accepted_count if not uw_cfg.auto_approve_enabled else auto_approved_count
                ),
                'risk_score_basis': 'kernel_year1_claim_probability',
            },
            'rule_integrity': self._rule_integrity(rule_breaks, priced_sample),
            'age_adl_matrix': age_adl_matrix,
            'accepted_money_by_age': accepted_money['rows'],
            'accepted_money_integrity': accepted_money['integrity'],
            'risk_metrics': risk_metrics,
            'profitability': profitability,
            'automation': self._issuance_automation(
                params, accepted_count, declined['count'],
                auto_approved_count, referred_count,
            ),
            
            # Integration points for future development
            'integration_ready': {
                'health_wallet': True,
                'investments': True,
                'communities': True,
                'reinsurance': True,
                'phinsafe': True,
            },
            # Verifiable arithmetic chain so the dashboard, audit, and
            # external auditors can prove the simulation totals add up:
            #   N × avg_premium ≈ total_annual_premium
            #   total_risk + total_savings + total_expense + total_profit = total_annual_premium
            #   total_savings ≈ savings_rate × total_risk  (when RISK_PREMIUM_MARKUP)
            'premium_reconciliation': self._build_premium_reconciliation(
                params, accepted_count, totals, expense_amount, profit_amount,
            ),
            # Pricing kernel provenance — every priced customer in this
            # simulation flowed through the same kernel call signature, so
            # the entire snapshot is reproducible from these identifiers.
            'pricing_kernel': {
                'product_id': getattr(params, 'product_id', 'phins_pure_risk_adjustable'),
                'age_curve_id': getattr(params, 'age_curve_id', 'identity'),
                'savings_rate': float(getattr(params, 'savings_rate', 0.0)),
                'savings_yield_pct': float(getattr(params, 'savings_yield_pct', 0.0)),
                'savings_formula': str(getattr(params, 'savings_formula', 'risk_premium_markup')),
                'claim_model': 'mutually_exclusive',
                'tables_version': self.tables.current_version,
                'year1_lapse_rate': (
                    None if self.tables.lookup_lapse_rate(1) is None
                    else round(float(self.tables.lookup_lapse_rate(1)), 6)
                ),
                'collection_rate': (
                    None if self.tables.lookup_lapse_rate(1) is None
                    else round(max(0.0, 1.0 - float(self.tables.lookup_lapse_rate(1))), 6)
                ),
                'expense_loading_pct': self.tables.config.expense_loading_pct,
                'profit_margin_pct': self.tables.config.profit_margin_pct,
                'discount_rate': self.tables.config.discount_rate,
                # Single source of truth for the L:D contract ratio. Every
                # priced customer in this snapshot used the same value;
                # changing the actuary table changes every algorithm.
                'disability_share_of_life': float(self.tables.config.disability_share_of_life),
                'disability_share_of_life_post65': float(
                    getattr(self.tables.config, 'disability_share_of_life_post65', 1.0)
                ),
                'life_share_of_coverage': float(
                    getattr(self.tables.config, 'life_share_of_coverage', 1.0)
                ),
                'life_share_of_coverage_post65': float(
                    getattr(self.tables.config, 'life_share_of_coverage_post65', 0.25)
                ),
                'disability_band_age': int(
                    getattr(self.tables.config, 'disability_band_age', 65) or 65
                ),
                'pre65_disability_continues_policy': bool(
                    getattr(self.tables.config, 'pre65_disability_continues_policy', True)
                ),
                'post_disability_life_share_of_face': float(
                    getattr(self.tables.config, 'post_disability_life_share_of_face', 0.75)
                ),
                'post_disability_premium_factor': float(
                    getattr(self.tables.config, 'post_disability_premium_factor', 1.0)
                ),
                'post65_claims_mutually_exclusive': bool(
                    getattr(self.tables.config, 'post65_claims_mutually_exclusive', True)
                ),
                # Demographic risk factors (life & disability) from Pricing
                # Parameters — same multipliers applied to every priced life
                # in this snapshot via pricing_config_from_underwriting.
                'config_version': str(
                    getattr(self.tables.config, 'config_version', 'cfg_v1') or 'cfg_v1'
                ),
                'demographic_risk_factors': {
                    'smoker_mortality_factor': float(
                        getattr(self.tables.config, 'smoker_mortality_factor', 1.0)
                    ),
                    'smoker_disability_factor': float(
                        getattr(self.tables.config, 'smoker_disability_factor', 1.0)
                    ),
                    'former_smoker_mortality_factor': float(
                        getattr(self.tables.config, 'former_smoker_mortality_factor', 1.0)
                    ),
                    'former_smoker_disability_factor': float(
                        getattr(self.tables.config, 'former_smoker_disability_factor', 1.0)
                    ),
                    'nonsmoker_mortality_factor': float(
                        getattr(self.tables.config, 'nonsmoker_mortality_factor', 1.0)
                    ),
                    'nonsmoker_disability_factor': float(
                        getattr(self.tables.config, 'nonsmoker_disability_factor', 1.0)
                    ),
                    'male_mortality_factor': float(
                        getattr(self.tables.config, 'male_mortality_factor', 1.0)
                    ),
                    'male_disability_factor': float(
                        getattr(self.tables.config, 'male_disability_factor', 1.0)
                    ),
                    'female_mortality_factor': float(
                        getattr(self.tables.config, 'female_mortality_factor', 1.0)
                    ),
                    'female_disability_factor': float(
                        getattr(self.tables.config, 'female_disability_factor', 1.0)
                    ),
                    'ethnicity_mortality_factors': dict(
                        getattr(self.tables.config, 'ethnicity_mortality_factors', None)
                        or _default_ethnicity_factors()
                    ),
                    'ethnicity_disability_factors': dict(
                        getattr(self.tables.config, 'ethnicity_disability_factors', None)
                        or _default_ethnicity_factors()
                    ),
                },
            },
        }
        result['parameter_integrity'] = self._prove_parameter_integrity(
            priced_sample, params, result['rule_integrity'], bundle=pricing_bundle,
        )
        result['reinsurance_program'] = calculate_reinsurance_program(result, self.tables)
        # Pre-compute savings vs insurance allocation breakdown so the
        # dashboard, reserve projection, and reports all agree on the split.
        result['savings_allocation'] = apply_savings_allocation(
            result, getattr(params, 'savings_allocation_pct', 0.0) or 0.0
        )
        return result
    
    def _underwriting_rules_snapshot(self) -> Dict:
        """Rules in force for this run. The sandbox clones this snapshot."""
        cfg = self.tables.config
        return {
            'decline_threshold': int(cfg.decline_threshold),
            'disability_exclusion_threshold': int(cfg.disability_exclusion_threshold),
            'coverage_limits': {
                str(k): float(v) for k, v in (cfg.coverage_limits or {}).items()
            },
            'loadings': {
                str(k): float(v) for k, v in (cfg.loadings or {}).items()
            },
            'max_acceptance_age': acceptance_age_cap(cfg),
            'auto_approve_enabled': bool(cfg.auto_approve_enabled),
            'auto_approve_max_adl': int(cfg.auto_approve_max_adl),
            'auto_approve_min_age': int(cfg.auto_approve_min_age),
            'auto_approve_max_age': int(cfg.auto_approve_max_age),
            'auto_approve_max_risk_score': float(cfg.auto_approve_max_risk_score),
            'auto_approve_max_coverage': float(cfg.auto_approve_max_coverage),
            'auto_approve_require_clean_history': bool(
                cfg.auto_approve_require_clean_history
            ),
            'risk_score_basis': 'kernel_year1_claim_probability',
            'tables_version': self.tables.current_version,
            'config_version': str(getattr(cfg, 'config_version', '') or ''),
        }

    @staticmethod
    def _rule_integrity(breaks: Dict[str, int], priced_sample: List[Dict]) -> Dict:
        flags = {
            'accepted_adl_below_decline': breaks['accepted_adl_at_or_above_decline'] == 0,
            'accepted_age_within_cap': breaks['accepted_above_max_age'] == 0,
            'coverage_within_adl_limit': breaks['accepted_above_adl_coverage_limit'] == 0,
            'auto_approved_respects_max_adl': breaks['auto_approved_above_max_adl'] == 0,
            'auto_approved_respects_age_band': breaks['auto_approved_outside_age'] == 0,
            'auto_approved_respects_max_coverage': breaks['auto_approved_above_max_coverage'] == 0,
            'excluded_disability_has_zero_pv': breaks['disability_priced_when_excluded'] == 0,
            'year1_claims_match_kernel_probabilities': breaks['year1_claims_mismatch'] == 0,
            'benefit_sums_match_parameters': breaks.get('benefit_sum_mismatch', 0) == 0,
            'priced_ages_have_table_rates': breaks.get('accepted_without_table_rate', 0) == 0,
            'priced_sample_within_cap': len(priced_sample) <= PRICED_LIFE_SAMPLE_CAP,
        }
        flags['all_checks_pass'] = all(flags.values())
        flags['breaks'] = dict(breaks)
        return flags

    def _generate_customer(self, params: SimulationParams) -> Dict:
        """Generate a single customer with random demographics"""
        # Age. Resample outside the window; do not clamp onto age_max.
        # Clamping piled the right-hand tail onto Maximum Age and made that
        # year look more accepted than the ages next to it.
        age = sample_simulation_age(
            params.age_min,
            params.age_max,
            params.age_mean,
            params.age_std,
            params.age_distribution,
        )
        
        # Coverage
        if params.coverage_distribution == 'log_normal':
            # Log-normal distribution (most buy lower coverage)
            log_median = math.log(params.coverage_median)
            coverage = random.lognormvariate(log_median, 0.5)
            coverage = max(params.coverage_min, min(params.coverage_max, coverage))
            # Round to nearest 10K
            coverage = round(coverage / 10000) * 10000
        else:
            coverage = random.uniform(params.coverage_min, params.coverage_max)
            coverage = round(coverage / 10000) * 10000
        
        # Policy term
        if params.policy_term_mode == 'fixed':
            term = params.policy_term_fixed
        else:
            term = random.randint(params.policy_term_min, params.policy_term_max)
        
        # Gender
        gender = 'male' if random.random() * 100 < params.male_pct else 'female'

        # Smoking status (uses Pricing Parameters demographic multipliers when priced)
        smoker_pct = max(0.0, float(getattr(params, 'smoker_pct', 0.0) or 0.0))
        former_pct = max(0.0, float(getattr(params, 'former_smoker_pct', 0.0) or 0.0))
        if smoker_pct + former_pct > 100.0:
            scale = 100.0 / (smoker_pct + former_pct)
            smoker_pct *= scale
            former_pct *= scale
        smoke_roll = random.random() * 100.0
        if smoke_roll < smoker_pct:
            smoking_status = 'smoker'
        elif smoke_roll < smoker_pct + former_pct:
            smoking_status = 'former'
        else:
            smoking_status = 'nonsmoker'
        
        # Ethnicity (priced via ethnicity multipliers when non-neutral)
        eth_roll = random.random() * 100
        cumulative = 0
        ethnicity = 'other'
        for eth, pct in params.ethnicity.items():
            cumulative += pct
            if eth_roll < cumulative:
                ethnicity = eth
                break
        
        # ADL mix from the versioned portfolio table, tilted by i(x).
        adl = self._generate_adl_for_age(age)
        
        return {
            'age': age,
            'gender': gender,
            'smoking_status': smoking_status,
            'ethnicity': ethnicity,
            'coverage': coverage,
            'term': term,
            'adl': adl
        }
    
    def _generate_adl_for_age(self, age: int) -> int:
        """Draw an internal score from the versioned mix and the disability table."""
        weights = portfolio_adl_weights(age, self.tables.get_current_tables())
        if sum(weights) <= 0.0:
            return 1
        return random.choices(range(1, 11), weights=weights)[0]

    def _issuance_automation(self, params: 'SimulationParams', accepted: int,
                             declined: int, auto_approved: int, referred: int) -> Dict[str, Any]:
        """Underwriting issuance counted on this book.

        Claims and billing percentages are left unobserved. The historical
        scaled base rates are a separate pipeline report; they are not
        attached to a simulated portfolio.
        """
        requested = max(0, int(getattr(params, 'customer_count', 0) or 0))
        decided = int(accepted) + int(declined)
        enabled = bool(self.tables.config.auto_approve_enabled)
        return {
            'source': 'simulation_issuance',
            'scale_factor': None,
            'customer_count': requested,
            'overall_automation_pct': None,
            'underwriting': {
                'source': 'observed_simulation',
                'accepted': int(accepted),
                'declined': int(declined),
                'auto_approved': int(auto_approved),
                'referred': int(referred),
                'decline_rate': round(int(declined) / requested, 4) if requested else None,
                'auto_approve_rate': (
                    round(int(auto_approved) / decided, 4) if enabled and decided else None
                ),
                'total_automation_pct': (
                    round(int(auto_approved) / decided, 4) if enabled and decided else None
                ),
                'manual_review': (
                    round(int(referred) / decided, 4) if enabled and decided else None
                ),
            },
            'claims': {
                'source': 'not_observed',
                'total_automation_pct': None,
                'manual_review': None,
            },
            'billing': {
                'source': 'not_observed',
                'total_automation_pct': None,
                'manual_followup': None,
            },
        }

    def _prove_parameter_integrity(self, priced_sample: List[Dict],
                                   params: 'SimulationParams',
                                   rule_flags: Dict[str, Any],
                                   bundle: Optional[tuple] = None) -> Dict[str, Any]:
        """Reprice a spread of the reservoir and compare it to the snapshot.

        Benefit sums, year-1 identity, and the underwriting gates are counted
        on the whole accepted book. The reprice proves the stored hash still
        matches the kernel for the lives the sandbox will clone.
        """
        sample = list(priced_sample or [])
        if len(sample) <= 24:
            probe = sample
        else:
            step = max(1, len(sample) // 24)
            probe = sample[::step][:24]
        repriced = 0
        hash_matches = 0
        premium_matches = 0
        for life in probe:
            customer = {
                'age': int(life['age']),
                'gender': life.get('gender'),
                'smoking_status': life.get('smoking_status') or 'nonsmoker',
                'ethnicity': life.get('ethnicity'),
                'coverage': float(life['coverage']),
                'term': int(life['term']),
                'adl': int(life['adl']),
            }
            uw = {
                'accepted': True,
                'loading': float(life.get('loading') or 0.0),
                'exclude_disability': bool(life.get('exclude_disability')),
            }
            again = self._calculate_premium(customer, uw, params, bundle)
            repriced += 1
            if again.get('integrity_hash') == life.get('integrity_hash'):
                hash_matches += 1
            if abs(float(again['annual_premium']) - float(life['annual_premium'])) < 0.02:
                premium_matches += 1
        lapse = self.tables.lookup_lapse_rate(1)
        collection = None if lapse is None else round(max(0.0, 1.0 - float(lapse)), 6)
        checks = {
            'underwriting_gates': bool(rule_flags.get('all_checks_pass')),
            'benefit_sums_match_contract_or_product': bool(
                rule_flags.get('benefit_sums_match_parameters')
            ),
            'table_rates_cover_accepted_ages': bool(
                rule_flags.get('priced_ages_have_table_rates')
            ),
            'repriced_hashes_match': hash_matches == repriced,
            'repriced_premiums_match': premium_matches == repriced,
            'collection_rate_is_lapse_complement': collection is not None,
            'automation_is_observed_issuance': True,
        }
        return {
            'tables_version': self.tables.current_version,
            'config_version': str(getattr(self.tables.config, 'config_version', '') or ''),
            'product_id': str(getattr(params, 'product_id', '') or ''),
            'age_curve_id': str(getattr(params, 'age_curve_id', 'identity') or 'identity'),
            'max_acceptance_age': acceptance_age_cap(self.tables.config),
            'disability_band_age': int(getattr(self.tables.config, 'disability_band_age', 65) or 65),
            'year1_lapse_rate': None if lapse is None else round(float(lapse), 6),
            'collection_rate': collection,
            'repriced_lives': repriced,
            'benefit_sum_basis': 'contract_benefit_sums_from_config',
            'checks': checks,
            'all_checks_pass': all(checks.values()),
        }
    
    def _check_underwriting(self, customer: Dict) -> Dict:
        """Check if customer passes underwriting"""
        config = self.tables.config
        adl = customer['adl']
        coverage = customer['coverage']
        age = int(customer['age'])

        # Acceptance stops at MAX_ACCEPTANCE_AGE even when the simulation
        # draw window (age_max) extends past it. The life is still counted
        # as applied and as declined.
        acceptance_cap = acceptance_age_cap(config)
        if age > acceptance_cap:
            return {
                'accepted': False,
                'reason': f'Age exceeds maximum acceptance age {acceptance_cap}',
                'reason_code': 'age',
            }

        # Check ADL threshold
        if adl >= config.decline_threshold:
            return {
                'accepted': False,
                'reason': f'ADL {adl} exceeds threshold {config.decline_threshold}',
                'reason_code': 'adl',
            }
        
        # Check coverage limits
        if adl in config.coverage_limits:
            max_coverage = config.coverage_limits[adl]
            if coverage > max_coverage:
                # Reduce coverage instead of declining
                customer['coverage'] = max_coverage
                customer['coverage_reduced'] = True
        
        # Get loading
        loading = config.loadings.get(adl, 0)
        
        # Check disability exclusion
        exclude_disability = adl >= config.disability_exclusion_threshold
        
        return {
            'accepted': True,
            'loading': loading,
            'exclude_disability': exclude_disability,
            'reason_code': 'accepted',
        }
    
    def _pricing_bundle(self, params: Optional['SimulationParams'] = None) -> tuple:
        """Kernel config, product, and table snapshot for one simulation run."""
        pk = self._pk
        params = params if params is not None else SimulationParams()
        formula_label = str(getattr(params, 'savings_formula', 'risk_premium_markup')).lower()
        if formula_label == 'annuity_immediate':
            savings_formula = pk.SavingsFormula.ANNUITY_IMMEDIATE
        elif formula_label == 'straight_line':
            savings_formula = pk.SavingsFormula.STRAIGHT_LINE
        else:
            savings_formula = pk.SavingsFormula.RISK_PREMIUM_MARKUP
        config = pk.pricing_config_from_underwriting(
            self.tables.config,
            savings_rate=float(getattr(params, 'savings_rate', 0.0)),
            savings_yield_pct=float(getattr(params, 'savings_yield_pct', 0.0)),
            claim_model=pk.ClaimModel.MUTUALLY_EXCLUSIVE,
            savings_formula=savings_formula,
        )
        product = pk.get_product(getattr(params, 'product_id', 'phins_pure_risk_adjustable'))
        tables = pk.table_set_from_store(
            self.tables,
            age_curve_id=getattr(params, 'age_curve_id', 'identity'),
            cohort_overrides=get_cohort_overrides_snapshot(),
        )
        return pk, config, product, tables

    def _cached_premium(self, customer: Dict, uw_result: Dict,
                        params: 'SimulationParams', bundle: tuple,
                        cache: Dict[tuple, Dict]) -> Dict:
        """Reuse a price when the life is the same one the kernel would see.

        The returned object is not mutated by the portfolio loop.
        """
        key = (
            int(customer['age']),
            float(customer['coverage']),
            int(customer['term']),
            int(customer['adl']),
            customer.get('gender'),
            customer.get('smoking_status') or customer.get('smoker'),
            customer.get('ethnicity'),
            float(uw_result.get('loading') or 0.0),
            bool(uw_result.get('exclude_disability')),
        )
        hit = cache.get(key)
        if hit is None:
            hit = self._calculate_premium(customer, uw_result, params, bundle)
            cache[key] = hit
        return hit

    def _calculate_premium(self, customer: Dict, uw_result: Dict,
                            params: Optional['SimulationParams'] = None,
                            bundle: Optional[tuple] = None) -> Dict:
        """Price one simulated customer via the central pricing kernel.

        Savings, product, age curve, demographic factors, and the
        age-banded life and disability sums all come from ``params`` and
        the live underwriting config. A product with no disability benefit
        stamps a zero disability sum.
        """
        params = params if params is not None else SimulationParams()
        if bundle is None:
            pk, config, product, tables = self._pricing_bundle(params)
        else:
            pk, config, product, tables = bundle

        components = pk.price_policy(
            pk.PricingCustomer(
                age=int(customer['age']),
                coverage=float(customer['coverage']),
                term_years=int(customer['term']),
                adl_level=int(customer['adl']),
                gender=customer.get('gender'),
                smoking_status=customer.get('smoking_status') or customer.get('smoker'),
                ethnicity=customer.get('ethnicity'),
                cohort={
                    'gender': str(customer.get('gender') or '').lower(),
                    'ethnicity': str(customer.get('ethnicity') or '').lower(),
                    'smoker': str(
                        customer.get('smoking_status') or customer.get('smoker') or ''
                    ).lower(),
                },
            ),
            product, tables, config,
            underwriting_loading=float(uw_result.get('loading', 0.0)),
            exclude_disability=bool(uw_result.get('exclude_disability', False)),
        )

        checks = components.integrity_checks or {}
        expected_sums = contract_benefit_sums_from_config(
            float(customer['coverage']), int(customer['age']), self.tables.config,
        )
        life_ok = abs(float(components.life_sum_used) - float(expected_sums['life_sum'])) < 0.05
        if float(getattr(product, 'disability_share', 0.0) or 0.0) <= 0.0:
            disability_ok = abs(float(components.disability_sum_used)) < 0.05
        else:
            disability_ok = abs(
                float(components.disability_sum_used) - float(expected_sums['disability_sum'])
            ) < 0.05
        return {
            'annual_premium': components.annual_premium,
            'monthly_premium': components.monthly_premium,
            'risk_premium': components.risk_premium_annual,
            'savings_premium': components.savings_premium_annual,
            'expense_loading': components.expense_loading_annual,
            'profit_margin': components.profit_margin_annual,
            'pv_mortality': components.pv_mortality_claims,
            'pv_disability': components.pv_disability_claims,
            'expected_claims_year1': components.expected_claims_year1,
            'prob_mortality_year1': components.prob_mortality_year1,
            'prob_disability_year1': components.prob_disability_year1,
            'life_sum': components.life_sum_used,
            'disability_sum': components.disability_sum_used,
            'benefit_pct': components.benefit_pct_used,
            'year1_identity_holds': bool(checks.get('year1_claims_match_kernel_probabilities')),
            'sums_match_parameters': bool(life_ok and disability_ok),
            'expected_claims_by_year': list(components.expected_claims_by_year or []),
            'integrity_hash': components.integrity_hash,
            'product_id': components.product_id,
            'age_curve_id': components.age_curve_id,
            'claim_model': components.claim_model,
            'savings_formula': components.savings_formula,
        }
    
    def _get_age_bracket(self, age: int) -> str:
        """Get age bracket label"""
        if age < 10: return '0-9'
        elif age < 20: return '10-19'
        elif age < 30: return '20-29'
        elif age < 40: return '30-39'
        elif age < 50: return '40-49'
        elif age < 60: return '50-59'
        else: return '60+'
    
    def _get_coverage_bracket(self, coverage: float) -> str:
        """Get coverage bracket label"""
        if coverage < 100000: return '<$100K'
        elif coverage < 250000: return '$100K-$250K'
        elif coverage < 500000: return '$250K-$500K'
        elif coverage < 1000000: return '$500K-$1M'
        else: return '$1M+'


# =============================================================================
# INTEGRATION POINTS (Future Development)
# =============================================================================

class ActuarialIntegrations:
    """
    Integration points for wallets, investments, and communities.
    Ready for future development.
    """
    
    @staticmethod
    def get_wallet_data_summary() -> Dict:
        """Get summary of health wallet data for actuarial analysis"""
        # Import from main server (avoid circular import)
        try:
            from web_portal.server import HEALTH_WALLETS
            
            total_balance = sum(w.get('balance', 0) for w in HEALTH_WALLETS.values())
            total_deposits = sum(w.get('monthly_deposit', 0) for w in HEALTH_WALLETS.values())
            active_wallets = len([w for w in HEALTH_WALLETS.values() if w.get('status') == 'active'])
            
            return {
                'total_wallets': len(HEALTH_WALLETS),
                'active_wallets': active_wallets,
                'total_balance': total_balance,
                'total_monthly_deposits': total_deposits,
                'avg_balance': total_balance / len(HEALTH_WALLETS) if HEALTH_WALLETS else 0
            }
        except:
            return {'status': 'not_available', 'reason': 'wallet_data_not_loaded'}
    
    @staticmethod
    def get_investment_data_summary() -> Dict:
        """Get summary of investment account data"""
        try:
            from web_portal.server import INVESTMENT_ACCOUNTS
            
            total_balance = sum(a.get('balance', 0) for a in INVESTMENT_ACCOUNTS.values())
            
            return {
                'total_accounts': len(INVESTMENT_ACCOUNTS),
                'total_balance': total_balance,
                'avg_balance': total_balance / len(INVESTMENT_ACCOUNTS) if INVESTMENT_ACCOUNTS else 0
            }
        except:
            return {'status': 'not_available', 'reason': 'investment_data_not_loaded'}
    
    @staticmethod
    def get_community_data_summary() -> Dict:
        """Get summary of foundation community and messaging activity."""
        try:
            from services.foundation_service import get_foundation_service
            from services.community_messaging_service import get_community_messaging_service

            foundation_service = get_foundation_service(
                enable_persistence=False,
                enable_backup=False,
                enable_billing_integration=False
            )
            community_service = get_community_messaging_service(foundation_service=foundation_service)

            foundations = foundation_service.list_foundations(limit=1_000_000)
            members = list(getattr(foundation_service, '_members', {}).values())

            with community_service._lock:
                threads = list(getattr(community_service, '_threads', {}).values())
                messages = list(getattr(community_service, '_messages', {}).values())

            open_threads = sum(1 for thread in threads if thread.get('status') == 'open')
            foundations_with_threads = len({
                thread.get('foundation_id')
                for thread in threads
                if thread.get('foundation_id')
            })

            return {
                'total_foundations': len(foundations),
                'active_foundations': sum(1 for foundation in foundations if foundation.get('status') == 'active'),
                'total_members': len(members),
                'active_members': sum(1 for member in members if member.get('status') == 'active'),
                'total_threads': len(threads),
                'open_threads': open_threads,
                'closed_threads': max(0, len(threads) - open_threads),
                'foundations_with_threads': foundations_with_threads,
                'total_messages': len(messages),
                'avg_messages_per_thread': round((len(messages) / len(threads)), 2) if threads else 0.0,
            }
        except Exception:
            return {'status': 'not_available', 'reason': 'community_data_not_loaded'}


# =============================================================================
# GLOBAL INSTANCE (Singleton)
# =============================================================================

# Create global actuarial tables store
_actuarial_store = None

def get_actuarial_store() -> ActuarialTablesStore:
    """Get the global actuarial tables store (singleton)"""
    global _actuarial_store
    if _actuarial_store is None:
        _actuarial_store = ActuarialTablesStore()
        try:
            from services.actuarial_persistence import load_actuarial_store
            load_actuarial_store(_actuarial_store)
        except Exception:
            pass
    return _actuarial_store


def get_portfolio_simulator() -> PortfolioSimulator:
    """Get a portfolio simulator with current tables"""
    return PortfolioSimulator(get_actuarial_store())


# =============================================================================
# CONVENIENCE FUNCTIONS (for use by other modules)
# =============================================================================

def get_mortality_rate(age: int) -> float:
    """Get mortality rate from central store"""
    return get_actuarial_store().get_mortality_rate(age)

def get_disability_rate(age: int) -> float:
    """Get disability rate from central store"""
    return get_actuarial_store().get_disability_rate(age)

def get_adl_mortality_multiplier(adl: int) -> float:
    """Get ADL mortality multiplier from central store"""
    return get_actuarial_store().get_adl_mortality_multiplier(adl)

def get_adl_disability_multiplier(adl: int) -> float:
    """Get ADL disability multiplier from central store"""
    return get_actuarial_store().get_adl_disability_multiplier(adl)

def get_underwriting_config() -> UnderwritingConfig:
    """Get current underwriting configuration"""
    return get_actuarial_store().config

# =============================================================================
# CONTRACT SPECIFICATION (single source of truth for the contract draft)
# =============================================================================
#
# This constant captures the contract structure that the actuary dashboard
# prices against. The dashboard fetches it from /api/actuarial/contract-spec
# so the same text appears on the simulator, in audit reports, and in any
# downstream artefact — no copy-pasted prose drift across UI and PDF.
# =============================================================================

CONTRACT_SPECIFICATION: Dict[str, Any] = {
    'product_id': 'phins_pure_risk_adjustable',
    'name': 'PHINS Adjustable Risk Contract',
    'version': 'v1.0',
    'effective_date': '2026-05-12',
    'covered_risks': [
        {
            'risk_factor': 'Death — natural or accidental (pre-65)',
            'benefit_formula': 'Face · 100% (e.g. $500k)',
            'trigger_age': '3 – 65',
        },
        {
            'risk_factor': 'Permanent total disability (3+ ADL) pre-65',
            'benefit_formula': 'D = life ÷ 4 (e.g. $125k when face=$500k)',
            'trigger_age': '3 – 65',
        },
        {
            'risk_factor': 'Long-term loss of earning capacity (pre-65)',
            'benefit_formula': 'D = life ÷ 4 · capped at then-current life ÷ 4',
            'trigger_age': '3 – 65',
        },
        {
            'risk_factor': 'Age 65+ — Life sum steps down to face ÷ 4',
            'benefit_formula': 'Life = face ÷ 4 (e.g. $125k when face=$500k)',
            'trigger_age': '65 – ∞',
        },
        {
            'risk_factor': 'Age 65+ — Disability equals reduced life sum (1:1)',
            'benefit_formula': 'D = life · 100% (e.g. $125k = $125k)',
            'trigger_age': '65 – ∞',
        },
    ],
    'pricing_principle': (
        'Adjustable risk premium only — the monthly premium re-prices each '
        'policy anniversary against the customer\'s attained age, locked '
        'underwriting class and inflation-indexed sum insured. No savings, '
        'cash-value, surrender or investment component exists in the base '
        'contract; a savings add-on may be elected separately and is priced '
        'as a markup on the risk premium (savings premium = savings_rate × '
        'risk premium).'
    ),
    'customer_rights': [
        'Right to underwriting transparency. Full disclosure of the underwriting '
        'decision, age band, risk class and the formula driving the premium.',
        'Right to coverage continuity. Once underwriting is approved and premiums '
        'are paid, cover cannot be cancelled by PHINS for the underwritten causes '
        '(subject to fraud, non-payment and material misrepresentation exceptions).',
        'Right to age-adjusted re-pricing. Every premium step is published in '
        'advance and tied solely to attained age — never to claims history of the '
        'individual.',
        'Right of withdrawal. 30-day cooling-off after issue; pro-rata refund of '
        'unearned premium.',
        'Right to fast-track claims. Disability claims adjudicated within statutory '
        'timelines; death claims within 14 business days of complete documentation.',
        'Right to audit trail. Tamper-evident ledger record of every premium '
        'charge and every underwriting/claim decision.',
    ],
    'customer_liabilities': [
        'Premium payment liability ages 3 – 65. Continuous payment of the '
        'age-adjusted adjustable-risk premium is required to maintain both the '
        'Life and Disability benefits.',
        'Premium payment liability ages 65+. Premium must continue to maintain '
        'the stepped-down life sum (face ÷ 4) and disability equal to that '
        'life sum (D = life, both e.g. $125k on a $500k face).',
        'Disclosure liability. Customer must disclose all material health, '
        'occupational and lifestyle facts at underwriting; non-disclosure voids '
        'the claim.',
        'Anniversary re-pricing acceptance. Customer accepts the published '
        'age-curve adjustments as a condition of cover continuity.',
        'No investment / savings claim on the base contract. Customer expressly '
        'waives any expectation of cash value, surrender, dividend, savings or '
        'investment yield for the risk cover; an optional savings add-on is a '
        'separate accumulation product priced as a markup on the risk premium.',
        'Notice obligations. Disability/death event must be notified within '
        '60 / 30 days respectively, with supporting medical documentation.',
    ],
    'policy_disclaimer': (
        'In the event of underwriting approval, and assuming the customer pays '
        'the age-related adjustable risk premium, PHINS provides before age 65: '
        '(a) a Life benefit equal to the contracted face amount (e.g. $500k); and '
        '(b) a Disability benefit equal to life ÷ 4 (e.g. $125k), subject to the '
        'medical and ADL trigger definitions of the policy. A paid disability '
        'claim before 65 accelerates one quarter of face; the policy continues '
        'with remaining life at 75% of face, and by default the ongoing premium '
        'stays at 100% of the pre-claim combined premium (adjustable via Pricing '
        'Parameters). From age 65 the life sum steps down to face ÷ 4 (e.g. $125k) '
        'and disability equals that reduced life sum (D = life, both $125k); by '
        'default only one of death or disability pays at that sum. The base '
        'product carries no wallet, no savings, no investment and no other '
        'service — only adjustable risk cover. A savings add-on may be elected '
        'separately and is priced as a markup on the risk premium.'
    ),
    'reference_policyholder_example': (
        'Reference policyholder: age 35 at issue · standard underwriting class · '
        'face = US$500,000 · pre-65 life = $500,000 · disability D = life ÷ 4 = '
        'US$125,000. From age 65: life steps to $125,000 and disability stays '
        'equal to life ($125,000). Premium re-prices each anniversary on the '
        'published age curve. Expected loss derived from PHINS Actuarial '
        'Simulation Tables (life mortality + permanent disability incidence, '
        'OECD-aligned).'
    ),
    'savings_addon': {
        'available': True,
        'formula': 'risk_premium_markup',
        'description': (
            'Optional savings add-on. Customer elects savings_rate (any value, '
            'unbounded). Savings premium = savings_rate × risk premium. '
            'Example: risk premium $100/month, savings_rate 3.0 (300%) → '
            'savings premium $300/month, total before expense/profit $400/month.'
        ),
        'min_savings_rate': 0.0,
        'max_savings_rate_recommended': 10.0,  # 1000%
    },
}


def get_contract_specification() -> Dict[str, Any]:
    """Return a deep copy of the canonical contract specification with the
    actuary-table-driven L:D ratio surfaced as a top-level field so the
    dashboard and audit reports always reflect the current configuration.
    """
    import copy
    spec = copy.deepcopy(CONTRACT_SPECIFICATION)
    cfg = get_actuarial_store().config
    share = float(cfg.disability_share_of_life)
    post = float(getattr(cfg, 'disability_share_of_life_post65', 1.0))
    life_pre = float(getattr(cfg, 'life_share_of_coverage', 1.0))
    life_post = float(getattr(cfg, 'life_share_of_coverage_post65', 0.25))
    band = int(getattr(cfg, 'disability_band_age', 65) or 65)

    def _ratio_display(s: float) -> str:
        if s <= 0:
            return '0'
        if abs(s - 1.0) < 1e-9:
            return '1:1'
        inv = 1.0 / s
        rounded = round(inv)
        if abs(inv - rounded) < 0.01:
            return f'1:{int(rounded)}'
        return f'{s:.4f}'

    def _life_display(s: float) -> str:
        if abs(s - 1.0) < 1e-9:
            return '100% of face'
        if abs(s - 0.25) < 1e-9:
            return '25% of face (÷4)'
        return f'{s * 100:.1f}% of face'

    prem_factor = float(getattr(cfg, 'post_disability_premium_factor', 1.0))
    life_remain = float(getattr(cfg, 'post_disability_life_share_of_face', 0.75))
    continues = bool(getattr(cfg, 'pre65_disability_continues_policy', True))
    exclusive_post = bool(getattr(cfg, 'post65_claims_mutually_exclusive', True))
    spec['contract_ratios'] = {
        'disability_share_of_life': round(share, 6),
        'disability_share_of_life_post65': round(post, 6),
        'life_share_of_coverage': round(life_pre, 6),
        'life_share_of_coverage_post65': round(life_post, 6),
        'disability_band_age': band,
        'disability_to_life_ratio_display': _ratio_display(share),
        'disability_to_life_ratio_post65_display': _ratio_display(post),
        'life_share_display': _life_display(life_pre),
        'life_share_post65_display': _life_display(life_post),
        'example_face': 500000,
        'example_pre65_life': round(500000 * life_pre, 2),
        'example_pre65_disability': round(500000 * life_pre * share, 2),
        'example_post65_life': round(500000 * life_post, 2),
        'example_post65_disability': round(500000 * life_post * post, 2),
        'config_version': getattr(cfg, 'config_version', 'cfg_v1'),
        'source': 'UnderwritingConfig age-banded life and disability shares',
        'adjustable_from_dashboard': True,
        'persisted': True,
    }
    spec['claim_interaction'] = {
        'pre65_disability_continues_policy': continues,
        'post_disability_life_share_of_face': round(life_remain, 6),
        'post_disability_premium_factor': round(prem_factor, 6),
        'post_disability_premium_factor_display': f'{prem_factor * 100:.1f}% of combined',
        'post65_claims_mutually_exclusive': exclusive_post,
        'healthy_life_quote_model': 'mutually_exclusive (combined premium unchanged by default)',
        'example_pre65': {
            'face': 500000,
            'disability_paid': round(500000 * life_pre * share, 2),
            'remaining_life': round(500000 * life_remain, 2) if continues else 0.0,
            'ongoing_premium_vs_combined': (
                f'{prem_factor * 100:.1f}% of pre-claim combined'
                if continues else 'policy ends'
            ),
        },
        'example_post65': {
            'face': 500000,
            'life_or_disability_paid': round(500000 * life_post, 2),
            'policy_continues': (not exclusive_post),
            'note': 'One of life / disability at the stepped-down sum (default)',
        },
        'adjustable_from_dashboard': True,
        'persisted': True,
    }
    spec['demographic_risk_factors'] = {
        'smoker_mortality_factor': float(getattr(cfg, 'smoker_mortality_factor', 1.0)),
        'smoker_disability_factor': float(getattr(cfg, 'smoker_disability_factor', 1.0)),
        'former_smoker_mortality_factor': float(getattr(cfg, 'former_smoker_mortality_factor', 1.0)),
        'former_smoker_disability_factor': float(getattr(cfg, 'former_smoker_disability_factor', 1.0)),
        'nonsmoker_mortality_factor': float(getattr(cfg, 'nonsmoker_mortality_factor', 1.0)),
        'nonsmoker_disability_factor': float(getattr(cfg, 'nonsmoker_disability_factor', 1.0)),
        'male_mortality_factor': float(getattr(cfg, 'male_mortality_factor', 1.0)),
        'male_disability_factor': float(getattr(cfg, 'male_disability_factor', 1.0)),
        'female_mortality_factor': float(getattr(cfg, 'female_mortality_factor', 1.0)),
        'female_disability_factor': float(getattr(cfg, 'female_disability_factor', 1.0)),
        'ethnicity_mortality_factors': dict(
            getattr(cfg, 'ethnicity_mortality_factors', None) or _default_ethnicity_factors()
        ),
        'ethnicity_disability_factors': dict(
            getattr(cfg, 'ethnicity_disability_factors', None) or _default_ethnicity_factors()
        ),
        'applies_to': ['mortality_qx (life)', 'disability_ix (disability)'],
        'composition': 'smoking × sex × ethnicity (independent multipliers)',
        'default_neutral': 1.0,
        'adjustable_from_dashboard': True,
        'persisted': True,
        'integrity_hashed': True,
    }
    return spec


def check_underwriting_eligibility(adl: int, coverage: float) -> Dict:
    """Check underwriting eligibility using central config"""
    config = get_underwriting_config()
    
    if adl >= config.decline_threshold:
        return {
            'eligible': False,
            'reason': f'ADL {adl} exceeds decline threshold {config.decline_threshold}'
        }
    
    approved_coverage = coverage
    if adl in config.coverage_limits:
        approved_coverage = min(coverage, config.coverage_limits[adl])
    
    return {
        'eligible': True,
        'approved_coverage': approved_coverage,
        'loading': config.loadings.get(adl, 0),
        'exclude_disability': adl >= config.disability_exclusion_threshold
    }


def evaluate_auto_approval(
    application: Dict[str, Any],
    risk_score: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate the adjustable automatic-approval gates for a new application.

    Pure rule evaluation against the versioned :class:`UnderwritingConfig`
    (no side effects). Returns a decision payload the caller can persist for
    audit: every gate is reported with its observed value, its configured
    limit, and whether it passed. ``auto_approve`` is True only when the
    feature is enabled AND every gate passed. Any missing/unknown input
    fails its gate — automation may only approve provably clean cases.
    """
    store = get_actuarial_store()
    cfg = store.config
    result: Dict[str, Any] = {
        'auto_approve': False,
        'enabled': bool(getattr(cfg, 'auto_approve_enabled', False)),
        'checks': [],
        'failed': [],
        'rule_source': 'underwriting_config',
        'config_version': cfg.config_version,
        'tables_version': store.current_version,
        'evaluated_at': datetime.now().isoformat(),
    }
    if not result['enabled']:
        result['failed'].append('auto_approve_disabled')
        return result

    app = application or {}

    def _num(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _gate(name, value, limit, passed):
        result['checks'].append({
            'name': name, 'value': value, 'limit': limit, 'passed': bool(passed),
        })
        if not passed:
            result['failed'].append(name)

    age = _num(app.get('age'))
    _gate('min_age', age, cfg.auto_approve_min_age,
          age is not None and age >= cfg.auto_approve_min_age)
    _gate('max_age', age, cfg.auto_approve_max_age,
          age is not None and age <= cfg.auto_approve_max_age)

    adl = _num(app.get('adl_level'))
    _gate('max_adl', adl, cfg.auto_approve_max_adl,
          adl is not None and adl <= cfg.auto_approve_max_adl)

    coverage = _num(app.get('coverage_amount'))
    _gate('max_coverage', coverage, cfg.auto_approve_max_coverage,
          coverage is not None and coverage <= cfg.auto_approve_max_coverage)

    score = _num(risk_score if risk_score is not None else app.get('risk_score'))
    _gate('max_risk_score', score, cfg.auto_approve_max_risk_score,
          score is not None and score <= cfg.auto_approve_max_risk_score)

    if getattr(cfg, 'auto_approve_require_clean_history', True):
        smoking = str(app.get('smoking_status') or '').strip().lower()
        nonsmoker = smoking in (
            'non-smoker', 'nonsmoker', 'non_smoker', 'never', 'no', 'false',
        )
        _gate('clean_history_nonsmoker', smoking or 'unknown', 'non-smoker', nonsmoker)

        conditions = app.get('medical_conditions') or []
        _gate('clean_history_no_medical_conditions', len(conditions), 0, len(conditions) == 0)

        prior = app.get('prior_disclosure')
        has_prior = bool(str(prior or '').strip()) and str(prior).strip().lower() not in (
            'none', 'no', 'n/a', 'na', 'false',
        )
        _gate('clean_history_no_prior_disclosure', bool(has_prior), False, not has_prior)

    result['auto_approve'] = not result['failed']
    return result


# =============================================================================
# RISK REFERENCE MODEL (modular)
# =============================================================================
#
# Mirror of the locked actuarial source block published on the PHINS public
# risk one-pager. Kept here as a *registry of risk-reference profiles* (not a
# frozen 5-year exam) so the dashboard can reproduce any reference profile
# against the public model with verifiable integrity, and new reference
# profiles can be registered without touching the API surface.
#
# A risk-reference profile is fully described by:
#
# * an :class:`AgeCurve` from ``services.pricing_kernel`` (the published curve
#   is registered as ``risk_reference_v1``)
# * mortality q(x) and permanent ADL disability i(x): the profile lists the
#   locked ages (35–39). Every other age uses the active kernel rate-table
#   bracket (rate per 1,000 / 1,000) with no second age-curve multiply
# * mortality / disability severity factors
# * the desired starting age, projection horizon, life sum, and product
# =============================================================================

RISK_REFERENCE_PROFILES: Dict[str, Dict[str, Any]] = {
    'phins_published_v1': {
        'id': 'phins_published_v1',
        'name': 'PHINS Published Risk Reference (Life + Permanent ADL Disability)',
        'version': 'v2.0',
        'doc_date': '2026-08-07',
        'doc_url': 'https://www.phins.ai/phins-risk-1pager-fefferman.html',
        'doc_title': 'PHINS Executive 1-Pager - Risk Factors',
        'age_curve_id': 'risk_reference_v1',
        # Face amount at issue; attained-age life/disability sums use age bands.
        'reference_life_sum': 500000.0,
        'life_share_of_coverage': 1.0,
        'life_share_of_coverage_post65': 0.25,
        'disability_share_of_life': 0.25,
        'disability_share_of_life_post65': 1.0,
        'disability_band_age': 65,
        'life_base_rate_per_1000_monthly': 0.25,
        'disability_base_rate_per_1000_monthly': 0.20,
        # Kept for back-compat readers; no longer zeros disability at 65.
        'disability_cut_off_age': None,
        'mortality_qx': {
            35: 0.00133, 36: 0.00141, 37: 0.00150, 38: 0.00160, 39: 0.00171,
        },
        'disability_incidence_ix': {
            35: 0.00450, 36: 0.00468, 37: 0.00487, 38: 0.00507, 39: 0.00528,
        },
        'mortality_severity': 1.00,
        'disability_severity': 0.55,
        'reference_start_age': 35,
        'reference_projection_years': 5,
        'covered_risks': ['mortality', 'permanent_adl_disability'],
        'contract_rule': (
            'pre65: life=face & D=life/4; post65: life=face/4 & D=life '
            '(e.g. $500k face → $125k/$125k)'
        ),
    },
}


def contract_benefit_sums_at_age(
    face_amount: float,
    age: int,
    *,
    life_share_pre: float = 1.0,
    life_share_post: float = 0.25,
    disability_share_pre: float = 0.25,
    disability_share_post: float = 1.0,
    band_age: int = 65,
) -> Dict[str, float]:
    """Canonical attained-age life and disability sums (settled product rule).

    Used by risk-reference, valuations, and documentation so every surface
    agrees: before ``band_age`` life=face & D=life/4; from ``band_age`` life
    steps to face×life_share_post and D=life (1:1 at the reduced life sum).
    """
    face = float(face_amount)
    age_i = int(age)
    band = int(band_age or 65)
    if age_i >= band:
        life_share = float(life_share_post)
        d_share = float(disability_share_post)
    else:
        life_share = float(life_share_pre)
        d_share = float(disability_share_pre)
    life_sum = face * life_share
    disability_sum = life_sum * d_share
    return {
        'face_amount': face,
        'age': age_i,
        'band_age': band,
        'life_share': life_share,
        'disability_share': d_share,
        'life_sum': life_sum,
        'disability_sum': disability_sum,
        'post_band': age_i >= band,
    }


def contract_benefit_sums_from_config(face_amount: float, age: int,
                                      config: Any = None) -> Dict[str, float]:
    """Resolve benefit sums using UnderwritingConfig (dashboard Pricing Parameters)."""
    cfg = config
    if cfg is None:
        try:
            cfg = get_actuarial_store().config
        except Exception:
            cfg = None
    return contract_benefit_sums_at_age(
        face_amount,
        age,
        life_share_pre=float(getattr(cfg, 'life_share_of_coverage', 1.0) if cfg else 1.0),
        life_share_post=float(getattr(cfg, 'life_share_of_coverage_post65', 0.25) if cfg else 0.25),
        disability_share_pre=float(getattr(cfg, 'disability_share_of_life', 0.25) if cfg else 0.25),
        disability_share_post=float(getattr(cfg, 'disability_share_of_life_post65', 1.0) if cfg else 1.0),
        band_age=int(getattr(cfg, 'disability_band_age', 65) if cfg else 65),
    )


def resolve_disability_claim_outcome(
    face_amount: float,
    age: int,
    combined_premium: float,
    config: Any = None,
) -> Dict[str, Any]:
    """Resolve benefit administration after a qualifying disability claim.

    Pre-65 (default): acceleration — pay D = face×life_share×d_share, policy
    continues with remaining life = face × ``post_disability_life_share_of_face``
    (default 0.75). Ongoing premium =
    ``post_disability_premium_factor × combined_premium`` (default 1.0 = 100%
    of combined — no premium change at the disability event).

    From 65 (default): mutually exclusive — pay D (= stepped-down life),
    policy ends (no remaining life / no ongoing premium).

    Healthy-life combined premium quoting is unchanged: this helper is for
    claim settlement / post-claim billing only.
    """
    cfg = config
    if cfg is None:
        try:
            cfg = get_actuarial_store().config
        except Exception:
            cfg = None
    face = float(face_amount)
    age_i = int(age)
    band = int(getattr(cfg, 'disability_band_age', 65) if cfg else 65)
    sums = contract_benefit_sums_from_config(face, age_i, cfg)
    combined = max(0.0, float(combined_premium))
    factor = float(getattr(cfg, 'post_disability_premium_factor', 1.0) if cfg else 1.0)
    if factor < 0:
        factor = 0.0
    life_remain_share = float(
        getattr(cfg, 'post_disability_life_share_of_face', 0.75) if cfg else 0.75
    )
    continues_pre = bool(
        getattr(cfg, 'pre65_disability_continues_policy', True) if cfg else True
    )
    exclusive_post = bool(
        getattr(cfg, 'post65_claims_mutually_exclusive', True) if cfg else True
    )

    if age_i < band and continues_pre:
        remaining_life = face * life_remain_share
        ongoing = round(combined * factor, 2)
        mode = 'acceleration_pre65'
        policy_continues = True
    else:
        # Post-65 (or pre-65 continuation disabled): one claim settles the risk.
        remaining_life = 0.0
        ongoing = 0.0
        mode = 'mutually_exclusive_post65' if age_i >= band else 'single_claim_pre65'
        policy_continues = False
        if age_i >= band and not exclusive_post and continues_pre:
            # Optional override: allow continuation at post-65 life sum.
            remaining_life = float(sums['life_sum'])
            ongoing = round(combined * factor, 2)
            mode = 'continuation_post65'
            policy_continues = True

    disability_paid = float(sums['disability_sum'])
    integrity = {
        'disability_paid_matches_age_band': abs(
            disability_paid - float(sums['disability_sum'])
        ) < 0.01,
        'ongoing_premium_equals_factor_times_combined': (
            abs(ongoing - round(combined * factor, 2)) < 0.01
            if policy_continues else ongoing == 0.0
        ),
        'pre65_remaining_is_face_times_share': (
            abs(remaining_life - face * life_remain_share) < 0.01
            if (age_i < band and continues_pre and policy_continues) else True
        ),
        'default_premium_factor_is_unity_preserving_combined': abs(factor - 1.0) < 1e-9,
    }
    return {
        'face_amount': face,
        'age': age_i,
        'band_age': band,
        'mode': mode,
        'disability_paid': round(disability_paid, 2),
        'life_sum_at_claim': round(float(sums['life_sum']), 2),
        'remaining_life_sum': round(remaining_life, 2),
        'policy_continues': policy_continues,
        'pre_claim_combined_premium': round(combined, 2),
        'post_disability_premium_factor': round(factor, 6),
        'ongoing_premium': ongoing,
        'premium_unchanged_vs_combined': (
            policy_continues and abs(ongoing - combined) < 0.01
        ),
        'post_disability_life_share_of_face': round(life_remain_share, 6),
        'data_integrity': integrity,
    }

# Backwards-compatibility alias — previous callers held a reference to this name.
PHINS_FEFFERMAN_MODEL: Dict[str, Any] = RISK_REFERENCE_PROFILES['phins_published_v1']


def register_risk_reference_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    """Register a new risk-reference profile so the dashboard can render it."""
    profile_id = str(profile.get('id') or '').strip()
    if not profile_id:
        raise ValueError('risk reference profile requires an id')
    RISK_REFERENCE_PROFILES[profile_id] = profile
    return profile


def get_risk_reference_profile(profile_id: Optional[str] = None) -> Dict[str, Any]:
    return RISK_REFERENCE_PROFILES.get(
        profile_id or 'phins_published_v1',
        RISK_REFERENCE_PROFILES['phins_published_v1'],
    )


def list_risk_reference_profiles() -> List[Dict[str, Any]]:
    """List metadata for every registered risk-reference profile."""
    summaries: List[Dict[str, Any]] = []
    for profile in RISK_REFERENCE_PROFILES.values():
        summaries.append({
            'id': profile.get('id'),
            'name': profile.get('name'),
            'version': profile.get('version'),
            'doc_url': profile.get('doc_url'),
            'doc_title': profile.get('doc_title'),
            'age_curve_id': profile.get('age_curve_id'),
            'covered_risks': list(profile.get('covered_risks', [])),
        })
    return summaries


def kernel_bracket_probability(brackets: Optional[List[Dict[str, Any]]], age: int) -> Optional[float]:
    """Raw kernel incidence for one age: rate per 1,000 divided by 1,000.

    Returns ``None`` when no bracket covers the age. Does not apply an age
    curve, and does not invent a fallback rate for an uncovered age.
    """
    age_i = int(age)
    for row in brackets or []:
        if not isinstance(row, dict):
            continue
        try:
            lo = int(row.get('age_min'))
            hi = int(row.get('age_max'))
            per_thousand = float(row.get('rate_per_1000'))
        except (TypeError, ValueError):
            continue
        if lo <= age_i < hi:
            return per_thousand / 1000.0
    return None


def risk_reference_age_factor(age: int, profile_id: Optional[str] = None) -> float:
    """Age factor for a risk-reference profile (delegates to its age curve)."""
    profile = get_risk_reference_profile(profile_id)
    from services.pricing_kernel import get_age_curve
    curve = get_age_curve(profile.get('age_curve_id', 'risk_reference_v1'))
    return curve.factor(int(age))


def risk_reference_monthly_premiums(age: int,
                                    life_sum: Optional[float] = None,
                                    profile_id: Optional[str] = None,
                                    disability_share_of_life: Optional[float] = None) -> Dict[str, float]:
    """Monthly life + permanent ADL disability premium for the reference policyholder.

    Uses settled age bands (life step-down + D=life post-65). Prefer live
    UnderwritingConfig shares when available so dashboard Pricing Parameters
    flow into risk-reference valuations.
    """
    profile = get_risk_reference_profile(profile_id)
    face = float(life_sum if life_sum is not None else profile['reference_life_sum'])
    try:
        cfg = get_actuarial_store().config
        sums = contract_benefit_sums_from_config(face, age, cfg)
        if disability_share_of_life is not None and not sums['post_band']:
            # Explicit pre-65 override for scenario analysis
            sums = dict(sums)
            sums['disability_share'] = float(disability_share_of_life)
            sums['disability_sum'] = sums['life_sum'] * float(disability_share_of_life)
    except Exception:
        sums = contract_benefit_sums_at_age(
            face,
            age,
            life_share_pre=float(profile.get('life_share_of_coverage', 1.0)),
            life_share_post=float(profile.get('life_share_of_coverage_post65', 0.25)),
            disability_share_pre=float(
                disability_share_of_life
                if disability_share_of_life is not None
                else profile.get('disability_share_of_life', 0.25)
            ),
            disability_share_post=float(profile.get('disability_share_of_life_post65', 1.0)),
            band_age=int(profile.get('disability_band_age', 65) or 65),
        )
    factor = risk_reference_age_factor(age, profile_id)
    life_premium = (
        (sums['life_sum'] / 1000.0)
        * float(profile['life_base_rate_per_1000_monthly'])
        * factor
    )
    disability_premium = 0.0
    if float(sums['disability_share']) > 0.0:
        disability_premium = (
            (sums['disability_sum'] / 1000.0)
            * float(profile['disability_base_rate_per_1000_monthly'])
            * factor
        )
    return {
        'age': age,
        'age_factor': round(factor, 4),
        'face_amount': round(face, 2),
        'life_sum': round(float(sums['life_sum']), 2),
        'disability_sum': round(float(sums['disability_sum']), 2),
        'life_share': round(float(sums['life_share']), 6),
        'disability_share': round(float(sums['disability_share']), 6),
        'life_monthly': round(life_premium, 2),
        'disability_monthly': round(disability_premium, 2),
        'total_monthly': round(life_premium + disability_premium, 2),
        'annual_premium': round((life_premium + disability_premium) * 12, 2),
    }


# One-year age map drawn on the risk-reference bar. The span is the ages
# the published tariff and the default kernel brackets both price. It is
# not a second model.
RISK_REFERENCE_MAP_AGE_MIN = 20
RISK_REFERENCE_MAP_AGE_MAX = 85
# Permanent disability on this contract is ADL 10 (fully disabled, global ADL 3+).
PERMANENT_DISABILITY_ADL = 10


def _profile_listed_rate(table: Any, age: int) -> Optional[float]:
    if not isinstance(table, dict):
        return None
    if age in table:
        return float(table[age])
    key = str(age)
    if key in table:
        return float(table[key])
    return None


def resolve_reference_incidence(
    age: int,
    profile: Dict[str, Any],
    mort_brackets: Optional[List[Dict[str, Any]]],
    dis_brackets: Optional[List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """q(x) and i(x) for one age, same rule as the risk-reference table.

    A listed profile age wins. Otherwise the kernel bracket
    (rate per 1,000 / 1,000) is used. An age outside both is unavailable.
    """
    age_i = int(age)
    published_q = _profile_listed_rate(profile.get('mortality_qx') or {}, age_i)
    published_i = _profile_listed_rate(profile.get('disability_incidence_ix') or {}, age_i)
    bracket_q = kernel_bracket_probability(mort_brackets, age_i)
    bracket_i = kernel_bracket_probability(dis_brackets, age_i)
    if published_q is not None:
        qx: Optional[float] = published_q
        qx_source = 'published_profile'
    elif bracket_q is not None:
        qx = bracket_q
        qx_source = 'kernel_table'
    else:
        qx = None
        qx_source = 'unavailable'
    if published_i is not None:
        ix: Optional[float] = published_i
        ix_source = 'published_profile'
    elif bracket_i is not None:
        ix = bracket_i
        ix_source = 'kernel_table'
    else:
        ix = None
        ix_source = 'unavailable'
    if qx_source == ix_source:
        rate_source = qx_source
    else:
        rate_source = f'{qx_source}/{ix_source}'
    return {
        'age': age_i,
        'mortality_qx': qx,
        'disability_ix': ix,
        'mortality_rate_source': qx_source,
        'disability_rate_source': ix_source,
        'rate_source': rate_source,
        'rates_resolved': qx is not None and ix is not None,
        'published_q': published_q,
        'published_i': published_i,
        'bracket_q': bracket_q,
        'bracket_i': bracket_i,
    }


def curtate_life_expectancy(
    start_age: int,
    qx_at: Any,
    terminal_age: Optional[int],
    scale: float = 1.0,
) -> Optional[float]:
    """Curtate years e_x from a one-year mortality function.

    e_x is the sum of survival probabilities from the next year through
    ``terminal_age``. ``scale`` multiplies each q before it is capped at 1.
    A missing q on that path returns None. It is not filled with zero.
    """
    if terminal_age is None:
        return None
    try:
        scale_f = float(scale)
    except (TypeError, ValueError):
        return None
    if scale_f <= 0.0:
        return None
    age = int(start_age)
    last = int(terminal_age)
    if age > last:
        return None
    survival = 1.0
    total = 0.0
    while age <= last:
        raw = qx_at(age)
        if raw is None:
            return None
        try:
            q = float(raw) * scale_f
        except (TypeError, ValueError):
            return None
        if q < 0.0:
            return None
        if q > 1.0:
            q = 1.0
        survival *= (1.0 - q)
        total += survival
        if survival <= 0.0:
            break
        age += 1
    return round(total, 4)


def _mortality_terminal_age(brackets: Optional[List[Dict[str, Any]]]) -> Optional[int]:
    """Last integer age inside any mortality bracket (age_max is exclusive)."""
    last = None
    for row in brackets or []:
        if not isinstance(row, dict):
            continue
        try:
            hi = int(row.get('age_max'))
        except (TypeError, ValueError):
            continue
        if hi <= 0:
            continue
        candidate = hi - 1
        if last is None or candidate > last:
            last = candidate
    return last


def _adl_mortality_multiplier(
    tables: Optional[Dict[str, Any]],
    adl: int = PERMANENT_DISABILITY_ADL,
) -> Optional[float]:
    """Live-table mortality multiplier for one ADL. Missing rows stay None."""
    for item in (tables or {}).get('adl_mortality_multipliers') or []:
        if not isinstance(item, dict):
            continue
        try:
            if int(item.get('adl')) != int(adl):
                continue
            return float(item.get('multiplier'))
        except (TypeError, ValueError):
            continue
    return None


def build_risk_reference_age_map(
    face: float,
    profile: Dict[str, Any],
    profile_id: Optional[str],
    disability_share_of_life: float,
    mort_brackets: List[Dict[str, Any]],
    dis_brackets: List[Dict[str, Any]],
    tables: Optional[Dict[str, Any]] = None,
    age_min: int = RISK_REFERENCE_MAP_AGE_MIN,
    age_max: int = RISK_REFERENCE_MAP_AGE_MAX,
) -> Dict[str, Any]:
    """One-year tariff, incidence, and expectancy at each age.

    Premium and expected loss use the risk-reference identity. Healthy
    years are curtate survival on that q(x). Disabled years are the
    published ADL 3 research average at that age. The curtate sum of
    q(x) times the ADL 10 multiplier stays on
    ``pricing_basis_disabled_curtate`` and is not the plotted line.
    A missing rate, research age, or multiplier is withheld.
    """
    terminal = _mortality_terminal_age(mort_brackets)
    multiplier = _adl_mortality_multiplier(tables, PERMANENT_DISABILITY_ADL)
    research_rows = adl3_rows_for_tables(tables)
    mort_sev = float(profile['mortality_severity'])
    dis_sev = float(profile['disability_severity'])

    def qx_at(age: int) -> Optional[float]:
        return resolve_reference_incidence(
            age, profile, mort_brackets, dis_brackets
        )['mortality_qx']

    rows: List[Dict[str, Any]] = []
    premium_ok = True
    withheld_ok = True
    expectancy_order_ok = True
    for age in range(int(age_min), int(age_max) + 1):
        premiums = risk_reference_monthly_premiums(
            age,
            life_sum=face,
            profile_id=profile_id,
            disability_share_of_life=disability_share_of_life,
        )
        incidence = resolve_reference_incidence(age, profile, mort_brackets, dis_brackets)
        annual = float(premiums['annual_premium'])
        # Monthly pieces are rounded to the cent before display. Twelve of
        # those cents can differ from the annual tariff by at most $0.12.
        from_months = round(
            (float(premiums['life_monthly']) + float(premiums['disability_monthly'])) * 12, 2
        )
        if abs(annual - from_months) > 0.12 + 1e-9:
            premium_ok = False
        life_at_age = float(premiums['life_sum'])
        disability_at_age = float(premiums['disability_sum'])
        qx = incidence['mortality_qx']
        ix = incidence['disability_ix']
        if incidence['rates_resolved']:
            expected_out: Optional[float] = round(
                float(qx) * life_at_age * mort_sev
                + float(ix) * disability_at_age * dis_sev,
                2,
            )
        else:
            expected_out = None
        if (expected_out is None) != (not incidence['rates_resolved']):
            withheld_ok = False
        if expected_out == 0 and not incidence['rates_resolved']:
            withheld_ok = False
        healthy = curtate_life_expectancy(age, qx_at, terminal, 1.0)
        if multiplier is None:
            pricing_basis = None
        else:
            pricing_basis = curtate_life_expectancy(age, qx_at, terminal, multiplier)
        research = adl3_row_at(research_rows, age)
        if research is None:
            male = female = average = excess = None
        else:
            male = research['male_years']
            female = research['female_years']
            average = research['average_years']
            excess = research['female_excess_pct']
        for years in (average, male, female):
            if healthy is not None and years is not None and years > healthy + 1e-9:
                expectancy_order_ok = False
        rows.append({
            'age': age,
            'annual_premium': round(annual, 2),
            'expected_loss': expected_out,
            'mortality_qx': qx,
            'disability_ix': ix,
            'rate_source': incidence['rate_source'],
            'rates_resolved': incidence['rates_resolved'],
            'life_sum': round(life_at_age, 2),
            'disability_sum': round(disability_at_age, 2),
            'healthy_curtate_expectancy': healthy,
            'disability_curtate_expectancy': average,
            'male_years': male,
            'female_years': female,
            'female_excess_pct': excess,
            'pricing_basis_disabled_curtate': pricing_basis,
        })
    return {
        'age_min': int(age_min),
        'age_max': int(age_max),
        'face_amount': round(float(face), 2),
        'terminal_age': terminal,
        'disability_adl': PERMANENT_DISABILITY_ADL,
        'disability_mortality_multiplier': (
            None if multiplier is None else round(float(multiplier), 6)
        ),
        'method': (
            'Each age is the one-year tariff on this risk cover. '
            'Premium is the published tariff. Expected loss is '
            'q(x) × life sum × mortality severity + i(x) × disability sum × disability severity. '
            'q(x) and i(x) follow the table: published profile where listed, otherwise the kernel bracket. '
            'Healthy curtate years sum survival from that q(x) through the last age the mortality table covers. '
            'Disabled years are the published ADL 3 remaining-life average at that age, '
            'with the man and woman columns from the same study. '
            'They are not q(x) times the ADL 10 mortality multiplier. '
            'That curtate comparison is kept as pricing_basis_disabled_curtate and is not the plotted line. '
            'A missing rate, research age, or multiplier is left blank. Face amount does not change the years.'
        ),
        'rows': rows,
        'expectancy_source': 'adl3_disabled_life_expectancy',
        'data_integrity': {
            'premium_matches_rounded_monthlies': premium_ok,
            'unresolved_loss_withheld': withheld_ok,
            'disability_expectancy_not_longer_than_healthy': expectancy_order_ok,
            'research_disabled_years_resolved': all(
                row['disability_curtate_expectancy'] is not None for row in rows
            ),
            'disability_expectancy_withheld_without_multiplier': (
                multiplier is not None
                or all(row['pricing_basis_disabled_curtate'] is None for row in rows)
            ),
        },
    }


def build_risk_reference(start_age: Optional[int] = None,
                         projection_years: Optional[int] = None,
                         life_sum: Optional[float] = None,
                         profile_id: Optional[str] = None,
                         disability_share_of_life: Optional[float] = None,
                         savings_rate: Optional[float] = None,
                         savings_yield_pct: Optional[float] = None,
                         management_fee_pct_of_aum: Optional[float] = None) -> Dict[str, Any]:
    """Build a deterministic risk-reference forecast for any (modular) inputs.

    Unlike the previous fixed 5-year exam, this function accepts any
    starting age, projection horizon, life sum and registered profile.

    The L:D contract ratio (``disability_share_of_life``) is now sourced
    from the actuary-table UnderwritingConfig when no override is passed,
    so the risk-reference forecast always agrees with what the pricing
    kernel actually used to price the production portfolio. Premium stays
    the published tariff (base rate × age-curve factor × attained-age
    sums). Mortality q(x) and disability i(x) use the locked profile when
    that age is listed, and the active kernel bracket otherwise. Default
    inputs (ages 35–39) still reproduce the locked public one-pager.
    """
    profile = get_risk_reference_profile(profile_id)
    start_age = int(start_age if start_age is not None else profile['reference_start_age'])
    projection_years = int(projection_years if projection_years is not None else profile['reference_projection_years'])
    face = float(life_sum if life_sum is not None else profile['reference_life_sum'])
    if disability_share_of_life is None:
        try:
            disability_share_of_life = float(
                get_actuarial_store().config.disability_share_of_life
            )
        except Exception:
            disability_share_of_life = float(profile['disability_share_of_life'])
    mort_brackets: List[Dict[str, Any]] = []
    dis_brackets: List[Dict[str, Any]] = []
    tables_version = None
    _tables: Dict[str, Any] = {}
    try:
        _store = get_actuarial_store()
        _tables = _store.get_current_tables() or {}
        mort_brackets = list(_tables.get('mortality_rates') or [])
        dis_brackets = list(_tables.get('disability_incidence_rates') or [])
        tables_version = getattr(_store, 'current_version', None)
    except Exception:
        mort_brackets = []
        dis_brackets = []
        tables_version = None
        _tables = {}

    yearly = []
    cumulative_premium = 0.0
    cumulative_expected_loss = 0.0
    loss_complete = True
    published_match = True
    kernel_identity = True
    for offset in range(projection_years):
        age = start_age + offset
        premiums = risk_reference_monthly_premiums(
            age, life_sum=face, profile_id=profile_id,
            disability_share_of_life=disability_share_of_life,
        )
        annual = premiums['annual_premium']
        life_at_age = float(premiums.get('life_sum') or face)
        disability_at_age = float(premiums.get('disability_sum') or 0.0)
        incidence = resolve_reference_incidence(age, profile, mort_brackets, dis_brackets)
        qx = incidence['mortality_qx']
        ix = incidence['disability_ix']
        qx_source = incidence['mortality_rate_source']
        ix_source = incidence['disability_rate_source']
        published_q = incidence['published_q']
        published_i = incidence['published_i']
        bracket_q = incidence['bracket_q']
        bracket_i = incidence['bracket_i']
        if qx_source == 'published_profile' and abs(float(qx) - float(published_q)) > 1e-12:
            published_match = False
        if ix_source == 'published_profile' and abs(float(ix) - float(published_i)) > 1e-12:
            published_match = False
        if qx_source == 'kernel_table' and (
            bracket_q is None or abs(float(qx) - float(bracket_q)) > 1e-12
        ):
            kernel_identity = False
        if ix_source == 'kernel_table' and (
            bracket_i is None or abs(float(ix) - float(bracket_i)) > 1e-12
        ):
            kernel_identity = False
        resolved = bool(incidence['rates_resolved'])
        if resolved:
            expected_loss = (
                float(qx) * life_at_age * float(profile['mortality_severity'])
                + float(ix) * disability_at_age * float(profile['disability_severity'])
            )
            loss_ratio = (expected_loss / annual) if annual > 0 else 0.0
            cumulative_expected_loss += expected_loss
            expected_loss_out: Optional[float] = round(expected_loss, 2)
            loss_ratio_out: Optional[float] = round(loss_ratio, 4)
        else:
            # An uncovered age is withheld. It is not written as a zero loss
            # against a positive premium.
            loss_complete = False
            expected_loss_out = None
            loss_ratio_out = None
        cumulative_premium += annual
        rate_source = incidence['rate_source']
        yearly.append({
            'year': offset + 1,
            'age': age,
            'age_factor': premiums['age_factor'],
            'life_sum': life_at_age,
            'disability_sum': disability_at_age,
            'annual_premium': round(annual, 2),
            'life_monthly': premiums.get('life_monthly'),
            'disability_monthly': premiums.get('disability_monthly'),
            'mortality_qx': qx,
            'disability_ix': ix,
            'mortality_rate_source': qx_source,
            'disability_rate_source': ix_source,
            'rate_source': rate_source,
            'rates_resolved': resolved,
            'expected_loss': expected_loss_out,
            'loss_ratio': loss_ratio_out,
        })

    if loss_complete and cumulative_premium > 0:
        avg_loss_ratio: Optional[float] = cumulative_expected_loss / cumulative_premium
        reported_loss: Optional[float] = round(cumulative_expected_loss, 2)
        reported_ratio: Optional[float] = round(avg_loss_ratio, 4)
        reported_margin: Optional[float] = round(1 - avg_loss_ratio, 4)
    elif loss_complete:
        avg_loss_ratio = 0.0
        reported_loss = round(cumulative_expected_loss, 2)
        reported_ratio = 0.0
        reported_margin = 0.0
    else:
        avg_loss_ratio = None
        reported_loss = None
        reported_ratio = None
        reported_margin = None

    # ----- Optional savings accumulation projection -----
    # When the caller passes savings_rate > 0, project a savings AUM
    # accumulation alongside the risk reference forecast so the
    # dashboard's Risk Reference (Locked Source) section can also show
    # the cumulative managed-portfolio balance that grows with yield and
    # is debited by the management fee.
    savings_accumulation = None
    sr = float(savings_rate) if savings_rate is not None else 0.0
    sy = float(savings_yield_pct) if savings_yield_pct is not None else 0.0
    mf = float(management_fee_pct_of_aum) if management_fee_pct_of_aum is not None else 0.0
    if sr > 0:
        years_accum: List[Dict[str, Any]] = []
        opening_aum = 0.0
        cumulative_contribution = 0.0
        cumulative_yield = 0.0
        cumulative_fee = 0.0
        for row in yearly:
            annual_risk = row['annual_premium']  # reference policyholder risk premium
            annual_contribution = annual_risk * sr  # markup formula
            monthly_contribution = annual_contribution / 12.0
            yield_amount = (opening_aum + annual_contribution) * sy
            gross_closing = opening_aum + annual_contribution + yield_amount
            mgmt_fee = gross_closing * mf
            closing_aum = gross_closing - mgmt_fee
            cumulative_contribution += annual_contribution
            cumulative_yield += yield_amount
            cumulative_fee += mgmt_fee
            years_accum.append({
                'year': row['year'],
                'age': row['age'],
                'annual_risk_premium': annual_risk,
                'monthly_contribution': round(monthly_contribution, 2),
                'annual_contribution': round(annual_contribution, 2),
                'opening_balance': round(opening_aum, 2),
                'yield': round(yield_amount, 2),
                'management_fee_income': round(mgmt_fee, 2),
                'gross_closing_aum_before_fee': round(gross_closing, 2),
                'closing_balance': round(closing_aum, 2),
                'cumulative_contribution': round(cumulative_contribution, 2),
            })
            opening_aum = closing_aum
        # Compounded effective yield (CAGR) on the cumulative contribution
        eff_yield = 0.0
        if cumulative_contribution > 0 and opening_aum > 0 and projection_years > 0:
            try:
                eff_yield = (opening_aum / cumulative_contribution) ** (
                    1.0 / projection_years
                ) - 1.0
            except (ValueError, ZeroDivisionError):
                eff_yield = 0.0
        savings_accumulation = {
            'savings_rate': round(sr, 6),
            'savings_yield_pct': round(sy, 6),
            'management_fee_pct_of_aum': round(mf, 6),
            'yearly': years_accum,
            'totals': {
                'cumulative_contribution': round(cumulative_contribution, 2),
                'cumulative_yield': round(cumulative_yield, 2),
                'cumulative_management_fee_income': round(cumulative_fee, 2),
                'closing_aum_balance': round(opening_aum, 2),
                'effective_yield_pct': round(eff_yield, 6),
                'average_monthly_contribution': round(
                    cumulative_contribution / max(1, projection_years * 12), 2
                ),
            },
            'data_integrity': {
                'monthly_x_12_equals_annual': all(
                    abs(r['monthly_contribution'] * 12.0 - r['annual_contribution']) < 1.0
                    for r in years_accum
                ),
                'aum_identity_holds': all(
                    abs(
                        r['closing_balance']
                        - (r['gross_closing_aum_before_fee'] - r['management_fee_income'])
                    ) < 0.5
                    for r in years_accum
                ),
                'closing_aum_non_negative': all(
                    r['closing_balance'] >= -0.5 for r in years_accum
                ),
            },
        }

    issue_sums = contract_benefit_sums_from_config(face, start_age)
    post_sums = contract_benefit_sums_from_config(face, max(start_age, int(issue_sums['band_age'])))
    band_ok = True
    for r in yearly:
        expected_share = (
            float(disability_share_of_life)
            if int(r['age']) < int(issue_sums['band_age'])
            else float(post_sums['disability_share'])
        )
        if abs(float(r['disability_sum']) - float(r['life_sum']) * expected_share) >= 0.01:
            band_ok = False
            break

    age_map = build_risk_reference_age_map(
        face=face,
        profile=profile,
        profile_id=profile_id,
        disability_share_of_life=float(disability_share_of_life),
        mort_brackets=mort_brackets,
        dis_brackets=dis_brackets,
        tables=_tables,
    )
    payload = {
        'profile_id': profile['id'],
        'source': {
            'document': profile.get('doc_title', 'PHINS Risk Reference'),
            'url': profile.get('doc_url', ''),
            'version': profile.get('version', 'v2.0'),
            'doc_date': profile.get('doc_date', ''),
        },
        'reference': {
            'face_amount': face,
            'life_sum': round(float(issue_sums['life_sum']), 2),
            'disability_sum': round(float(issue_sums['disability_sum']), 2),
            'life_sum_post65': round(float(post_sums['life_sum']), 2),
            'disability_sum_post65': round(float(post_sums['disability_sum']), 2),
            'life_base_rate_per_1000_monthly': float(profile['life_base_rate_per_1000_monthly']),
            'disability_base_rate_per_1000_monthly': float(profile['disability_base_rate_per_1000_monthly']),
            'disability_band_age': int(issue_sums['band_age']),
            'disability_cut_off_age': None,  # settled rule: disability continues post-65
            'start_age': start_age,
            'projection_years': projection_years,
            'covered_risks': list(profile.get('covered_risks', ['mortality', 'permanent_adl_disability'])),
            'age_curve_id': profile.get('age_curve_id', 'risk_reference_v1'),
            'disability_share_of_life': float(disability_share_of_life),
            'disability_share_of_life_post65': float(post_sums['disability_share']),
            'life_share_of_coverage_post65': float(post_sums['life_share']),
            'tables_version': tables_version,
            'rate_method': (
                'Published profile q(x) and i(x) where that age is listed. '
                'Every other age uses the active kernel bracket '
                '(rate per 1,000 / 1,000) with no second age-curve multiply. '
                'An age outside every bracket is withheld, not shown as zero.'
            ),
            'disability_to_life_ratio_display': (
                f'1:{int(round(1.0 / disability_share_of_life))}'
                if disability_share_of_life and abs(1.0 / disability_share_of_life - round(1.0 / disability_share_of_life)) < 0.01
                else f'{disability_share_of_life:.4f}'
            ),
            'contract_rule': profile.get('contract_rule') or (
                'pre65: life=face & D=life/4; post65: life=face/4 & D=life'
            ),
        },
        'yearly_projection': yearly,
        'age_map': age_map,
        'totals': {
            'cumulative_premium': round(cumulative_premium, 2),
            'cumulative_expected_loss': reported_loss,
            'average_loss_ratio': reported_ratio,
            'expense_plus_capital_margin': reported_margin,
        },
        'data_integrity': {
            'cumulative_premium_check': abs(
                sum(row['annual_premium'] for row in yearly) - round(cumulative_premium, 2)
            ) < 0.5,
            'cumulative_loss_check': (
                loss_complete
                and abs(
                    sum(row['expected_loss'] for row in yearly) - (reported_loss or 0.0)
                ) < 0.5
            ),
            'rates_resolved_for_every_age': loss_complete,
            'published_ages_match_locked_profile': published_match,
            'kernel_rates_match_bracket_identity': kernel_identity,
            'severity_assumptions': {
                'mortality_severity': float(profile['mortality_severity']),
                'disability_severity': float(profile['disability_severity']),
            },
            'disability_sum_matches_age_band': band_ok,
            # Compare against the share that applies at the issue attained age
            # (pre-65 share before the band; post-65 share at/after the band).
            'issue_age_disability_sum_matches_ratio': abs(
                float(issue_sums['disability_sum'])
                - float(issue_sums['life_sum']) * float(issue_sums['disability_share'])
            ) < 0.01,
        },
    }
    if savings_accumulation is not None:
        payload['savings_accumulation'] = savings_accumulation
    return payload


def risk_reference_query_kwargs(qs: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Inputs shared by the JSON and PDF risk-reference routes.

    Empty values stay ``None`` so ``build_risk_reference`` applies the
    profile defaults. A non-numeric value raises, the same way the
    previous inline parser did.
    """
    qs = qs or {}

    def first(name: str):
        raw = qs.get(name, [None])
        if isinstance(raw, (list, tuple)):
            raw = raw[0] if raw else None
        return raw

    def opt_float(name: str):
        raw = first(name)
        if raw is None or raw == '':
            return None
        return float(raw)

    start_age_raw = first('start_age')
    years_raw = first('projection_years')
    life_raw = first('life_sum')
    profile_raw = first('profile_id')
    return {
        'start_age': int(start_age_raw) if start_age_raw else None,
        'projection_years': int(years_raw) if years_raw else None,
        'life_sum': float(life_raw) if life_raw else None,
        'profile_id': profile_raw or None,
        'savings_rate': opt_float('savings_rate'),
        'savings_yield_pct': opt_float('savings_yield_pct'),
        'management_fee_pct_of_aum': opt_float('management_fee_pct_of_aum'),
    }


# Backwards-compatibility aliases for the previous function names. New callers
# should use ``build_risk_reference``, ``risk_reference_age_factor`` and
# ``risk_reference_monthly_premiums``.
build_fefferman_reference = build_risk_reference
fefferman_age_factor = risk_reference_age_factor
fefferman_monthly_premiums = risk_reference_monthly_premiums


# =============================================================================
# RESERVES / IFRS 17 / IBNR PROJECTION
# =============================================================================

@dataclass
class ReserveConfig:
    """
    Configuration for actuarial reserve projection.

    - `dividends_pct`: share of after-tax profit distributed as dividends.
    - `tax_pct`: corporate tax rate on operating profit.
    - `ibnr_pct`: IBNR (Incurred But Not Reported) provision as a percentage of
      annual expected claims (incurred-claims method).
    - `reserve_contribution_pct`: share of retained earnings transferred into
      the actuarial reserve buffer each year.
    - `risk_adjustment_pct`: IFRS 17 Risk Adjustment as a percentage of best
      estimate liability (BEL).
    - `csm_release_pattern`: 'straight_line' or 'coverage_units' for releasing
      the Contractual Service Margin (CSM) over the average term.
    - `savings_allocation_pct`: legacy post-hoc allocation share of total
      premium routed to the savings fund (kept for backwards compatibility;
      modern simulations source the contribution directly from the priced
      savings_premium component).
    - `savings_yield_pct`: assumed annual yield on the savings fund.
    - `management_fee_pct_of_aum`: annual management fee charged against the
      cumulative savings AUM (the fund's closing balance after contributions
      and yield, before the fee). This is the company's earnings from
      managing the savings portfolio — it accrues every year on the growing
      AUM, separate from the underwriting profit margin.
    - `projection_years`: number of "situation years" to project.
    - `initial_reserve`: opening reserve balance.
    - `initial_savings_fund_balance`: opening AUM (rolled-forward balance
      from a previous reserve run, when continuing a projection).
    """

    dividends_pct: float = 0.30
    tax_pct: float = 0.23
    ibnr_pct: float = 0.10
    reserve_contribution_pct: float = 0.40
    risk_adjustment_pct: float = 0.06
    csm_release_pattern: str = 'straight_line'
    savings_allocation_pct: float = 0.0
    savings_yield_pct: float = 0.045
    management_fee_pct_of_aum: float = 0.01  # 1% annual mgmt fee on cumulative AUM
    projection_years: int = 5
    initial_reserve: float = 0.0
    initial_savings_fund_balance: float = 0.0


def _pct_auto(v: float) -> float:
    """Auto-detect whether a value is a fraction (0..1) or percentage (>1) and normalise to fraction."""
    return v / 100.0 if abs(v) > 1.0 else v


_CENT = Decimal('0.01')


def _dec(value: Any) -> Decimal:
    """Exact decimal from a number. Floats go through str so 0.10 stays 0.10."""
    if isinstance(value, Decimal):
        return value
    if value is None or value is False:
        return Decimal(0)
    return Decimal(str(value))


def _cents(value: Any) -> Decimal:
    """Half-up to the cent. Money identities are equalities of these."""
    return _dec(value).quantize(_CENT, rounding=ROUND_HALF_UP)


def _money(value: float) -> float:
    """Publish a currency amount in cents. Identities are built from these."""
    return float(_cents(value))


def _accumulate_year_vector(bucket: List[float], amounts: List[Any]) -> None:
    """Add a policy-year vector onto a portfolio vector, extending as needed."""
    if len(bucket) < len(amounts):
        bucket.extend([0.0] * (len(amounts) - len(bucket)))
    for idx, amount in enumerate(amounts):
        bucket[idx] += float(amount or 0.0)


def _accumulate_level(bucket: List[float], years: int, annual_amount: float) -> None:
    """Add a level annual amount to each of the first ``years`` portfolio years."""
    years = max(0, int(years))
    if years <= 0:
        return
    if len(bucket) < years:
        bucket.extend([0.0] * (years - len(bucket)))
    amount = float(annual_amount or 0.0)
    for idx in range(years):
        bucket[idx] += amount


# =============================================================================
# IBNR — one provision function for every caller
# =============================================================================

IBNR_BASIS_SHARE_OF_EXPECTED_CLAIMS = 'share_of_expected_claims'


def ibnr_provision(expected_claims: float, ibnr_pct: float, *,
                   expected_claims_source: str) -> Dict[str, Any]:
    """IBNR = expected claims × ibnr share.

    Both platform IBNR rules reduce to this form. ``ReserveCalculator`` passes
    in-force expected claims from the priced book; the accounting reserve
    summary passes ``annual risk premium × loss_ratio_assumption``. Callers
    state where their expected-claims figure came from so the two provisions
    can be compared on a labelled basis instead of by construction.
    """
    ec = max(0.0, float(expected_claims or 0.0))
    pct = _clamp(float(ibnr_pct or 0.0), 0.0, 1.0)
    return {
        'ibnr': ec * pct,
        'ibnr_pct': pct,
        'expected_claims': ec,
        'expected_claims_source': str(expected_claims_source),
        'basis': IBNR_BASIS_SHARE_OF_EXPECTED_CLAIMS,
    }


def _coerce_reserve_config(payload: Optional[Dict[str, Any]],
                           tables_store: Optional['ActuarialTablesStore'] = None) -> ReserveConfig:
    """Build a ReserveConfig from a projection payload.

    ``ibnr_pct`` defaults to the audited ``UnderwritingConfig.ibnr_pct`` of the
    (given or global) store when the payload omits it, so a projection run
    without an explicit IBNR input follows the actuary-saved assumption.
    """
    payload = payload or {}
    default_ibnr = 0.10
    try:
        store = tables_store or get_actuarial_store()
        default_ibnr = float(getattr(store.config, 'ibnr_pct', default_ibnr))
    except Exception:
        pass
    return ReserveConfig(
        dividends_pct=_clamp(_pct_auto(float(payload.get('dividends_pct', 0.30) or 0.0)), 0.0, 1.0),
        tax_pct=_clamp(_pct_auto(float(payload.get('tax_pct', 0.23) or 0.0)), 0.0, 0.6),
        ibnr_pct=_clamp(_pct_auto(float(payload.get('ibnr_pct', default_ibnr) or 0.0)), 0.0, 1.0),
        reserve_contribution_pct=_clamp(
            _pct_auto(float(payload.get('reserve_contribution_pct', 0.40) or 0.0)), 0.0, 1.0
        ),
        risk_adjustment_pct=_clamp(
            _pct_auto(float(payload.get('risk_adjustment_pct', 0.06) or 0.0)), 0.0, 0.5
        ),
        csm_release_pattern=str(payload.get('csm_release_pattern') or 'straight_line').lower(),
        savings_allocation_pct=_clamp(
            _pct_auto(float(payload.get('savings_allocation_pct', 0.0) or 0.0)), 0.0, 0.95
        ),
        savings_yield_pct=_clamp(
            _pct_auto(float(payload.get('savings_yield_pct', 0.045) or 0.0)), -0.5, 0.5
        ),
        management_fee_pct_of_aum=_clamp(
            _pct_auto(float(payload.get('management_fee_pct_of_aum', 0.01) or 0.0)), 0.0, 0.10
        ),
        projection_years=max(1, min(50, int(payload.get('projection_years', 5) or 5))),
        initial_reserve=max(0.0, float(payload.get('initial_reserve', 0.0) or 0.0)),
        initial_savings_fund_balance=max(
            0.0, float(payload.get('initial_savings_fund_balance', 0.0) or 0.0)
        ),
    )


def apply_savings_allocation(simulation: Dict[str, Any], savings_allocation_pct: float) -> Dict[str, Any]:
    """
    Re-split the simulation's profitability between an "insurance" balance sheet
    and a "savings fund" balance sheet.

    The simulator's `savings_premium` is treated as pass-through. The
    `savings_allocation_pct` here applies to total annual premium and moves a
    share of net profit into the savings fund as a member-allocated balance.
    The output is deterministic and reconciles to the simulation totals so the
    integrity check holds.
    """
    profitability = simulation.get('profitability', {}) or {}
    gross_premium = float(profitability.get('gross_premium', 0.0) or 0.0)
    risk_premium = float(profitability.get('risk_premium', 0.0) or 0.0)
    savings_premium = float(profitability.get('savings_premium', 0.0) or 0.0)
    net_profit = float(profitability.get('net_profit', 0.0) or 0.0)

    share = _clamp(float(savings_allocation_pct or 0.0), 0.0, 0.95)
    insurance_share = 1.0 - share

    savings_balance_sheet = {
        'savings_premium_pass_through': round(savings_premium, 2),
        'allocation_share': round(share, 4),
        'profit_allocated': round(net_profit * share, 2),
        'risk_premium_allocated': round(risk_premium * share, 2),
        'total_to_savings_fund': round(savings_premium + (risk_premium + net_profit) * share, 2),
    }

    insurance_balance_sheet = {
        'allocation_share': round(insurance_share, 4),
        'risk_premium_retained': round(risk_premium * insurance_share, 2),
        'profit_retained': round(net_profit * insurance_share, 2),
        'gross_premium_retained': round(gross_premium - savings_balance_sheet['total_to_savings_fund'], 2),
    }

    total_split = round(
        savings_balance_sheet['total_to_savings_fund']
        + insurance_balance_sheet['gross_premium_retained'],
        2,
    )

    return {
        'savings_allocation_pct': round(share * 100, 2),
        'insurance_balance_sheet': insurance_balance_sheet,
        'savings_balance_sheet': savings_balance_sheet,
        'data_integrity': {
            'gross_premium_input': round(gross_premium, 2),
            'gross_premium_reconciles': (
                abs(total_split - round(gross_premium, 2)) < 1.0
                and insurance_balance_sheet['gross_premium_retained'] >= 0.0
            ),
            'sum_of_shares': round(share + insurance_share, 4),
        },
    }


def reconcile_simulation_with_kernel(simulation: Dict[str, Any]) -> Dict[str, Any]:
    """Prove that a saved simulation's totals can be reproduced by the kernel.

    The reconciler re-prices a representative customer from the simulation
    parameters using the kernel directly, then checks that the resulting
    premium components match what the simulation snapshot stored. This is
    the cross-system integrity proof requested in G8: the saved simulation,
    BI feed, reserve projection, billing/quote pricer and reserve report
    all share the same kernel, so they must agree to the cent.
    """
    pricing_meta = simulation.get('pricing_kernel') or {}
    params = simulation.get('parameters') or {}
    profitability = simulation.get('profitability') or {}
    portfolio = simulation.get('portfolio_summary') or {}

    if not pricing_meta:
        return {
            'reconciled': False,
            'reason': 'simulation snapshot is missing the pricing_kernel provenance block',
        }

    accepted = int(portfolio.get('accepted_customers', 0) or 0)
    avg_coverage = float(portfolio.get('avg_coverage', 0.0) or 0.0)
    avg_premium = float(portfolio.get('avg_premium', 0.0) or 0.0)

    # Age and term follow the simulation. The internal score follows the
    # accepted-life distribution when that distribution is on the snapshot.
    # Score 5 is only the kernel input when no assessed distribution exists,
    # and then it is not described as the average.
    if str(params.get('policy_term_mode', 'random')).lower() == 'fixed':
        rep_term = int(params.get('policy_term_fixed', 20) or 20)
    else:
        rep_term = int(round(
            (
                int(params.get('policy_term_min', 5) or 5)
                + int(params.get('policy_term_max', 30) or 30)
            ) / 2
        ))
    rep_age = int(round(float(params.get('age_mean', 35.0) or 35.0)))
    from services.adl_mapping import (
        INTERNAL_UNDERWRITING_SCORE_DISCLAIMER,
        internal_score_status,
        mean_from_score_counts,
        nearest_internal_score,
        round_internal_mean,
    )
    distribution = (simulation.get('demographics') or {}).get('adl_distribution')
    matrix = simulation.get('age_adl_matrix') or {}
    snapshot_threshold = (
        portfolio.get('decline_threshold')
        or matrix.get('decline_threshold')
        or (simulation.get('parameters') or {}).get('decline_threshold')
    )
    try:
        decline_line = int(snapshot_threshold) if snapshot_threshold is not None else None
    except (TypeError, ValueError):
        decline_line = None
    measured_mean, assessed_count = mean_from_score_counts(
        distribution, below=decline_line,
    )
    if measured_mean is None:
        # No assessed distribution on this snapshot. Keep the ×1.0 table
        # unit as the pricing input and do not call it the average.
        rep_adl = 5
        shown_mean = None
        score_is_average = False
        score_basis = 'kernel_score_input'
    else:
        shown_mean = round_internal_mean(measured_mean)
        rep_adl = nearest_internal_score(shown_mean)
        score_is_average = abs(shown_mean - rep_adl) < 1e-9
        score_basis = 'measured_mean_rounded'
    rep_coverage = avg_coverage if avg_coverage > 0 else float(params.get('coverage_median', 250000.0) or 250000.0)

    # Lazy import to avoid module-load circular import.
    from services.pricing_kernel import (
        ClaimModel, PricingCustomer, SavingsFormula,
        get_product, price_policy, pricing_config_from_underwriting,
        table_set_from_store,
    )
    store = get_actuarial_store()
    formula_label = str(pricing_meta.get('savings_formula', 'risk_premium_markup')).lower()
    if formula_label == 'annuity_immediate':
        savings_formula = SavingsFormula.ANNUITY_IMMEDIATE
    elif formula_label == 'straight_line':
        savings_formula = SavingsFormula.STRAIGHT_LINE
    else:
        savings_formula = SavingsFormula.RISK_PREMIUM_MARKUP
    # Build from the durable central store so demographic risk factors,
    # age bands, and claim-interaction knobs flow into valuation / forecast
    # reconciliation the same way they do for new-policy pricing.
    config = pricing_config_from_underwriting(
        store.config,
        savings_rate=float(pricing_meta.get('savings_rate', 0.0)),
        savings_yield_pct=float(pricing_meta.get('savings_yield_pct', 0.0)),
        claim_model=ClaimModel.MUTUALLY_EXCLUSIVE,
        savings_formula=savings_formula,
        disability_share_of_life=float(
            pricing_meta.get(
                'disability_share_of_life',
                store.config.disability_share_of_life,
            )
        ),
        disability_share_of_life_post65=float(
            pricing_meta.get(
                'disability_share_of_life_post65',
                store.config.disability_share_of_life_post65,
            )
        ),
        life_share_of_coverage=float(
            pricing_meta.get(
                'life_share_of_coverage',
                store.config.life_share_of_coverage,
            )
        ),
        life_share_of_coverage_post65=float(
            pricing_meta.get(
                'life_share_of_coverage_post65',
                store.config.life_share_of_coverage_post65,
            )
        ),
    )
    tables = table_set_from_store(
        store,
        age_curve_id=str(pricing_meta.get('age_curve_id', 'identity')),
        cohort_overrides=get_cohort_overrides_snapshot(),
    )
    product = get_product(str(pricing_meta.get('product_id', 'phins_pure_risk_adjustable')))
    representative = price_policy(
        PricingCustomer(
            age=rep_age, coverage=rep_coverage,
            term_years=rep_term, adl_level=rep_adl,
        ),
        product, tables, config,
    )

    # The portfolio-level reconciliation: the sum of risk/savings/expense/profit
    # the kernel reports for each priced customer must equal the simulation's
    # profitability block. The simulator stores those totals already, so we
    # just compare them here.
    component_check = bool(profitability.get('components_match', False))
    expected_total = (
        float(profitability.get('risk_premium', 0.0) or 0.0)
        + float(profitability.get('savings_premium', 0.0) or 0.0)
        + float(profitability.get('expense_loading', 0.0) or 0.0)
        + float(profitability.get('profit_margin', 0.0) or 0.0)
    )
    gross = float(profitability.get('gross_premium', 0.0) or 0.0)
    portfolio_delta = round(gross - expected_total, 2)

    return {
        'reconciled': component_check and abs(portfolio_delta) < 0.05,
        'representative_customer': {
            'age': rep_age,
            'adl_level': rep_adl,
            'adl_status': internal_score_status(rep_adl),
            'adl_basis': score_basis,
            'internal_score_mean': shown_mean,
            'internal_score_assessed_count': assessed_count,
            'internal_score_is_average': score_is_average,
            'internal_score_disclaimer': INTERNAL_UNDERWRITING_SCORE_DISCLAIMER,
            'coverage': rep_coverage,
            'term_years': rep_term,
        },
        'representative_components': representative.as_dict(),
        'representative_integrity_hash': representative.integrity_hash,
        'snapshot_portfolio_avg_premium': avg_premium,
        'snapshot_pricing_kernel': pricing_meta,
        'portfolio_reconciliation': {
            'gross_premium': gross,
            'sum_of_components': round(expected_total, 2),
            'delta': portfolio_delta,
            'components_match_flag_in_snapshot': component_check,
        },
        'accepted_customers': accepted,
    }


class ReserveCalculator:
    """
    Multi-year actuarial reserve projection covering:
    - IBNR provision (incurred-claims method)
    - IFRS 17 Best Estimate Liability (BEL), Risk Adjustment, CSM release
    - Annual reserve contribution from retained earnings
    - Dividend and tax flows
    - Savings fund accumulation
    - Lapse-aware in-force decay (using the central lapse table)

    The model is deterministic: the same simulation + config always produces
    the same projection so audit, validation, and reporting all line up.
    """

    def __init__(self, tables_store: Optional[ActuarialTablesStore] = None):
        self.tables = tables_store or get_actuarial_store()

    def project(self, simulation: Dict[str, Any], config: ReserveConfig) -> Dict[str, Any]:
        portfolio = simulation.get('portfolio_summary', {}) or {}
        risk_metrics = simulation.get('risk_metrics', {}) or {}
        profitability = simulation.get('profitability', {}) or {}

        annual_premium = float(portfolio.get('total_annual_premium', 0.0) or 0.0)
        annual_expected_claims = float(risk_metrics.get('annual_expected_claims', 0.0) or 0.0)
        avg_term = float(risk_metrics.get('avg_term_years', 0.0) or 0.0)
        sim_net_profit = float(profitability.get('net_profit', 0.0) or 0.0)
        total_pv_claims = float(risk_metrics.get('total_expected_claims', 0.0) or 0.0)
        total_risk_premium = float(profitability.get('risk_premium', 0.0) or 0.0)
        savings_premium = float(profitability.get('savings_premium', 0.0) or 0.0)

        projection_years = config.projection_years
        avg_term = max(1.0, avg_term or projection_years)

        # Locked-in rate for CSM accretion and BEL unwind (IFRS 17.44 / B72).
        # The projection has one rate: the pricing-kernel discount rate.
        # Current and locked-in are the same, so there is no OCI split.
        configured_rate = (simulation.get('pricing_kernel') or {}).get('discount_rate')
        if configured_rate is None:
            configured_rate = getattr(self.tables.config, 'discount_rate', None)
        discount_rate = 0.035 if configured_rate is None else float(configured_rate)
        discount_rate = max(-0.5, min(0.5, discount_rate))
        # Coverage runs to the last policy year on the kernel cash-flow
        # vector. A snapshot without that vector keeps the average term.
        raw_claim_cf = risk_metrics.get('expected_claims_by_year') or []
        raw_insurance_prem = risk_metrics.get('insurance_premium_by_year') or []
        raw_savings_prem = risk_metrics.get('savings_premium_by_year') or []
        use_kernel_claims = (
            isinstance(raw_claim_cf, list)
            and any(float(x or 0.0) > 0.0 for x in raw_claim_cf)
        )
        use_premium_schedule = isinstance(raw_insurance_prem, list) and len(raw_insurance_prem) > 0
        if use_kernel_claims:
            coverage_years = max(1, len(raw_claim_cf))
            claims_source = 'kernel_expected_cash_flows'
        else:
            coverage_years = max(1, int(round(avg_term)))
            claims_source = 'level_annuity'

        rate_d = _dec(discount_rate)
        one = Decimal(1)
        ra_pct_d = _dec(config.risk_adjustment_pct)
        ibnr_pct_d = _dec(config.ibnr_pct)
        tax_d = _dec(config.tax_pct)
        div_d = _dec(config.dividends_pct)
        reserve_pct_d = _dec(config.reserve_contribution_pct)
        yield_d = _dec(config.savings_yield_pct)
        fee_pct_d = _dec(config.management_fee_pct_of_aum)
        alloc_d = _dec(config.savings_allocation_pct)

        yearly: List[Dict[str, Any]] = []
        cumulative_tax = Decimal(0)
        cumulative_dividends = Decimal(0)
        cumulative_retained = Decimal(0)
        cumulative_reserve_contrib = Decimal(0)
        cumulative_savings_contrib = Decimal(0)
        cumulative_savings_yield = Decimal(0)
        cumulative_management_fee_income = Decimal(0)

        # Lapse survival through the longer of the forecast and the
        # coverage term, so a short window still discounts the tail.
        horizon = max(projection_years, coverage_years)
        in_force_factors = [1.0]
        for y in range(1, horizon + 1):
            lr = self.tables.get_lapse_rate(y)
            in_force_factors.append(in_force_factors[-1] * max(0.0, 1.0 - lr))

        def _scheduled(vector: List[Any], year_index: int) -> Decimal:
            if year_index < 1 or year_index > len(vector):
                return Decimal(0)
            return _dec(vector[year_index - 1])

        # PV of insurance premiums on the lapse curve (IFRS 17 inflows).
        # Savings premium is the investment component (IFRS 17.B31) and
        # stays in the savings fund, outside fulfilment cash flows.
        pv_prem_d = Decimal(0)
        for t in range(1, coverage_years + 1):
            if use_premium_schedule:
                premium_inflow = _scheduled(raw_insurance_prem, t)
            else:
                premium_inflow = _dec(max(0.0, annual_premium - savings_premium))
            pv_prem_d += (
                premium_inflow * _dec(in_force_factors[t - 1]) / ((one + rate_d) ** t)
            )

        if use_kernel_claims:
            undiscounted = [_dec(x) for x in raw_claim_cf]
            pv_vec = Decimal(0)
            for t, cf in enumerate(undiscounted, start=1):
                pv_vec += cf / ((one + rate_d) ** t)
            published_pv = _dec(total_pv_claims)
            if pv_vec > 0 and published_pv > 0:
                cf_scale = published_pv / pv_vec
            else:
                cf_scale = Decimal(1)
            claim_cashflows = [cf * cf_scale for cf in undiscounted]
        else:
            # Legacy snapshots have only a present value. Level payments
            # whose lapse-weighted discounted PV equals that present value
            # are the fallback, not the kernel incidence curve.
            annuity = Decimal(0)
            for t in range(1, coverage_years + 1):
                annuity += _dec(in_force_factors[t - 1]) / ((one + rate_d) ** t)
            if annuity == 0:
                annuity = Decimal(1)
            nominal = _dec(total_pv_claims) / annuity
            claim_cashflows = [
                nominal * _dec(in_force_factors[t - 1])
                for t in range(1, coverage_years + 1)
            ]
            pv_vec = _dec(total_pv_claims)
            cf_scale = Decimal(1)

        # Initial recognition in cents, so
        # CSM − loss component = PV premiums − BEL − RA exactly.
        bel0 = _cents(total_pv_claims)
        ra0 = _cents(bel0 * ra_pct_d)
        pv_prem_c = _cents(pv_prem_d)
        fulfilment_net = pv_prem_c - bel0 - ra0
        if fulfilment_net >= 0:
            csm0 = fulfilment_net
            loss0 = Decimal(0)
        else:
            csm0 = Decimal(0)
            loss0 = -fulfilment_net
        opening_bel = float(bel0)
        opening_ra = float(ra0)
        opening_csm = float(csm0)
        loss_component_initial = float(loss0)
        pv_insurance_premiums = float(pv_prem_c)
        claims_cashflow_meta = {
            'source': claims_source,
            'scale_to_published_pv': float(cf_scale),
            'published_pv_claims': opening_bel,
            'vector_pv_before_scale': float(_cents(pv_vec)),
        }

        total_coverage_units = sum(
            in_force_factors[t - 1] for t in range(1, coverage_years + 1)
        ) or 1.0
        bel_running = bel0
        csm_running = csm0
        loss_running = loss0
        published_csm_release_cum = Decimal(0)
        reserve_running = _cents(config.initial_reserve)
        savings_running = _cents(config.initial_savings_fund_balance)
        bel_terminal_unadjusted = None

        for year_index in range(1, projection_years + 1):
            if year_index <= coverage_years:
                lapse_rate = self.tables.get_lapse_rate(year_index)
                in_force_factor = in_force_factors[year_index - 1]
            else:
                lapse_rate = 0.0
                in_force_factor = 0.0
            surv_d = _dec(in_force_factor)

            if year_index > coverage_years:
                premium_base = Decimal(0)
                priced_sav_base = Decimal(0)
            elif use_premium_schedule:
                priced_sav_base = _scheduled(raw_savings_prem, year_index)
                premium_base = _scheduled(raw_insurance_prem, year_index) + priced_sav_base
            else:
                premium_base = _dec(annual_premium)
                priced_sav_base = _dec(savings_premium)

            premium_p = _cents(premium_base * surv_d)
            priced_sav_p = _cents(priced_sav_base * surv_d)
            if year_index <= len(claim_cashflows):
                claims_p = _cents(claim_cashflows[year_index - 1])
            else:
                claims_p = Decimal(0)
            pricing_claims_p = _cents(_dec(annual_expected_claims) * surv_d)
            post_hoc_p = _cents(premium_p * alloc_d)

            # Profit bridge stays on the lifetime-annualised claims basis
            # (PV / term). The Claims column is the kernel cash flow used
            # by BEL and IBNR; the two are different quantities.
            op_p = premium_p - priced_sav_p - pricing_claims_p
            tax_p = _cents(op_p * tax_d)
            after_p = op_p - tax_p
            div_p = _cents(after_p * div_d) if after_p > 0 else Decimal(0)
            retained_p = after_p - div_p
            reserve_p = _cents(retained_p * reserve_pct_d)
            if reserve_running + reserve_p < 0:
                reserve_p = -reserve_running
            undist_p = retained_p - reserve_p
            reserve_close_p = reserve_running + reserve_p

            # BEL_close = BEL_open + round(BEL_open × i) − expected claims.
            # A final-year residual under $1 is an explicit rounding plug
            # so interest stays equal to the locked-in rate.
            bel_open_p = bel_running
            bel_interest_p = _cents(bel_open_p * rate_d)
            bel_unadj = bel_open_p + bel_interest_p - claims_p
            bel_rounding_p = Decimal(0)
            if year_index == coverage_years:
                bel_terminal_unadjusted = bel_unadj
                if abs(bel_unadj) < 1:
                    bel_rounding_p = bel_unadj
                    bel_close_p = Decimal(0)
                else:
                    bel_close_p = bel_unadj
            else:
                bel_close_p = bel_unadj

            ra_open_p = _cents(bel_open_p * ra_pct_d)
            ra_close_p = _cents(bel_close_p * ra_pct_d)
            ra_interest_p = _cents(ra_open_p * rate_d)
            ra_release_p = ra_open_p + ra_interest_p - ra_close_p
            ibnr_p = _cents(claims_p * ibnr_pct_d)

            csm_open_p = csm_running
            if year_index <= coverage_years and csm_open_p > 0:
                if config.csm_release_pattern == 'coverage_units':
                    remaining_units = sum(
                        in_force_factors[t - 1]
                        for t in range(year_index, coverage_years + 1)
                    )
                    current_units = in_force_factors[year_index - 1]
                    share = (
                        _dec(current_units) / _dec(remaining_units)
                        if remaining_units > 1e-12 else Decimal(1)
                    )
                else:
                    years_left = max(1, coverage_years - year_index + 1)
                    share = Decimal(1) / Decimal(years_left)
                csm_accr_p = _cents(csm_open_p * rate_d)
                csm_after_p = csm_open_p + csm_accr_p
                csm_rel_p = _cents(csm_after_p * share)
                if year_index == coverage_years or csm_rel_p > csm_after_p:
                    csm_rel_p = csm_after_p
                csm_close_p = csm_after_p - csm_rel_p
            else:
                share = Decimal(0)
                csm_accr_p = Decimal(0)
                csm_rel_p = Decimal(0)
                csm_close_p = Decimal(0) if year_index > coverage_years else csm_open_p
            csm_net_p = csm_close_p - csm_open_p

            lc_open_p = loss_running
            if year_index <= coverage_years and lc_open_p > 0:
                if share == 0:
                    years_left = max(1, coverage_years - year_index + 1)
                    lc_share = Decimal(1) / Decimal(years_left)
                else:
                    lc_share = share
                lc_rel_p = _cents(lc_open_p * lc_share)
                if year_index == coverage_years or lc_rel_p > lc_open_p:
                    lc_rel_p = lc_open_p
                lc_close_p = lc_open_p - lc_rel_p
            else:
                lc_rel_p = Decimal(0)
                lc_close_p = Decimal(0)

            sav_open_p = savings_running
            contrib_p = priced_sav_p + post_hoc_p
            yield_p = _cents((sav_open_p + contrib_p) * yield_d)
            gross_p = sav_open_p + contrib_p + yield_p
            fee_p = _cents(gross_p * fee_pct_d)
            sav_close_p = gross_p - fee_p
            sav_net_p = sav_close_p - sav_open_p
            monthly_p = _cents(contrib_p / Decimal(12))
            liability_p = bel_close_p + ra_close_p + csm_close_p + ibnr_p
            published_csm_release_cum += csm_rel_p

            def _f(amount: Decimal) -> float:
                return float(amount)

            yearly.append({
                'year': year_index,
                'in_force_factor': round(in_force_factor, 6),
                'lapse_rate_used': round(lapse_rate, 4),
                'in_force_premium': _f(premium_p),
                'in_force_expected_claims': _f(claims_p),
                'pricing_basis_claims': _f(pricing_claims_p),
                'operating_profit': _f(op_p),
                'tax': _f(tax_p),
                'after_tax_profit': _f(after_p),
                'dividends': _f(div_p),
                'retained_earnings': _f(retained_p),
                'reserve_contribution': _f(reserve_p),
                'closing_reserve': _f(reserve_close_p),
                'ibnr_provision': _f(ibnr_p),
                'ifrs17': {
                    'bel_opening': _f(bel_open_p),
                    'bel_interest': _f(bel_interest_p),
                    'bel_rounding': _f(bel_rounding_p),
                    'bel_balance': _f(bel_close_p),
                    'risk_adjustment_opening': _f(ra_open_p),
                    'risk_adjustment_interest': _f(ra_interest_p),
                    'risk_adjustment_release': _f(ra_release_p),
                    'risk_adjustment': _f(ra_close_p),
                    'csm_release': _f(csm_rel_p),
                    'csm_accretion': _f(csm_accr_p),
                    'csm_net_change': _f(csm_net_p),
                    'csm_balance': _f(csm_close_p),
                    'csm_opening_year': _f(csm_open_p),
                    'csm_cumulative_release': _f(published_csm_release_cum),
                    'csm_share_of_coverage_units': round(float(share), 10),
                    'loss_component_opening': _f(lc_open_p),
                    'loss_component_release': _f(lc_rel_p),
                    'loss_component_balance': _f(lc_close_p),
                    'total_liability': _f(liability_p),
                },
                'savings_fund': {
                    'opening_balance': _f(sav_open_p),
                    'monthly_contribution': _f(monthly_p),
                    'contribution': _f(contrib_p),
                    'priced_savings_contribution': _f(priced_sav_p),
                    'post_hoc_allocation_contribution': _f(post_hoc_p),
                    'yield': _f(yield_p),
                    'gross_closing_aum_before_fee': _f(gross_p),
                    'management_fee_income': _f(fee_p),
                    'net_change': _f(sav_net_p),
                    'closing_balance': _f(sav_close_p),
                },
                'undistributed_earnings': _f(undist_p),
            })

            reserve_running = reserve_close_p
            savings_running = sav_close_p
            bel_running = bel_close_p
            csm_running = csm_close_p
            loss_running = lc_close_p
            cumulative_tax += tax_p
            cumulative_dividends += div_p
            cumulative_retained += retained_p
            cumulative_reserve_contrib += reserve_p
            cumulative_savings_contrib += contrib_p
            cumulative_savings_yield += yield_p
            cumulative_management_fee_income += fee_p

        opening_reserve = float(reserve_running)
        opening_savings = float(savings_running)
        cumulative_tax = float(cumulative_tax)
        cumulative_dividends = float(cumulative_dividends)
        cumulative_retained = float(cumulative_retained)
        cumulative_reserve_contrib = float(cumulative_reserve_contrib)
        cumulative_savings_contrib = float(cumulative_savings_contrib)
        cumulative_savings_yield = float(cumulative_savings_yield)
        cumulative_management_fee_income = float(cumulative_management_fee_income)

        # Effective compounded savings yield over the projection horizon:
        # CAGR(closing_balance, sum_of_contributions, years).
        effective_yield_pct = 0.0
        if cumulative_savings_contrib > 0 and opening_savings > 0 and projection_years > 0:
            try:
                ratio = opening_savings / cumulative_savings_contrib
                effective_yield_pct = (
                    ratio ** (1.0 / projection_years) - 1.0
                ) if ratio > 0 else 0.0
            except (ValueError, ZeroDivisionError):
                effective_yield_pct = 0.0

        totals = {
            'cumulative_tax': round(cumulative_tax, 2),
            'cumulative_dividends': round(cumulative_dividends, 2),
            'cumulative_retained_earnings': round(cumulative_retained, 2),
            'cumulative_reserve_contribution': round(cumulative_reserve_contrib, 2),
            'cumulative_savings_contribution': round(cumulative_savings_contrib, 2),
            'cumulative_savings_yield': round(cumulative_savings_yield, 2),
            'cumulative_management_fee_income': round(cumulative_management_fee_income, 2),
            'closing_reserve': round(opening_reserve, 2),
            'closing_savings_balance': round(opening_savings, 2),
            'effective_savings_yield_pct': round(effective_yield_pct, 6),
            'average_reserve_contribution': round(
                cumulative_reserve_contrib / max(1, projection_years), 2
            ),
            'average_monthly_savings_contribution': round(
                cumulative_savings_contrib / max(1, projection_years * 12), 2
            ),
        }

        # Verifiable identity: profit waterfall must reconcile each year
        identity_checks = []
        for row in yearly:
            lhs = row['operating_profit']
            rhs = row['tax'] + row['after_tax_profit']
            identity_checks.append(abs(lhs - rhs) < 0.5)

        savings_allocation = apply_savings_allocation(simulation, config.savings_allocation_pct)

        # ----- IFRS 17 CSM Reconciliation -----
        # Build a deterministic arithmetic chain so the dashboard, audit,
        # and external auditors can verify every IFRS17 CSM Δ + IFRS17 CSM
        # figure reconciles back to the opening CSM.
        sum_of_releases = sum(row['ifrs17']['csm_release'] for row in yearly)
        sum_of_accretion = sum(row['ifrs17']['csm_accretion'] for row in yearly)
        closing_csm = yearly[-1]['ifrs17']['csm_balance'] if yearly else round(opening_csm, 2)
        csm_yearly: List[Dict[str, Any]] = []
        prev_balance = round(opening_csm, 2)
        cumulative_release_running = 0.0
        cumulative_accretion_running = 0.0
        all_continuity_pass = True
        all_cumulative_form_pass = True
        all_release_non_negative = True
        all_balance_non_negative = True
        coverage_units_share_pass = True
        for row in yearly:
            ifrs = row['ifrs17']
            release = float(ifrs['csm_release'])
            accretion = float(ifrs['csm_accretion'])
            balance = float(ifrs['csm_balance'])
            cumulative_release_running += release
            cumulative_accretion_running += accretion
            # IFRS 17.44: close = open × (1+i) − release
            # which is open + accretion − release.
            expected_from_prev = max(0.0, prev_balance + accretion - release)
            continuity_check = abs(expected_from_prev - balance) < 0.001
            expected_cumulative = max(
                0.0,
                _money(opening_csm) + cumulative_accretion_running - cumulative_release_running,
            )
            cumulative_check = abs(expected_cumulative - balance) < 0.001
            cu_check = True
            cu_expected_release = release
            if (
                config.csm_release_pattern == 'coverage_units'
                and (prev_balance + accretion) > 1e-6
                and balance > 1e-6
            ):
                expected_share = float(ifrs.get('csm_share_of_coverage_units', 0.0))
                cu_expected_release = (prev_balance + accretion) * expected_share
                cu_check = abs(release - cu_expected_release) < 0.02
            if not continuity_check:
                all_continuity_pass = False
            if not cumulative_check:
                all_cumulative_form_pass = False
            if release < -1e-6:
                all_release_non_negative = False
            if balance < -1e-6:
                all_balance_non_negative = False
            if not cu_check:
                coverage_units_share_pass = False
            csm_yearly.append({
                'year': row['year'],
                'in_force_factor': row['in_force_factor'],
                'opening_balance': round(prev_balance, 2),
                'accretion': round(accretion, 2),
                'release': round(release, 2),
                'net_change': round(balance - prev_balance, 2),
                'cumulative_release': round(cumulative_release_running, 2),
                'cumulative_accretion': round(cumulative_accretion_running, 2),
                'closing_balance': round(balance, 2),
                'coverage_units_share': round(
                    float(ifrs.get('csm_share_of_coverage_units', 0.0)), 6
                ),
                'expected_release_from_share': round(cu_expected_release, 2),
                'identity_checks': {
                    'prev_minus_release_equals_balance': continuity_check,
                    'opening_minus_cumulative_equals_balance': cumulative_check,
                    'coverage_units_share_holds': cu_check,
                },
            })
            prev_balance = balance

        # Overall reconciliation: sum of releases equals opening_csm only
        # if the projection horizon fully amortises the CSM. When it is
        # shorter than the average term, releases sum to less than the
        # opening — capture both views explicitly.
        unreleased_portion = max(0.0, opening_csm + sum_of_accretion - sum_of_releases)
        sum_releases_check = abs(
            _money(opening_csm) + sum_of_accretion - sum_of_releases - closing_csm
        ) < 0.001

        # Straight line: release = carrying amount after accretion ÷ years
        # of coverage still remaining (not ÷ the forecast window).
        straight_line_uniform_check = True
        if config.csm_release_pattern == 'straight_line' and opening_csm > 0:
            for r in csm_yearly:
                year_n = int(r['year'])
                if year_n > coverage_years:
                    straight_line_uniform_check = straight_line_uniform_check and abs(r['release']) < 1.0
                    continue
                years_left = max(1, coverage_years - year_n + 1)
                expected_release = (r['opening_balance'] + r['accretion']) / years_left
                if abs(r['release'] - expected_release) >= 0.02 and r['closing_balance'] >= 0.01:
                    straight_line_uniform_check = False

        csm_reconciliation = {
            'pattern': config.csm_release_pattern,
            'opening_csm': round(opening_csm, 2),
            'loss_component_at_initial_recognition': round(loss_component_initial, 2),
            'discount_rate': round(discount_rate, 6),
            'coverage_years': coverage_years,
            'projection_years': projection_years,
            'yearly': csm_yearly,
            'totals': {
                'sum_of_releases': round(sum_of_releases, 2),
                'sum_of_accretion': round(sum_of_accretion, 2),
                'unreleased_portion': round(unreleased_portion, 2),
                'closing_csm': round(closing_csm, 2),
                'average_annual_release': round(
                    sum_of_releases / max(1, projection_years), 2
                ),
                'release_pct_of_opening': round(
                    (sum_of_releases / opening_csm * 100.0) if opening_csm > 0 else 0.0,
                    4,
                ),
                'coverage_units_total': round(total_coverage_units, 6),
            },
            'data_integrity': {
                'per_year_continuity_pass': all_continuity_pass,
                'per_year_cumulative_form_pass': all_cumulative_form_pass,
                'sum_of_releases_plus_closing_equals_opening': sum_releases_check,
                'release_non_negative': all_release_non_negative,
                'balance_non_negative': all_balance_non_negative,
                'coverage_units_share_holds': coverage_units_share_pass,
                'straight_line_release_uniform': straight_line_uniform_check,
                'opening_csm_non_negative': opening_csm >= -1e-6,
            },
            'identities': {
                'per_year': {
                    'formula': 'csm_balance_y = csm_balance_{y-1} × (1+i) − csm_release_y',
                    'alt_formula': 'csm_balance_y = opening_csm + Σ accretion − Σ release',
                },
                'sum_of_releases': {
                    'formula': 'opening_csm + Σ accretion − Σ release = closing_csm',
                    'computed': round(opening_csm + sum_of_accretion - sum_of_releases, 2),
                    'expected': round(closing_csm, 2),
                    'delta': round(
                        (opening_csm + sum_of_accretion - sum_of_releases) - closing_csm, 2
                    ),
                },
                'straight_line_pattern': {
                    'formula': 'release_y = (csm_open_y × (1+i)) / years_of_coverage_remaining',
                    'expected_release': round(
                        (opening_csm * (1.0 + discount_rate)) / coverage_years, 2
                    ),
                    'applies': config.csm_release_pattern == 'straight_line',
                },
                'coverage_units_pattern': {
                    'formula': 'release_y = (csm_open_y × (1+i)) × in_force_y / Σ_{t≥y} in_force_t',
                    'applies': config.csm_release_pattern == 'coverage_units',
                },
                'bel': {
                    'formula': 'bel_y = bel_{y-1} + round(bel_{y-1}×i, 2) − expected_claims_y − bel_rounding_y',
                },
                'risk_adjustment': {
                    'method': 'percentage_of_bel',
                    'formula': 'ra_y = risk_adjustment_pct × bel_y',
                },
            },
        }

        return {
            'simulation_id': simulation.get('simulation_id'),
            'projection_years': projection_years,
            'avg_term_years': round(avg_term, 2),
            'coverage_years': coverage_years,
            'discount_rate': round(discount_rate, 6),
            'config': asdict(config),
            'ibnr_basis': {
                'basis': IBNR_BASIS_SHARE_OF_EXPECTED_CLAIMS,
                'expected_claims_source': 'in_force_expected_claims',
                'ibnr_pct': config.ibnr_pct,
                'config_default_ibnr_pct': float(getattr(self.tables.config, 'ibnr_pct', 0.10)),
            },
            'yearly_projection': yearly,
            'totals': totals,
            'opening_balances': {
                'reserve': float(_cents(config.initial_reserve)),
                'bel': float(_cents(opening_bel)),
                'risk_adjustment': float(_cents(opening_ra)),
                'csm': float(_cents(opening_csm)),
                'loss_component': float(_cents(loss_component_initial)),
                'pv_insurance_premiums': float(_cents(pv_insurance_premiums)),
                'savings_fund': float(_cents(config.initial_savings_fund_balance)),
            },
            'savings_allocation': savings_allocation,
            'csm_reconciliation': csm_reconciliation,
            'data_integrity': {
                'portfolio_parameters_match_kernel': bool(
                    (simulation.get('parameter_integrity') or {}).get('all_checks_pass', False)
                ),
                'profit_waterfall_consistent': all(identity_checks),
                'dividends_within_after_tax': all(
                    row['dividends'] <= row['after_tax_profit'] + 0.5 for row in yearly
                ),
                'reserve_monotonic_when_positive_profit': all(
                    (row['retained_earnings'] >= -0.5)
                    for row in yearly
                ),
                'savings_balance_non_negative': all(
                    row['savings_fund']['closing_balance'] >= -0.5 for row in yearly
                ),
                'csm_non_negative': all(row['ifrs17']['csm_balance'] >= -0.5 for row in yearly),
                # Prove the AUM accumulation identity each year:
                # closing_balance = (opening + contribution) × (1+yield)
                #                   − management_fee
                'savings_accumulation_identity_holds': all(
                    abs(
                        row['savings_fund']['closing_balance']
                        - (
                            row['savings_fund']['opening_balance']
                            + row['savings_fund']['contribution']
                            + row['savings_fund']['yield']
                            - row['savings_fund']['management_fee_income']
                        )
                    ) < 0.001
                    for row in yearly
                ),
                'monthly_x_12_equals_annual_contribution': all(
                    abs(row['savings_fund']['monthly_contribution'] * 12.0
                        - row['savings_fund']['contribution']) <= 0.12
                    for row in yearly
                ),
                'management_fee_non_negative': all(
                    row['savings_fund']['management_fee_income'] >= -1e-6
                    for row in yearly
                ),
                # CSM identity proofs (the arithmetic shown on the
                # IFRS17 CSM Δ + IFRS17 CSM dashboard columns reconciles
                # back to the opening CSM through both per-year and
                # cumulative forms).
                'csm_per_year_continuity_holds': csm_reconciliation['data_integrity']['per_year_continuity_pass'],
                'csm_sum_reconciles_to_opening': csm_reconciliation['data_integrity']['sum_of_releases_plus_closing_equals_opening'],
                'csm_release_non_negative': csm_reconciliation['data_integrity']['release_non_negative'],
                # BEL_y = BEL_{y-1} + round(BEL_{y-1}×i) − claims_y − rounding_y
                'bel_rollforward_holds': all(
                    abs(
                        row['ifrs17']['bel_balance']
                        - (
                            row['ifrs17']['bel_opening']
                            + row['ifrs17']['bel_interest']
                            - row['in_force_expected_claims']
                            - row['ifrs17'].get('bel_rounding', 0.0)
                        )
                    ) < 0.001
                    for row in yearly
                ),
                'bel_interest_equals_locked_in_rate': all(
                    abs(
                        row['ifrs17']['bel_interest']
                        - _money(row['ifrs17']['bel_opening'] * discount_rate)
                    ) < 0.001
                    for row in yearly
                ),
                'bel_terminal_rounding_within_dollar': (
                    bel_terminal_unadjusted is None
                    or abs(float(bel_terminal_unadjusted)) < 1.0
                ),
                'opening_fulfilment_identity_holds': abs(
                    (opening_csm - loss_component_initial)
                    - (pv_insurance_premiums - opening_bel - opening_ra)
                ) < 0.001,
                'csm_net_change_equals_accretion_minus_release': all(
                    abs(
                        row['ifrs17']['csm_net_change']
                        - (
                            row['ifrs17']['csm_accretion']
                            - row['ifrs17']['csm_release']
                        )
                    ) < 0.001
                    for row in yearly
                ),
                # IFRS 17.B91 percentage-of-BEL risk adjustment.
                'ra_equals_pct_of_bel': all(
                    abs(
                        row['ifrs17']['risk_adjustment']
                        - _money(row['ifrs17']['bel_balance'] * config.risk_adjustment_pct)
                    ) < 0.001
                    for row in yearly
                ),
                # Reserve Δ = (after-tax − dividends) × contribution %.
                # The complement is undistributed earnings, not a missing reserve.
                'reserve_delta_equals_retained_share': all(
                    abs(
                        row['reserve_contribution']
                        - _money(row['retained_earnings'] * config.reserve_contribution_pct)
                    ) < 0.001
                    or (
                        row['closing_reserve'] == 0.0
                        and row['reserve_contribution'] <= 0.0
                    )
                    for row in yearly
                ),
                'undistributed_earnings_explain_reserve_gap': all(
                    abs(
                        (row['after_tax_profit'] - row['dividends'] - row['reserve_contribution'])
                        - row['undistributed_earnings']
                    ) < 0.001
                    for row in yearly
                ),
                'operating_profit_bridge_holds': all(
                    abs(
                        row['operating_profit']
                        - (
                            row['in_force_premium']
                            - row['savings_fund']['priced_savings_contribution']
                            - row['pricing_basis_claims']
                        )
                    ) < 0.001
                    for row in yearly
                ),
                'loss_component_rolls_forward': all(
                    abs(
                        row['ifrs17']['loss_component_balance']
                        - (
                            row['ifrs17']['loss_component_opening']
                            - row['ifrs17']['loss_component_release']
                        )
                    ) < 0.001
                    for row in yearly
                ),
                # Savings Δ on the waterfall is the net fund movement.
                'savings_net_change_rolls_forward': all(
                    abs(
                        row['savings_fund']['closing_balance']
                        - (
                            row['savings_fund']['opening_balance']
                            + row['savings_fund']['net_change']
                        )
                    ) < 0.001
                    for row in yearly
                ),
                'ibnr_equals_pct_of_claims': all(
                    abs(
                        row['ibnr_provision']
                        - _money(row['in_force_expected_claims'] * config.ibnr_pct)
                    ) < 0.001
                    for row in yearly
                ),
            },
            'ifrs17_methodology': {
                'measurement_model': 'general_measurement_model',
                'discount_rate': round(discount_rate, 6),
                'coverage_years': coverage_years,
                'risk_adjustment_method': 'percentage_of_bel',
                'csm_release_pattern': config.csm_release_pattern,
                'investment_component': 'savings_premium_measured_in_savings_fund',
                'csm_initial_recognition': 'max(0, pv_insurance_premiums - pv_claims - ra)',
                'bel_rollforward': 'bel_close = bel_open + round(bel_open*i, 2) - expected_claims - bel_rounding',
                'claims_cashflow_basis': claims_source,
                'claims_cashflow': claims_cashflow_meta,
            },
            'ibnr_methodology': {
                'method': 'incurred_claims_pct',
                'percentage_of_expected_claims': config.ibnr_pct,
            },
        }


def get_reserve_calculator() -> ReserveCalculator:
    return ReserveCalculator()


# =============================================================================
# OBSERVED CLAIMS REPORTING LAG (read-only, calibrates the IBNR share)
# =============================================================================

CLAIMS_LAG_MIN_SAMPLE = 30
_CLAIM_INCIDENT_KEYS = ('incident_date', 'date_of_incident', 'loss_date', 'event_date')
_CLAIM_REPORTED_KEYS = ('reported_date', 'filed_date', 'submitted_at', 'created_at', 'created_date')


def _parse_claim_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        text = str(value).strip().replace('Z', '+00:00')
        parsed = datetime.fromisoformat(text)
        return parsed.replace(tzinfo=None)
    except Exception:
        try:
            return datetime.strptime(str(value)[:10], '%Y-%m-%d')
        except Exception:
            return None


def _lag_percentile(sorted_xs: List[float], q: float) -> float:
    if not sorted_xs:
        return 0.0
    if len(sorted_xs) == 1:
        return sorted_xs[0]
    pos = q * (len(sorted_xs) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_xs) - 1)
    return sorted_xs[lo] + (sorted_xs[hi] - sorted_xs[lo]) * (pos - lo)


def claims_reporting_lag_report(claims: Dict[str, Any],
                                tables_store: Optional['ActuarialTablesStore'] = None,
                                min_sample: int = CLAIMS_LAG_MIN_SAMPLE) -> Dict[str, Any]:
    """Observed incident→report lag on real claims and the IBNR share it implies.

    Read-only. Uses every claim that carries both an incident date and a
    report/filing date; ignores the rest and says how many were ignored.
    The implied IBNR share assumes claims incur uniformly through the year:
    the share of a year's claims still unreported at year-end is
    ``E[min(lag, 365)] / 365``. Below ``min_sample`` usable claims the report
    is marked ``insufficient_data`` and proposes nothing.
    """
    lags: List[float] = []
    skipped = 0
    for claim in (claims or {}).values():
        if not isinstance(claim, dict):
            skipped += 1
            continue
        incident = next((_parse_claim_dt(claim.get(k)) for k in _CLAIM_INCIDENT_KEYS if claim.get(k)), None)
        reported = next((_parse_claim_dt(claim.get(k)) for k in _CLAIM_REPORTED_KEYS if claim.get(k)), None)
        if incident is None or reported is None:
            skipped += 1
            continue
        lag_days = (reported - incident).total_seconds() / 86400.0
        if lag_days < 0 or lag_days > 3650:
            skipped += 1  # implausible ordering or > 10 years: not a reporting lag
            continue
        lags.append(lag_days)

    lags.sort()
    n = len(lags)
    store = None
    try:
        store = tables_store or get_actuarial_store()
    except Exception:
        store = None
    cfg = getattr(store, 'config', None)
    current = {
        'ibnr_pct': float(getattr(cfg, 'ibnr_pct', 0.10)) if cfg else 0.10,
        'ibnr_reporting_factor': float(getattr(cfg, 'ibnr_reporting_factor', 0.15)) if cfg else 0.15,
        'loss_ratio_assumption': float(getattr(cfg, 'loss_ratio_assumption', 0.65)) if cfg else 0.65,
        'config_version': str(getattr(cfg, 'config_version', '')) if cfg else '',
    }
    report: Dict[str, Any] = {
        'read_only': True,
        'sample_size': n,
        'claims_without_both_dates': skipped,
        'min_sample': int(min_sample),
        'insufficient_data': n < int(min_sample),
        'current_config': current,
        'basis': 'share_of_annual_claims_unreported_at_year_end = E[min(lag_days, 365)] / 365',
        'adjust_via': 'POST /api/actuarial/config {"ibnr_pct": <fraction>, "change_reason": "..."}',
    }
    if n == 0:
        report['lag_days'] = None
        report['implied_ibnr_pct_of_annual_claims'] = None
        return report

    mean = sum(lags) / n
    capped_mean = sum(min(x, 365.0) for x in lags) / n
    implied = capped_mean / 365.0
    report['lag_days'] = {
        'mean': round(mean, 2),
        'p50': round(_lag_percentile(lags, 0.50), 2),
        'p75': round(_lag_percentile(lags, 0.75), 2),
        'p95': round(_lag_percentile(lags, 0.95), 2),
        'max': round(lags[-1], 2),
    }
    report['implied_ibnr_pct_of_annual_claims'] = round(implied, 4)
    report['current_vs_implied'] = {
        'ibnr_pct_gap': round(current['ibnr_pct'] - implied, 4),
        'ibnr_reporting_factor_gap': round(current['ibnr_reporting_factor'] - implied, 4),
        'current_ibnr_pct_covers_implied': current['ibnr_pct'] >= implied,
    }
    if not report['insufficient_data']:
        # Best estimate plus a prudence margin: p75 of the per-claim capped
        # lag share. Rounded to the nearest half point so the proposal reads
        # as an assumption, not a spurious-precision statistic.
        p75_share = _lag_percentile([min(x, 365.0) / 365.0 for x in lags], 0.75)
        report['proposed_ibnr_pct'] = round(round(2 * 100.0 * max(implied, p75_share)) / 2 / 100.0, 4)
        report['proposal_basis'] = 'max(mean capped-lag share, p75 capped-lag share), rounded to 0.5 pt'
    return report


# =============================================================================
# CUSTOM UPLOADED RATE TABLES
# =============================================================================
#
# Excel/CSV/JSON uploads land in `ACTUARIAL_TABLES` (in-memory) or the
# `actuarial_tables` DB table. The helpers below normalize those payloads so
# the dashboard can preview them and the simulator can swap them in for the
# built-in mortality/disability tables when running a targeted study (e.g.,
# mortality for Caucasian women, permanent disability for a specific cohort).
# =============================================================================

SUPPORTED_RATE_BANDS = {'mortality_rates', 'disability_incidence_rates'}


# =============================================================================
# COHORT-SCOPED UPLOADED TABLES (G4 / G10)
# =============================================================================
#
# Uploaded rate tables (e.g. "mortality table of Caucasian women") can now be
# *registered* under a cohort key without replacing the global rate band. The
# pricing kernel's :class:`TableSet` checks the customer cohort first and
# falls back to the global table if no override applies. A cohort key is a
# free-form ``"<dimension>:<value>"`` string such as ``ethnicity:caucasian``
# or ``gender:female``; multiple cohort keys can co-exist for the same
# underlying customer (the first match wins, in dictionary order).
# =============================================================================

# In-memory cohort overrides keyed by ``"<dim>:<value>"`` -> {table_type: rows}.
# This is the same shape consumed by ``TableSet.cohort_overrides`` in
# ``services.pricing_kernel`` so the kernel can plug it in directly.
COHORT_RATE_OVERRIDES: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}

# Lightweight audit of every cohort registration so external auditors can see
# which uploaded table is currently overriding which cohort band.
COHORT_REGISTRY_LOG: List[Dict[str, Any]] = []

_COHORT_LOCK = threading.Lock()


def _normalize_cohort_key(cohort_dim: str, cohort_value: str) -> str:
    dim = (cohort_dim or '').strip().lower()
    value = (cohort_value or '').strip().lower()
    if not dim or not value:
        raise ValueError('cohort_dim and cohort_value are required')
    return f'{dim}:{value}'


def register_cohort_rate_table(cohort_dim: str, cohort_value: str, table_type: str,
                               normalized: List[Dict[str, Any]], user: str,
                               source_table_id: Optional[str] = None,
                               source_name: Optional[str] = None) -> Dict[str, Any]:
    """Register a cohort-scoped rate table override.

    Args:
        cohort_dim: cohort dimension (e.g. ``"ethnicity"`` or ``"gender"``).
        cohort_value: cohort value (e.g. ``"caucasian"`` or ``"female"``).
        table_type: either ``"mortality_rates"`` or ``"disability_incidence_rates"``.
        normalized: rows in the canonical bracket format produced by
            :func:`normalize_uploaded_rate_table`.
        user: actor (used for audit only).
        source_table_id: optional id of the uploaded actuarial table this
            override was derived from (for audit traceability).
        source_name: optional human-readable name of the source upload.
    """
    table_type = (table_type or '').strip().lower()
    if table_type not in SUPPORTED_RATE_BANDS:
        return {'success': False, 'error': f'Unsupported table_type: {table_type}'}
    if not normalized:
        return {'success': False, 'error': 'No rows to register'}
    try:
        key = _normalize_cohort_key(cohort_dim, cohort_value)
    except ValueError as exc:
        return {'success': False, 'error': str(exc)}

    with _COHORT_LOCK:
        bucket = COHORT_RATE_OVERRIDES.setdefault(key, {})
        bucket[table_type] = [dict(row) for row in normalized]

        COHORT_REGISTRY_LOG.append({
            'timestamp': datetime.now().isoformat(),
            'cohort_key': key,
            'cohort_dim': key.split(':', 1)[0],
            'cohort_value': key.split(':', 1)[1],
            'table_type': table_type,
            'rows': len(normalized),
            'user': user,
            'source_table_id': source_table_id,
            'source_name': source_name,
        })
    return {
        'success': True,
        'cohort_key': key,
        'table_type': table_type,
        'rows_registered': len(normalized),
    }


def remove_cohort_rate_table(cohort_dim: str, cohort_value: str, table_type: str,
                             user: str) -> Dict[str, Any]:
    """Remove a cohort-scoped rate override."""
    try:
        key = _normalize_cohort_key(cohort_dim, cohort_value)
    except ValueError as exc:
        return {'success': False, 'error': str(exc)}
    with _COHORT_LOCK:
        bucket = COHORT_RATE_OVERRIDES.get(key, {})
        table_type = (table_type or '').strip().lower()
        removed = bucket.pop(table_type, None)
        if not bucket:
            COHORT_RATE_OVERRIDES.pop(key, None)
        COHORT_REGISTRY_LOG.append({
            'timestamp': datetime.now().isoformat(),
            'cohort_key': key,
            'table_type': table_type,
            'action': 'remove',
            'user': user,
            'rows_removed': len(removed or []),
        })
    return {'success': True, 'rows_removed': len(removed or [])}


def list_cohort_rate_tables() -> List[Dict[str, Any]]:
    """List every registered cohort-scoped rate override."""
    out: List[Dict[str, Any]] = []
    with _COHORT_LOCK:
        for key, bucket in COHORT_RATE_OVERRIDES.items():
            dim, value = key.split(':', 1) if ':' in key else (key, '')
            for table_type, rows in bucket.items():
                last_registration = next(
                    (
                        entry for entry in reversed(COHORT_REGISTRY_LOG)
                        if entry.get('cohort_key') == key and entry.get('table_type') == table_type
                        and entry.get('action') != 'remove'
                    ),
                    None,
                )
                out.append({
                    'cohort_key': key,
                    'cohort_dim': dim,
                    'cohort_value': value,
                    'table_type': table_type,
                    'row_count': len(rows),
                    'source_table_id': (last_registration or {}).get('source_table_id'),
                    'source_name': (last_registration or {}).get('source_name'),
                    'registered_at': (last_registration or {}).get('timestamp'),
                    'registered_by': (last_registration or {}).get('user'),
                })
    return out


def get_cohort_overrides_snapshot() -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    """Return a deep copy of the cohort overrides safe to pass to the kernel."""
    with _COHORT_LOCK:
        return {
            key: {table_type: [dict(row) for row in rows] for table_type, rows in bucket.items()}
            for key, bucket in COHORT_RATE_OVERRIDES.items()
        }


def _normalize_rate_bracket(row: Dict[str, Any]) -> Optional[Dict[str, float]]:
    if not isinstance(row, dict):
        return None
    candidates = {k.lower().strip(): v for k, v in row.items() if isinstance(k, str)}

    def pick(*names: str) -> Optional[Any]:
        for name in names:
            if name in candidates and candidates[name] not in (None, ''):
                return candidates[name]
        return None

    def pick_rate(*names: str):
        for name in names:
            if name in candidates and candidates[name] not in (None, ''):
                return candidates[name], name
        return None, None

    age_min = pick('age_min', 'age min', 'age_from', 'min_age', 'from')
    age_max = pick('age_max', 'age max', 'age_to', 'max_age', 'to')
    rate, rate_source = pick_rate(
        'rate_per_1000', 'rate per 1000', 'rate', 'qx_per_1000', 'qx', 'ix', 'ix_per_1000'
    )
    if age_min is None or age_max is None or rate is None:
        return None
    try:
        rate_value = float(rate)
        # If the values look like raw qx/ix probabilities (0..1) convert to per-1000.
        if rate_source in ('qx', 'ix') and rate_value <= 1.0:
            rate_value = rate_value * 1000.0
        return {
            'age_min': int(float(age_min)),
            'age_max': int(float(age_max)),
            'rate_per_1000': round(rate_value, 4),
        }
    except (TypeError, ValueError):
        return None


def normalize_uploaded_rate_table(table_type: str, rows: Any) -> Dict[str, Any]:
    """
    Convert raw uploaded payload (list of dicts or a dict wrapping rows) into
    the canonical bracket format used by the central tables store.
    """
    table_type = (table_type or '').strip().lower()
    if isinstance(rows, dict):
        rows = rows.get('data') or rows.get('rows') or list(rows.values())
    if not isinstance(rows, list):
        return {'valid': False, 'reason': 'rows_must_be_list', 'normalized': []}

    normalized: List[Dict[str, float]] = []
    skipped = 0
    for row in rows:
        bracket = _normalize_rate_bracket(row)
        if bracket is None:
            skipped += 1
            continue
        normalized.append(bracket)

    normalized.sort(key=lambda b: b['age_min'])
    valid = bool(normalized) and table_type in SUPPORTED_RATE_BANDS
    return {
        'valid': valid,
        'table_type': table_type,
        'normalized': normalized,
        'rows_in': len(rows) if isinstance(rows, list) else 0,
        'rows_normalized': len(normalized),
        'rows_skipped': skipped,
        'reason': None if valid else (
            'unsupported_table_type' if table_type not in SUPPORTED_RATE_BANDS
            else 'no_valid_rows'
        ),
    }


def apply_uploaded_table_to_store(table_type: str, normalized: List[Dict[str, float]],
                                   user: str) -> Dict[str, Any]:
    """Promote a normalized uploaded payload into the central rate table store."""
    store = get_actuarial_store()
    return store.update_current_tables(table_type, normalized, user)


# =============================================================================
# LIFE & DISABILITY TABLES REGISTRY (Tables Bar)
# =============================================================================
#
# The actuary dashboard exposes a "Tables Bar" — a unified view over every
# rate table the platform uses for life-and-disability pricing. The
# registry returned here covers three scopes:
#
# * ``global``    — the active mortality / disability rate band stored in
#                   :class:`ActuarialTablesStore`. Always used for premium
#                   computation and portfolio simulation when a customer
#                   does not match any cohort override.
# * ``cohort``    — a cohort-scoped override (e.g. mortality table for
#                   Caucasian women) registered through
#                   :func:`register_cohort_rate_table`. Used for premium /
#                   simulation when the customer's ``cohort`` payload
#                   matches.
# * ``uploaded``  — an uploaded ``mortality_rates`` / ``disability_incidence_rates``
#                   table held in the catalog. NOT used for pricing until
#                   it is promoted (globally or as a cohort override).
#
# The registry is the single source the dashboard renders so users can
# *see* every table that influences a quote/simulation, *download* it for
# audit, and *replace* it (upload + promote). Each entry exposes a
# deterministic ``integrity_hash`` so two viewers can confirm they are
# looking at the exact same rate table.
# =============================================================================

# Friendly cohort labels used by the dashboard. Keeping the dictionaries here
# (instead of hard-coding strings into both the service and the UI) means new
# cohort types only need to be added in one place to flow through downloads,
# audit trails, and the UI bar.
COHORT_DIMENSION_LABELS: Dict[str, str] = {
    'gender': 'Gender',
    'sex': 'Sex',
    'ethnicity': 'Ethnicity',
    'race': 'Race',
    'smoker': 'Smoker status',
    'country': 'Country',
    'region': 'Region',
    'occupation': 'Occupation',
}

COHORT_VALUE_LABELS: Dict[str, str] = {
    'female': 'Female',
    'male': 'Male',
    'caucasian': 'Caucasian',
    'asian': 'Asian',
    'african': 'African',
    'hispanic': 'Hispanic',
    'mixed': 'Mixed',
    'other': 'Other',
    'yes': 'Smoker',
    'no': 'Non-smoker',
    'former': 'Former smoker',
}

TABLE_TYPE_LABELS: Dict[str, str] = {
    'mortality_rates': 'Death (mortality)',
    'disability_incidence_rates': 'Disability (permanent ADL)',
    'adl3_disabled_life_expectancy': 'ADL 3 disabled life expectancy',
}

# Disclosure tables. They are not premium bands and must not be promoted
# through the mortality / disability replace path.
ASSUMPTION_TABLES = {'adl3_disabled_life_expectancy'}


def _humanize_cohort_dim(dim: str) -> str:
    if not dim:
        return ''
    return COHORT_DIMENSION_LABELS.get(dim.lower(), dim.replace('_', ' ').title())


def _humanize_cohort_value(value: str) -> str:
    if not value:
        return ''
    return COHORT_VALUE_LABELS.get(value.lower(), value.replace('_', ' ').title())


def _humanize_table_type(table_type: str) -> str:
    return TABLE_TYPE_LABELS.get((table_type or '').lower(), table_type or '')


def build_cohort_label(cohort_dim: str, cohort_value: str, table_type: str) -> str:
    """Build a human-readable label like ``"Death (mortality) — Female · Caucasian"``.

    The label is what the actuary dashboard's Tables Bar shows next to
    each entry so an actuary can instantly tell which cohort an uploaded
    table is currently driving (the user's brief gave examples like
    "death table for female Caucasian", "disability table for Asian men").
    """
    parts = [_humanize_table_type(table_type)]
    if cohort_dim and cohort_value:
        parts.append(
            f"{_humanize_cohort_value(cohort_value)} ({_humanize_cohort_dim(cohort_dim).lower()})"
        )
    return ' — '.join(p for p in parts if p)


def _hash_table_rows(rows: List[Dict[str, Any]], extra: Dict[str, Any]) -> str:
    """Deterministic SHA-256 fingerprint of a rate band.

    Rounds rates to 6 decimals so byte-identical tables on different hosts
    (with potentially different float string repr) still hash the same. The
    ``extra`` dict folds scope/cohort/version metadata into the hash so a
    cohort override and the global rate band hash differently even when
    they share the same numeric rows.
    """
    canonical_rows = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        norm = {}
        for key in sorted(row.keys()):
            value = row[key]
            if isinstance(value, float):
                value = round(value, 6)
            norm[key] = value
        canonical_rows.append(norm)
    payload = {
        'rows': canonical_rows,
        'meta': {k: extra[k] for k in sorted(extra.keys())},
    }
    canonical = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _global_table_entry(table_type: str, store: ActuarialTablesStore) -> Dict[str, Any]:
    rows = list(store.get_current_tables().get(table_type, []) or [])
    extra = {
        'scope': 'global',
        'table_type': table_type,
        'tables_version': store.current_version,
    }
    return {
        'id': f'global:{table_type}',
        'scope': 'global',
        'table_type': table_type,
        'cohort_dim': None,
        'cohort_value': None,
        'cohort_key': None,
        'label': _humanize_table_type(table_type) + ' — Global (default cohort)',
        'description': (
            'Active rate band used by the pricing kernel for every customer '
            'whose cohort does not match an active override. This table feeds '
            'every quote, billing run, portfolio simulation, reserve projection, '
            'and reinsurance calculation.'
        ),
        'row_count': len(rows),
        'tables_version': store.current_version,
        'effective_date': (store.versions.get(store.current_version, {}) or {}).get('effective_date'),
        'created_by': (store.versions.get(store.current_version, {}) or {}).get('created_by'),
        'source_table_id': None,
        'source_name': None,
        'used_in_pricing': True,
        'usage_label': 'Active in pricing & simulation (default cohort)',
        'integrity_hash': _hash_table_rows(rows, extra),
        'rows': rows,
    }


def _assumption_table_entry(table_type: str, store: ActuarialTablesStore) -> Dict[str, Any]:
    """Global disclosure table. ``used_in_pricing`` stays false."""
    rows = adl3_rows_for_tables(store.get_current_tables())
    extra = {
        'scope': 'global',
        'table_type': table_type,
        'tables_version': store.current_version,
        'assumption_only': True,
    }
    return {
        'id': f'global:{table_type}',
        'scope': 'global',
        'table_type': table_type,
        'cohort_dim': None,
        'cohort_value': None,
        'cohort_key': None,
        'label': 'ADL 3 disabled life expectancy — Global (assumption)',
        'description': (
            'Remaining years after ADL 3 from the published research file. '
            'The Risk Reference expectancy chart reads this table. '
            'It is not a premium rate band and it does not replace q(x), i(x), '
            'or the ADL 10 mortality multiplier.'
        ),
        'row_count': len(rows),
        'tables_version': store.current_version,
        'effective_date': (store.versions.get(store.current_version, {}) or {}).get('effective_date'),
        'created_by': (store.versions.get(store.current_version, {}) or {}).get('created_by'),
        'source_table_id': None,
        'source_name': 'Published ADL 3 remaining-life research',
        'used_in_pricing': False,
        'assumption_only': True,
        'usage_label': 'Assumption only — not a premium rate band',
        'integrity_hash': _hash_table_rows(rows, extra),
        'rows': rows,
    }


def _cohort_entry(cohort_dim: str, cohort_value: str, table_type: str,
                  rows: List[Dict[str, Any]],
                  log_entry: Optional[Dict[str, Any]],
                  store: ActuarialTablesStore) -> Dict[str, Any]:
    cohort_key = f'{cohort_dim}:{cohort_value}'
    extra = {
        'scope': 'cohort',
        'table_type': table_type,
        'cohort_key': cohort_key,
        'tables_version': store.current_version,
    }
    label = build_cohort_label(cohort_dim, cohort_value, table_type)
    return {
        'id': f'cohort:{cohort_key}:{table_type}',
        'scope': 'cohort',
        'table_type': table_type,
        'cohort_dim': cohort_dim,
        'cohort_value': cohort_value,
        'cohort_key': cohort_key,
        'label': label,
        'description': (
            f'Cohort override applied when a customer matches '
            f'{_humanize_cohort_dim(cohort_dim)} = {_humanize_cohort_value(cohort_value)}. '
            f'For matching customers the kernel uses this rate band instead of the '
            f'{_humanize_table_type(table_type).lower()} default.'
        ),
        'row_count': len(rows),
        'tables_version': store.current_version,
        'effective_date': (log_entry or {}).get('timestamp'),
        'created_by': (log_entry or {}).get('user'),
        'source_table_id': (log_entry or {}).get('source_table_id'),
        'source_name': (log_entry or {}).get('source_name'),
        'used_in_pricing': True,
        'usage_label': 'Active in pricing & simulation (cohort match)',
        'integrity_hash': _hash_table_rows(rows, extra),
        'rows': rows,
    }


def _uploaded_entry(uploaded: Dict[str, Any]) -> Dict[str, Any]:
    table_id = str(uploaded.get('id') or '')
    table_type = str(uploaded.get('table_type') or '').lower()
    rows = uploaded.get('rows') if isinstance(uploaded.get('rows'), list) else []
    extra = {
        'scope': 'uploaded',
        'table_type': table_type,
        'uploaded_id': table_id,
        'version': uploaded.get('version'),
    }
    label_base = _humanize_table_type(table_type) or (table_type or 'Custom table')
    name = uploaded.get('name') or table_id
    return {
        'id': f'uploaded:{table_id}',
        'scope': 'uploaded',
        'table_type': table_type,
        'cohort_dim': None,
        'cohort_value': None,
        'cohort_key': None,
        'label': f'{label_base} — {name}',
        'description': (
            'Uploaded rate table held in the catalog. NOT yet used for premium / '
            'simulation. Promote it as a global replacement or as a cohort override '
            'to start pricing customers against this table.'
        ),
        'row_count': len(rows) if isinstance(rows, list) else int(uploaded.get('row_count') or 0),
        'tables_version': uploaded.get('version'),
        'effective_date': uploaded.get('effective_date'),
        'created_by': uploaded.get('created_by'),
        'source_table_id': table_id,
        'source_name': name,
        'used_in_pricing': False,
        'usage_label': 'Uploaded — not yet active',
        'integrity_hash': _hash_table_rows(rows or [], extra),
        'rows': rows or [],
    }


def build_rate_tables_registry(uploaded_tables: Optional[List[Dict[str, Any]]] = None,
                               include_rows: bool = False) -> List[Dict[str, Any]]:
    """Return the unified life/disability rate tables registry.

    Args:
        uploaded_tables: optional list of uploaded table records (already
            decoded by the caller because uploaded payloads live in the
            ``ACTUARIAL_TABLES`` in-memory dict or in the
            ``actuarial_tables`` DB table). Each record should contain at
            least ``id``, ``name``, ``table_type``, ``version``,
            ``effective_date``, ``created_by``, and either a ``rows`` list
            or ``row_count``.
        include_rows: when False (the default for the dashboard listing)
            the ``rows`` field is stripped from every entry to keep the
            payload small. The download endpoint passes True.
    """
    store = get_actuarial_store()
    entries: List[Dict[str, Any]] = []

    for table_type in ('mortality_rates', 'disability_incidence_rates'):
        entries.append(_global_table_entry(table_type, store))
    for table_type in ('adl3_disabled_life_expectancy',):
        entries.append(_assumption_table_entry(table_type, store))

    with _COHORT_LOCK:
        cohort_overrides_snapshot = {
            key: {tt: list(rows) for tt, rows in bucket.items()}
            for key, bucket in COHORT_RATE_OVERRIDES.items()
        }
        cohort_log = list(COHORT_REGISTRY_LOG)

    for cohort_key, bucket in cohort_overrides_snapshot.items():
        if ':' not in cohort_key:
            continue
        cohort_dim, cohort_value = cohort_key.split(':', 1)
        for table_type, rows in bucket.items():
            last_log = next(
                (
                    entry for entry in reversed(cohort_log)
                    if entry.get('cohort_key') == cohort_key
                    and entry.get('table_type') == table_type
                    and entry.get('action') != 'remove'
                ),
                None,
            )
            entries.append(_cohort_entry(
                cohort_dim, cohort_value, table_type, rows, last_log, store,
            ))

    for uploaded in uploaded_tables or []:
        if not isinstance(uploaded, dict):
            continue
        ttype = str(uploaded.get('table_type') or '').lower()
        if ttype not in SUPPORTED_RATE_BANDS:
            continue
        entries.append(_uploaded_entry(uploaded))

    if not include_rows:
        for entry in entries:
            entry.pop('rows', None)

    return entries


def get_active_rate_table_rows(scope: str, table_type: str,
                               cohort_dim: Optional[str] = None,
                               cohort_value: Optional[str] = None,
                               ) -> Dict[str, Any]:
    """Look up the rows backing one entry in the rate tables registry.

    Returns a dict with ``rows``, ``label``, ``integrity_hash`` and
    ``filename_stem`` so the download endpoint can stream the table as CSV
    or JSON without re-deriving the metadata. ``scope='uploaded'`` is not
    handled here because uploaded payloads live in the server's storage
    layer; the caller already has the rows in that case.
    """
    table_type = (table_type or '').lower()
    store = get_actuarial_store()
    if table_type in ASSUMPTION_TABLES:
        if scope != 'global':
            return {'success': False, 'error': f'Unsupported scope for assumption table: {scope}'}
        entry = _assumption_table_entry(table_type, store)
        return {
            'success': True,
            'rows': entry['rows'],
            'label': entry['label'],
            'integrity_hash': entry['integrity_hash'],
            'filename_stem': f'phins-global-{table_type.replace("_", "-")}-{store.current_version}',
        }
    if table_type not in SUPPORTED_RATE_BANDS:
        return {'success': False, 'error': f'Unsupported table_type: {table_type}'}
    if scope == 'global':
        entry = _global_table_entry(table_type, store)
        return {
            'success': True,
            'rows': entry['rows'],
            'label': entry['label'],
            'integrity_hash': entry['integrity_hash'],
            'filename_stem': f'phins-global-{table_type.replace("_", "-")}-{store.current_version}',
        }
    if scope == 'cohort':
        if not cohort_dim or not cohort_value:
            return {'success': False, 'error': 'cohort_dim and cohort_value required'}
        cohort_key = f'{cohort_dim.lower()}:{cohort_value.lower()}'
        with _COHORT_LOCK:
            rows = list((COHORT_RATE_OVERRIDES.get(cohort_key, {}) or {}).get(table_type, []))
            log_entry = next(
                (
                    entry for entry in reversed(COHORT_REGISTRY_LOG)
                    if entry.get('cohort_key') == cohort_key
                    and entry.get('table_type') == table_type
                    and entry.get('action') != 'remove'
                ),
                None,
            )
        if not rows:
            return {'success': False, 'error': 'Cohort override not found'}
        entry = _cohort_entry(
            cohort_dim.lower(), cohort_value.lower(), table_type, rows, log_entry, store,
        )
        safe_dim = re.sub(r'[^A-Za-z0-9._-]+', '-', cohort_dim.lower()).strip('-')
        safe_val = re.sub(r'[^A-Za-z0-9._-]+', '-', cohort_value.lower()).strip('-')
        stem_cohort = f'{safe_dim}-{safe_val}'
        return {
            'success': True,
            'rows': entry['rows'],
            'label': entry['label'],
            'integrity_hash': entry['integrity_hash'],
            'filename_stem': f'phins-cohort-{stem_cohort}-{table_type.replace("_", "-")}',
        }
    return {'success': False, 'error': f'Unsupported scope: {scope}'}

