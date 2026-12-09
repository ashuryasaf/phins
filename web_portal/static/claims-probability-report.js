// The same result is consumed by the adjuster and admin desks, inline or polled.
function claimAssessmentRequest(claimId) {
    // Each intentional click reads the current evidence. A retry of that POST
    // retains its key; an older completed job is not today's assessment.
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return JSON.stringify({id: claimId, request_id: Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')});
}

function claimProbabilityLabels(report) {
    // Use the explanation's display precision, including for previously queued
    // reports. Only numeric percentages can enter a report's HTML or print view.
    const printed = /^(\d{1,3}\.\d)%$/.exec(report.authenticity_percentage || '');
    const percent = printed ? Number(printed[1]) : Number(report.authenticity_probability) * 100;
    if (!Number.isFinite(percent) || percent < 0 || percent > 100) {
        return {authentic: '—', fraud: '—'};
    }
    const tenths = Math.round(percent * 10);
    return {authentic: (tenths / 10).toFixed(1) + '%', fraud: ((1000 - tenths) / 10).toFixed(1) + '%'};
}

function claimTimelineLabels(timeline = {}) {
    return {
        days: Number.isFinite(timeline.days_since_policy) ? String(timeline.days_since_policy) : 'Not assessed',
        years: Number.isFinite(timeline.years_since_policy) ? timeline.years_since_policy.toFixed(2) : 'Not assessed',
        contestability: timeline.within_contestability === true ? 'Active'
            : timeline.within_contestability === false ? 'Expired' : 'Not assessed'
    };
}

async function readClaimProbabilityReport(response, claimId) {
    if (!response.ok) {
        const messages = {
            401: 'Your session has expired. Sign in again.',
            403: 'Your account does not have permission to review this claim.',
            404: 'The claim or report job is no longer available. Refresh the claims list.',
            422: 'The stored claim data could not be assessed. Review the source record.',
            503: 'The report service is unavailable. Try again later.',
            504: 'The report job has not finished. Check again later.'
        };
        // Server and worker exceptions may include private evidence or SQL parameters.
        throw new Error(messages[response.status] || `The report request failed (HTTP ${response.status}).`);
    }
    const data = await response.json();
    if (data?.success !== true || data.report?.claim_id !== claimId) {
        throw new Error('No matching report was returned for the selected claim.');
    }
    return data.report;
}
