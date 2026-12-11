"""
Loss-ratio and reserve *bases* are labelled next to the numbers they describe.

Remediation items B and C (docs/monte_carlo_remediation_assessment.md): PHINS
had two "annual expected claims" definitions and two unrelated quantities
named ``reserve_requirement``. These tests pin the additive labels and the new
year-1 figure, and assert that the pre-existing keys are numerically unchanged.
"""

from __future__ import annotations

import random
from dataclasses import replace

import pytest

from services import kpi_definitions as kpi
from services.actuarial_service import (
    LOSS_RATIO_BASIS_LIFETIME_ANNUALISED,
    LOSS_RATIO_BASIS_YEAR1,
    RESERVE_REQUIREMENT_BASIS,
    RESERVE_REQUIREMENT_MULTIPLE,
    PortfolioSimulator,
    SimulationParams,
    calculate_reinsurance_program,
)
from services import pricing_kernel as pk
from services.actuarial_service import ActuarialTablesStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Fresh store with default tables/config, isolated from other tests' promotions."""
    monkeypatch.setenv("PHINS_ACTUARIAL_STATE_PATH", str(tmp_path / "act.json"))
    return ActuarialTablesStore()


def _sim(store, term: int = 10, n: int = 80):
    return PortfolioSimulator(store).generate_portfolio(SimulationParams(
        customer_count=n, age_min=25, age_max=55, coverage_min=100_000, coverage_max=300_000,
        coverage_median=200_000, policy_term_mode="fixed", policy_term_fixed=term))


def test_risk_metrics_carry_both_loss_ratio_bases_and_reserve_basis(store):
    rm = _sim(store)["risk_metrics"]
    assert rm["loss_ratio_basis"] == LOSS_RATIO_BASIS_LIFETIME_ANNUALISED == "lifetime_annualised"
    assert rm["loss_ratio_year1_basis"] == LOSS_RATIO_BASIS_YEAR1 == "year1_attained_age"
    assert rm["reserve_requirement_basis"] == RESERVE_REQUIREMENT_BASIS == "pv_full_term_x1.5"
    assert rm["reserve_requirement_multiple"] == RESERVE_REQUIREMENT_MULTIPLE == 1.5
    # Both bases are documented in the canonical KPI module.
    assert rm["loss_ratio_basis"] in kpi.LOSS_RATIO_BASES
    assert rm["loss_ratio_year1_basis"] in kpi.LOSS_RATIO_BASES
    assert "paid_claims" in kpi.LOSS_RATIO_BASES


def test_existing_keys_are_numerically_unchanged(store):
    """Additive change: the legacy figures keep their formulas."""
    rm = _sim(store)["risk_metrics"]
    assert rm["reserve_requirement"] == pytest.approx(round(rm["total_expected_claims"] * 1.5, 2), abs=0.02)
    assert rm["annual_expected_claims"] == pytest.approx(rm["total_expected_claims"] / rm["avg_term_years"], rel=0.02)
    assert rm["loss_ratio_on_risk"] == pytest.approx(
        round(rm["annual_expected_claims"] / rm["total_risk_premium"] * 100, 2), abs=0.5)
    assert rm["loss_ratio_year1_on_risk"] == pytest.approx(
        round(rm["expected_claims_year1"] / rm["total_risk_premium"] * 100, 2), abs=0.5)


def test_year1_loss_ratio_is_below_lifetime_annualised_for_an_ageing_book(store):
    """Year-1 claims at current ages are cheaper than the level-annualised lifetime
    figure, because the latter averages in older attained ages."""
    rm = _sim(store, term=20, n=120)["risk_metrics"]
    assert rm["expected_claims_year1"] > 0
    assert rm["loss_ratio_year1"] > 0
    assert rm["loss_ratio_year1"] < rm["loss_ratio"]
    assert rm["loss_ratio_year1_on_risk"] >= rm["loss_ratio_year1"]


def test_kernel_year1_expected_claims_is_undiscounted_first_year_cost(store):
    config = pk.pricing_config_from_underwriting(store.config)
    product = pk.get_product("phins_pure_risk_adjustable")
    tables = pk.table_set_from_store(store)
    cust = pk.PricingCustomer(age=40, coverage=200_000, term_years=10, adl_level=1)
    comp = pk.price_policy(cust, product, tables, config)
    assert comp.expected_claims_year1 > 0
    # Year-1 cost cannot exceed the full-term PV grossed up by one year of discount.
    assert comp.expected_claims_year1 <= comp.pv_total_risk_claims * (1 + config.discount_rate) + 0.01
    # The integrity hash is built from an explicit key list; the new field does not enter it.
    assert "expected_claims_year1" not in comp.integrity_hash
    assert comp.as_dict()["expected_claims_year1"] == comp.expected_claims_year1


def test_reinsurance_program_states_its_loss_ratio_basis(store):
    sim = _sim(store)
    prog = calculate_reinsurance_program(sim, store)
    rm = sim["risk_metrics"]
    assert prog["loss_ratio_basis"] == rm["loss_ratio_basis"]
    assert prog["loss_ratio_pct"] == pytest.approx(rm["loss_ratio"], abs=0.01)
    assert prog["loss_ratio_year1_pct"] == rm["loss_ratio_year1"]
    assert prog["reserve_requirement_basis"] == RESERVE_REQUIREMENT_BASIS
    # reserve_relief still derives from the (labelled) reserve_requirement.
    share = prog["protected_claims_pct"] / 100.0
    assert prog["reserve_relief_estimate"] == pytest.approx(rm["reserve_requirement"] * share, rel=1e-6, abs=0.02)


def test_financial_reporting_capital_indication_is_labelled_distinctly():
    from services.financial_reporting_service import FinancialReportingService
    policies = {"POL1": {"status": "active", "coverage": 100_000, "annual_premium": 1_200, "policy_type": "life"}}
    svc = FinancialReportingService(policies=policies, claims={}, billing={}, customers={}, underwriting={})
    summary = svc.generate_portfolio_report()["summary"]
    assert summary["reserve_requirement"] == pytest.approx(
        summary["total_coverage"] * 0.05 + summary["total_savings_liability"], abs=0.01)
    assert summary["reserve_requirement_basis"] == "coverage_x0.05_plus_savings_liability"
    assert "Capital indication" in summary["reserve_requirement_label"]


def test_rate_index_matches_a_fresh_bracket_scan(store):
    tables = pk.table_set_from_store(store)
    for age in [-5, *range(0, 90), 120, 131, 200]:
        assert tables._indexed_rate(tables.mortality_rates, age) == tables._lookup_bracket(
            tables.mortality_rates, age
        )
        assert tables.mortality_qx(age) == (
            tables._lookup_bracket(tables.mortality_rates, age) * tables.age_curve.factor(age)
        )
        assert tables.disability_ix(age) == (
            tables._lookup_bracket(tables.disability_incidence_rates, age) * tables.age_curve.factor(age)
        )
    product = pk.get_product("phins_pure_risk_adjustable")
    config = pk.pricing_config_from_underwriting(store.config)
    life_shares, dis_shares, on_dis = pk._share_schedule(product, config)
    assert on_dis is bool(product.disability_benefit_on_disability_sum)
    for age in (0, 40, 64, 65, 90, 130):
        sums = pk._benefit_sums_for_age(250_000, product, config, age)
        assert life_shares[age] == sums["life_share"]
        assert dis_shares[age] == sums["disability_share"]
    stepped = pk.pricing_config_from_underwriting(
        store.config, disability_share_of_life_post65=0.4, life_share_of_coverage_post65=0.5,
    )
    life_step, dis_step, _ = pk._share_schedule(product, stepped)
    assert dis_step is not dis_shares
    for age in (0, 64, 65, 80, 130):
        sums = pk._benefit_sums_for_age(250_000, product, stepped, age)
        assert life_step[age] == sums["life_share"]
        assert dis_step[age] == sums["disability_share"]
    other = replace(product, disability_cutoff_age=80, disability_share=0.1)
    bare = pk.PricingConfig()
    life_other, dis_other, on_other = pk._share_schedule(other, bare)
    assert on_other is bool(other.disability_benefit_on_disability_sum)
    for age in (0, 79, 80, 130):
        sums = pk._benefit_sums_for_age(100_000, other, bare, age)
        assert life_other[age] == sums["life_share"]
        assert dis_other[age] == sums["disability_share"]


def test_cohort_index_matches_a_fresh_scan_and_sees_the_edit(store):
    tables = pk.table_set_from_store(store)
    override = [{"age_min": 30, "age_max": 50, "rate_per_1000": 12.5}]
    tables.cohort_overrides = {"gender:female": {"mortality_rates": override}}
    cohort = {"gender": "female"}
    merged = tables._table_for(tables.mortality_rates, cohort, "mortality_rates")
    for age in (0, 35, 60, 131, 200):
        assert tables._indexed_rate(merged, age) == tables._lookup_bracket(merged, age)
        assert tables.mortality_qx(age, cohort) == (
            tables._lookup_bracket(merged, age) * tables.age_curve.factor(age)
        )
    first = tables.mortality_qx(35, cohort)
    override[0]["rate_per_1000"] = 40
    merged_after = tables._table_for(tables.mortality_rates, cohort, "mortality_rates")
    edited = tables.mortality_qx(35, cohort)
    assert edited == tables._lookup_bracket(merged_after, 35) * tables.age_curve.factor(35)
    assert edited != first
    assert edited != tables.mortality_qx(35)


def test_inplace_rate_edit_is_priced_on_the_next_call(store):
    tables = pk.table_set_from_store(store)
    product = pk.get_product("phins_pure_risk_adjustable")
    config = pk.pricing_config_from_underwriting(store.config, savings_rate=0.0)
    customer = pk.PricingCustomer(age=40, coverage=200_000, term_years=10, adl_level=1)
    tables.mortality_qx(40)
    before = pk.price_policy(customer, product, tables, config)
    row = next(
        item for item in tables.mortality_rates
        if int(item["age_min"]) <= 40 < int(item["age_max"])
    )
    original = row["rate_per_1000"]
    try:
        row["rate_per_1000"] = float(original) + 50
        assert tables.mortality_qx(40) == (
            tables._lookup_bracket(tables.mortality_rates, 40) * tables.age_curve.factor(40)
        )
        after = pk.price_policy(customer, product, tables, config)
        assert after.annual_premium != before.annual_premium
        assert after.integrity_hash != before.integrity_hash
    finally:
        row["rate_per_1000"] = original
    restored = pk.price_policy(customer, product, tables, config)
    assert restored.annual_premium == before.annual_premium
    assert restored.integrity_hash == before.integrity_hash


def test_replacing_the_age_curve_rebuilds_the_claim_curve(store):
    tables = pk.table_set_from_store(store)
    product = pk.get_product("phins_pure_risk_adjustable")
    config = pk.pricing_config_from_underwriting(store.config, savings_rate=0.0)
    customer = pk.PricingCustomer(age=40, coverage=100_000, term_years=10, adl_level=1)
    first = tables._base_qx(tables.mortality_rates, {}, "mortality_rates")
    assert first[40] > 0
    assert tables.mortality_qx(40) == first[40]
    before = pk.price_policy(customer, product, tables, config)
    tables.age_curve = pk.AgeCurve(id="double-for-test", factor_fn=lambda age: 2.0)
    again = tables._base_qx(tables.mortality_rates, {}, "mortality_rates")
    assert again[40] == tables.mortality_qx(40)
    assert again[40] == first[40] * 2
    after = pk.price_policy(customer, product, tables, config)
    assert after.annual_premium != before.annual_premium
    assert after.integrity_hash != before.integrity_hash


def test_ages_past_130_scan_the_live_rows(store):
    tables = pk.table_set_from_store(store)
    product = pk.get_product("phins_pure_risk_adjustable")
    config = pk.pricing_config_from_underwriting(store.config, savings_rate=0.0)
    scanned = []
    original = tables.mortality_qx

    def wrapped(age, cohort=None):
        scanned.append(int(age))
        return original(age, cohort)

    tables.mortality_qx = wrapped
    customer = pk.PricingCustomer(age=120, coverage=100_000, term_years=15, adl_level=1)
    priced = pk.price_policy(customer, product, tables, config)
    assert scanned == [131, 132, 133, 134]
    tables.mortality_rates.append({"age_min": 131, "age_max": 140, "rate_per_1000": 500})
    scanned.clear()
    again = pk.price_policy(customer, product, tables, config)
    assert scanned == [131, 132, 133, 134]
    assert again.pv_mortality_claims > priced.pv_mortality_claims
    assert again.integrity_hash != priced.integrity_hash


def test_seeded_portfolio_is_stable_and_ties_to_the_cent(store):
    """The faster book prices the same lives. Components still tie to the cent."""
    def run():
        random.seed(20261210)
        return PortfolioSimulator(store).generate_portfolio(SimulationParams(
            customer_count=200,
            savings_rate=0.3,
            savings_formula="risk_premium_markup",
        ))

    first = run()
    second = run()
    assert first["profitability"]["gross_premium"] == second["profitability"]["gross_premium"]
    assert first["profitability"]["components_match"] is True
    assert abs(first["profitability"]["components_delta"]) < 0.01
    assert first["premium_reconciliation"]["all_identities_pass"] is True
    assert first["rule_integrity"]["all_checks_pass"] is True
    assert first["parameter_integrity"]["all_checks_pass"] is True
    assert first["priced_lives"][0]["integrity_hash"] == second["priced_lives"][0]["integrity_hash"]
    assert first["portfolio_summary"]["accepted_customers"] == second["portfolio_summary"]["accepted_customers"]


def test_lapse_product_carried_forward_matches_a_fresh_product(store):
    tables = pk.table_set_from_store(store)
    carried = 1.0
    for year in range(1, 31):
        carried *= max(0.0, 1.0 - tables.lapse_rate(year))
        fresh = 1.0
        for step in range(1, year + 1):
            fresh *= max(0.0, 1.0 - tables.lapse_rate(step))
        assert carried == fresh
