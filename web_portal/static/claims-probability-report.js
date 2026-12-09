// The same result is consumed by the adjuster and admin desks, inline or polled.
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
