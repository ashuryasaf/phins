import re
import shutil
import subprocess
from pathlib import Path

import pytest


CLAIMS_DASHBOARD_PATH = Path(__file__).resolve().parents[1] / "web_portal" / "static" / "claims-adjuster-dashboard.html"


def _extract_inline_scripts(html: str) -> list[str]:
    # Inline blocks only; external includes (<script src=...>) are not page logic.
    return re.findall(r"<script(?![^>]*\bsrc=)(?:[^>]*)>(.*?)</script>", html, flags=re.S)


def test_claims_dashboard_loads_agent_job_polling_helper():
    content = CLAIMS_DASHBOARD_PATH.read_text(encoding="utf-8")
    assert '<script src="/agent-jobs.js"></script>' in content
    assert "phinsAwaitJob(await fetch('/api/claims/probability-report'" in content


def test_claims_dashboard_main_script_is_not_truncated():
    content = CLAIMS_DASHBOARD_PATH.read_text(encoding="utf-8")
    scripts = _extract_inline_scripts(content)

    # The page should have two inline scripts:
    # 1) mobile nav toggle
    # 2) main dashboard logic
    assert len(scripts) == 2

    main_script = max(scripts, key=len)
    assert "generateAccumulativeRiskReport" in main_script
    assert "downloadProbabilityReportJSON" in main_script
    assert "updateRiskSummary" in main_script

    # Guard against inline HTML template strings breaking script parsing.
    assert "</script>" not in main_script


def test_claims_dashboard_handles_paginated_and_legacy_claim_shapes():
    content = CLAIMS_DASHBOARD_PATH.read_text(encoding="utf-8")

    assert "Array.isArray(data.items)" in content
    assert "Array.isArray(data.claims)" in content


def test_claims_dashboard_normalizes_status_variants():
    content = CLAIMS_DASHBOARD_PATH.read_text(encoding="utf-8")

    assert "function normalizeClaimStatus" in content
    assert "replace(/[_-]+/g, ' ')" in content
    assert "normalized === 'underreview'" in content


def test_report_modal_keeps_the_selected_claim_and_its_chat():
    """Run the actual adjuster click handler with controlled HTTP completions."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for dashboard behavior tests")
    static = CLAIMS_DASHBOARD_PATH.parent
    script = max(_extract_inline_scripts(CLAIMS_DASHBOARD_PATH.read_text()), key=len)
    functions = script[script.index("function escapeHtml("):script.index("// View customer risk report")]
    handler = script[script.index("let currentProbabilityReport"):script.index("function renderProbabilityReport")]
    summary = script[script.index("function updateRiskSummary()"):script.index("// Initial load", script.index("function updateRiskSummary()"))]
    listing = script[script.index("let claimsLoadError"):script.index("function displayClaims")]
    harness = """
        const assert = require('node:assert/strict');
        const elements = {};
        const document = { getElementById: id => elements[id] ||= {style: {}} };
        const token = 'local';
        const formatNumber = String;
        const phinsAwaitJob = async r => r;
        const fetches = [];
        const fetch = () => new Promise(resolve => fetches.push(resolve));
        const renderProbabilityReport = () => {};
        const allClaims = [{id:'A', claims_chat_id:'CLCHAT-A'}, {id:'B'}].map(sanitizeClaimForUI);
        const ok = id => ({ok:true, status:200, json:async () => ({success:true, report:{claim_id:id}})});
        (async () => {
            updateRiskSummary();
            assert.equal(elements['sum-at-risk'].textContent, '—');
            assert.deepEqual(claimProbabilityLabels({authenticity_probability:0.8625,
                authenticity_percentage:'86.2%'}), {authentic:'86.2%', fraud:'13.8%'});
            assert.deepEqual(claimProbabilityLabels({authenticity_probability:1}), {authentic:'100.0%', fraud:'0.0%'});
            const unknown = {days:'Not assessed', years:'Not assessed', contestability:'Not assessed'};
            assert.deepEqual(claimTimelineLabels(), unknown);
            assert.deepEqual(claimTimelineLabels({days_since_policy:null, years_since_policy:null,
                within_contestability:null}), unknown);
            assert.deepEqual(claimTimelineLabels({days_since_policy:0, years_since_policy:0,
                within_contestability:true}), {days:'0', years:'0.00', contestability:'Active'});
            assert.equal(claimTimelineLabels({within_contestability:false}).contestability, 'Expired');
            assert.equal(allClaims[0].claims_chat_id, 'CLCHAT-A');
            const first = openProbabilityReport('A');
            const second = openProbabilityReport('B');
            fetches[1](ok('B')); await second;
            fetches[0](ok('A')); await first;
            assert.equal(currentProbabilityReport.claim_id, 'B');
            const mismatch = openProbabilityReport('A');
            fetches[2](ok('B')); await mismatch;
            assert.equal(currentProbabilityReport, null);
            assert.equal(elements['download-json-btn'].style.display, 'none');
            const denied = openProbabilityReport('A');
            fetches[3]({ok:false, status:403, json:async () => ({error:'Claims report access denied'})});
            await denied;
            assert.match(elements['probability-content'].innerHTML, /access|permission/i);
            const refresh = loadClaims();
            fetches[4]({ok:false, status:429}); await refresh;
            filterClaims();
            assert.match(elements['claims-list'].textContent, /Too many requests/);
        })().catch(err => {console.error(err); process.exitCode = 1});
    """
    helper = static / "claims-probability-report.js"
    assert script.count("claimTimelineLabels(report.timeline_analysis") == 2  # adjuster modal and print
    assert "claimTimelineLabels(report.timeline_analysis" in (static / "admin.html").read_text()
    subprocess.run([node, "-"], input="\n".join([
        helper.read_text(), functions, handler, summary, listing, harness,
    ]), text=True, check=True, timeout=10)
