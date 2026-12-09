"""
PHINS Claims Bot Service
========================
AI-powered claims assessment bot that processes metadata (photos, medical reports,
documents, audio, video) and creates comprehensive fraud probability reports.

Features:
- Multi-type metadata processing for claims evidence
- Fraud detection and probability scoring
- Underwriting cross-reference for hidden condition detection
- AI-based claim legitimacy assessment
- Integration with existing pipeline (preserves all customer data)
- Data integrity protection (READ-ONLY access to historical data)

Author: PHINS Platform
Version: 1.0.0
"""

from dataclasses import dataclass, field
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Dict, List, Any, Optional, Tuple
import hashlib
import json
import logging
import uuid
import math
import random
import re
import sys

from services.agent_metrics import instrument_agent
from services.agent_helpers import safe_float, safe_int
from services.hydrated_store import artifact_store, db_mode_enabled
from services.underwriting_integrity_service import claim_assessment_inputs, claim_declared_conditions

logger = logging.getLogger('phins.claims_bot')


# ============================================================================
# ENUMS
# ============================================================================

class ClaimMetadataType(Enum):
    """Types of metadata for claim evidence"""
    INJURY_PHOTO = "injury_photo"
    MEDICAL_REPORT = "medical_report"
    RECEIPT = "receipt"
    HOSPITAL_BILL = "hospital_bill"
    POLICE_REPORT = "police_report"
    PRESCRIPTION = "prescription"
    DISABILITY_UPDATE = "disability_update"
    DEATH_CERTIFICATE = "death_certificate"
    WITNESS_STATEMENT = "witness_statement"
    VIDEO_EVIDENCE = "video_evidence"
    AUDIO_STATEMENT = "audio_statement"
    OTHER = "other"


class FraudIndicatorType(Enum):
    """Types of fraud indicators"""
    TIMING_SUSPICIOUS = "timing_suspicious"
    CONDITION_HIDDEN_AT_UW = "condition_hidden_at_uw"
    DOCUMENT_TAMPERED = "document_tampered"
    INCONSISTENT_STATEMENTS = "inconsistent_statements"
    EXCESSIVE_CLAIM_HISTORY = "excessive_claim_history"
    PROVIDER_FLAGGED = "provider_flagged"
    AMOUNT_SUSPICIOUS = "amount_suspicious"
    PATTERN_MATCH_FRAUD = "pattern_match_fraud"
    IDENTITY_MISMATCH = "identity_mismatch"
    PRE_EXISTING_UNDISCLOSED = "pre_existing_undisclosed"


class ClaimDecisionType(Enum):
    """Claim decision recommendations"""
    APPROVE_FULL = "approve_full"
    APPROVE_PARTIAL = "approve_partial"
    REFER_INVESTIGATION = "refer_investigation"
    REFER_MEDICAL_REVIEW = "refer_medical_review"
    DENY_FRAUD_SUSPECTED = "deny_fraud_suspected"
    DENY_NOT_COVERED = "deny_not_covered"
    DENY_HIDDEN_CONDITION = "deny_hidden_condition"
    PENDING_MORE_INFO = "pending_more_info"


# ============================================================================
# DATA CLASSES
# ============================================================================

@dataclass
class HiddenCondition:
    """Represents a condition that may have been hidden during underwriting"""
    condition_name: str
    icd_code: str
    evidence_source: str
    detection_confidence: float
    estimated_onset_date: Optional[datetime]
    was_before_policy: bool
    causal_link_to_claim: bool
    severity: str
    deliberate_concealment_score: float
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            'condition_name': self.condition_name,
            'icd_code': self.icd_code,
            'evidence_source': self.evidence_source,
            'detection_confidence': self.detection_confidence,
            'estimated_onset_date': self.estimated_onset_date.isoformat() if self.estimated_onset_date else None,
            'was_before_policy': self.was_before_policy,
            'causal_link_to_claim': self.causal_link_to_claim,
            'severity': self.severity,
            'deliberate_concealment_score': self.deliberate_concealment_score
        }


@dataclass
class FraudIndicator:
    """Individual fraud indicator"""
    id: str
    indicator_type: FraudIndicatorType
    severity: float  # 0.0-1.0
    evidence: List[str]
    explanation: str
    recommendation: str
    requires_investigation: bool
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            'id': self.id,
            'indicator_type': self.indicator_type.value,
            'severity': self.severity,
            'evidence': self.evidence,
            'explanation': self.explanation,
            'recommendation': self.recommendation,
            'requires_investigation': self.requires_investigation
        }


@dataclass
class ClaimProbabilityReport:
    """Comprehensive claim probability/fraud assessment report"""
    id: str
    claim_id: str
    customer_id: str
    policy_id: str
    assessment_date: datetime
    
    # Core Probability Scores (0.0 = fraud, 1.0 = legitimate)
    authenticity_probability: float  # Overall probability claim is authentic
    fraud_probability: float  # Probability of fraud (1 - authenticity)
    
    # Component Scores
    document_authenticity_score: float
    medical_consistency_score: float
    timing_legitimacy_score: float
    amount_reasonability_score: float
    customer_history_score: float
    underwriting_alignment_score: float
    
    # Hidden Conditions Detection
    hidden_conditions_detected: List[HiddenCondition] = field(default_factory=list)
    hidden_condition_impact: float = 0.0
    
    # Fraud Indicators
    fraud_indicators: List[FraudIndicator] = field(default_factory=list)
    
    # Policy Timeline Analysis
    time_since_policy_start_days: int = 0
    time_since_policy_start_years: float = 0.0
    is_within_contestability: bool = False
    contestability_period_years: float = 2.0
    
    # Decision
    recommendation: ClaimDecisionType = ClaimDecisionType.PENDING_MORE_INFO
    confidence_level: float = 0.0
    risk_level: str = "medium"
    explanation: str = ""
    
    # AI Analysis Summary
    ai_summary: str = ""
    key_findings: List[str] = field(default_factory=list)
    red_flags: List[str] = field(default_factory=list)
    green_flags: List[str] = field(default_factory=list)
    
    # Metadata
    evidence_processed: int = 0
    processing_time_seconds: float = 0.0
    model_version: str = "1.0.0"
    # Shared evidence pipeline (B1): summary of the Document Intelligence
    # facts consumed for this claim and their provenance references
    # (fact ids / document ids / page / offsets — never the snippet text).
    evidence: Dict[str, Any] = field(default_factory=dict)
    evidence_provenance: List[Dict[str, Any]] = field(default_factory=list)
    # Calibration loop: AI decision-log id and the shadow model comparison.
    decision_id: str = ""
    model_shadow: Dict[str, Any] = field(default_factory=dict)
    
    def to_dict(self) -> Dict[str, Any]:
        # Match the explanation's precision. Rounding complementary probabilities
        # independently can make the displayed pair sum to 99.9% or 100.1%.
        authentic = f"{self.authenticity_probability:.1%}"
        return {
            'id': self.id,
            'claim_id': self.claim_id,
            'customer_id': self.customer_id,
            'policy_id': self.policy_id,
            'assessment_date': self.assessment_date.isoformat() if self.assessment_date else None,
            
            # Core probabilities
            'authenticity_probability': round(self.authenticity_probability, 4),
            'authenticity_percentage': authentic,
            'fraud_probability': round(self.fraud_probability, 4),
            'fraud_percentage': f"{100 - float(authentic[:-1]):.1f}%",
            
            # Component scores
            'component_scores': {
                'document_authenticity': round(self.document_authenticity_score, 3),
                'medical_consistency': round(self.medical_consistency_score, 3),
                'timing_legitimacy': round(self.timing_legitimacy_score, 3),
                'amount_reasonability': round(self.amount_reasonability_score, 3),
                'customer_history': round(self.customer_history_score, 3),
                'underwriting_alignment': round(self.underwriting_alignment_score, 3)
            },
            
            # Hidden conditions
            'hidden_conditions': {
                'detected': len(self.hidden_conditions_detected),
                'conditions': [hc.to_dict() for hc in self.hidden_conditions_detected],
                'impact_score': round(self.hidden_condition_impact, 3)
            },
            
            # Fraud indicators
            'fraud_indicators': {
                'count': len(self.fraud_indicators),
                'indicators': [fi.to_dict() for fi in self.fraud_indicators],
                'high_severity_count': sum(1 for fi in self.fraud_indicators if fi.severity > 0.7)
            },
            
            # Timeline
            'timeline_analysis': {
                'days_since_policy': self.time_since_policy_start_days,
                'years_since_policy': round(self.time_since_policy_start_years, 2),
                'within_contestability': self.is_within_contestability,
                'contestability_period_years': self.contestability_period_years
            },
            
            # Decision
            'recommendation': self.recommendation.value,
            'recommendation_display': self.recommendation.value.replace('_', ' ').title(),
            'confidence_level': round(self.confidence_level, 3),
            'confidence_percentage': f"{self.confidence_level * 100:.1f}%",
            'risk_level': self.risk_level,
            'explanation': self.explanation,
            
            # AI Summary
            'ai_analysis': {
                'summary': self.ai_summary,
                'key_findings': self.key_findings,
                'red_flags': self.red_flags,
                'green_flags': self.green_flags
            },
            
            # Shared evidence pipeline
            'evidence': {**dict(self.evidence), 'provenance': list(self.evidence_provenance)},
            
            # Metadata
            'metadata': {
                'evidence_processed': self.evidence_processed,
                'processing_time_seconds': round(self.processing_time_seconds, 3),
                'model_version': self.model_version,
                'decision_id': self.decision_id,
                'model_shadow': dict(self.model_shadow),
            }
        }


def _read_claim_chat_seal(chat_id):
    """mark_submitted gives this event a stable primary key in both stores."""
    entry_id = f"SEAL-{chat_id}"
    if db_mode_enabled():
        from database.manager import DatabaseManager
        with DatabaseManager() as db:
            row = db.platform_ledger.get_by_id(entry_id)
            result = row.to_dict() if row is not None else None
            db.rollback()
            return result
    # A worker has no portal ledger. Never start a server to look for one.
    portal = sys.modules.get('web_portal.server')
    return getattr(portal, 'TRANSACTION_LEDGER', {}).get(entry_id)


def _file_digest(item):
    if not isinstance(item, dict):
        return None
    value = item.get('sha256')
    note = item.get('note')
    if not value and isinstance(note, str) and note.startswith('sha256:'):
        value = note[7:]
    return value.lower() if isinstance(value, str) and re.fullmatch(r'[a-fA-F0-9]{64}', value) else None


def _belongs_to_claim(item, claim):
    return isinstance(item, dict) and all(
        not item.get(key) or item[key] == claim.get(target)
        for key, target in (('claim_id', 'id'), ('customer_id', 'customer_id'), ('policy_id', 'policy_id'))
    )


def _compare_filed_media(attachments, claim):
    """Compare recorded fingerprints, not bytes. Added files do not invalidate a filing."""
    filed = {_file_digest(item) for item in attachments}
    current_files = claim.get('files')
    if None in filed or not isinstance(current_files, list):
        return 'not_comparable'
    current = {_file_digest(item) for item in current_files if _belongs_to_claim(item, claim)}
    if filed <= current:
        return 'match'
    if None in current or safe_int(claim.get('files_count')) > len(current_files):
        return 'not_comparable'
    return 'mismatch'


def _amount_for_comparison(value):
    try:
        amount = Decimal(str(value))
        return amount if amount.is_finite() else None
    except InvalidOperation:
        return None


def _claim_chat_provenance(claim_id, claim):
    """Value-free projection of a verified filing. Never consult a live chat or its score."""
    withheld = {'status': 'withheld'}
    chat_id, customer_id = claim.get('claims_chat_id'), claim.get('customer_id')
    if not customer_id or not isinstance(chat_id, str) or claim.get('id', claim_id) != claim_id:
        return withheld
    try:
        from services.chat_answer_revisions import _verified_chat_event, _verify_seal_integrity
        row = _read_claim_chat_seal(chat_id)
        if not isinstance(row, dict):
            return withheld
        event = _verified_chat_event(row, chat_id, 'claims_chat')
        if (not event or event.get('event_type') != 'claims_chat.process_sealed'
                or event.get('id') != f'SEAL-{chat_id}' or event.get('claim_id') != claim_id
                or event.get('customer_id') != customer_id or row.get('customer_id') != customer_id):
            return withheld
        seal = event.get('seal')
        if (not isinstance(seal, dict) or seal.get('kind') != 'claim' or seal.get('integrity_ok') is not True
                or seal.get('application_id') != chat_id or seal.get('status') != 'submitted'
                or not _verify_seal_integrity(seal)[0]):
            return withheld
        subject = seal.get('subject') or {}
        if subject.get('customer_id') != customer_id:
            return withheld
        evidence = seal.get('evidence') or {}
        answers = evidence.get('answers') or {}
        billing, health = subject.get('billing') or {}, subject.get('health') or {}
        links = {'claim_id': claim_id, 'customer_id': customer_id, 'policy_id': claim.get('policy_id'),
                 'application_id': chat_id}
        for bound in (row, event, seal, subject, billing, answers, answers.get('claimant') or {},
                      evidence.get('filing') or {}, evidence.get('claim_processing') or {}):
            if any(bound.get(key) and bound[key] != value for key, value in links.items()):
                return withheld
        if claim.get('chat_process_head') and claim['chat_process_head'] != seal.get('revision_head'):
            return withheld

        checks = {}
        for label, filed, now in (
            ('claimed_amount', _amount_for_comparison(billing.get('claimed_amount')),
             _amount_for_comparison(claim.get('claimed_amount'))),
            ('claim_type', health.get('claim_type'), claim.get('type')),
            ('incident_date', health.get('incident_date'), claim.get('incident_date')),
        ):
            if filed in (None, '') or now in (None, ''):
                checks[label] = 'not_comparable'
            else:
                checks[label] = 'match' if filed == now else 'mismatch'
        if evidence.get('attachments'):
            checks['file_digests'] = _compare_filed_media(evidence['attachments'], claim)
        return {'status': 'verified', 'source': event['event_type'], 'snapshot': 'historical_filing',
                'entry_sha256': event['entry_hash'], 'seal_version': seal.get('version', 1),
                'comparisons': checks}
    except Exception as exc:
        # A corrupt record or unavailable ledger is not evidence against the claimant.
        logger.warning('Claims chat filing evidence withheld (%s)', type(exc).__name__)
        return withheld


def _filing_finding(provenance):
    if provenance['status'] != 'verified':
        return 'Linked claims chat: no verified filing snapshot for this claim. Review the link; chat evidence was withheld.', True
    checks = provenance['comparisons']
    labels = {'claimed_amount': 'claimed amount', 'claim_type': 'claim type',
              'incident_date': 'incident date', 'file_digests': 'attachment fingerprints'}
    notes = ['Linked claims chat: fresh assessment compared with the historical filing snapshot.']
    for status, prefix in (('match', 'Match'), ('mismatch', 'Review mismatch'),
                           ('not_comparable', 'Not comparable')):
        fields = [labels[field] for field, result in checks.items() if result == status]
        if fields:
            notes.append(f"{prefix}: {', '.join(fields)}.")
    notes.append('This comparison does not change the score. The current score and recommendation can differ '
                 'from the original assessment at filing, which remains in Chat process.')
    return ' '.join(notes), any(v != 'match' for v in checks.values())


def _evidence_record_count(claim, evidence):
    """Count identifiable file records once when also indexed by Document Intelligence."""
    doc_ids = set(evidence.document_ids) if evidence else set()
    shas = set(evidence.sha256s) if evidence else set()
    count = len(doc_ids)
    for item in claim['files']:
        if not _belongs_to_claim(item, claim):
            continue
        ids = {i for i in (item.get('persistent_doc_id'), item.get('id')) if isinstance(i, str) and i}
        sha = _file_digest(item)
        if (ids or sha) and not (ids & doc_ids or sha in shas):
            count += 1
        doc_ids.update(ids)
        if sha:
            shas.add(sha)
    return count


# ============================================================================
# CLAIMS BOT SERVICE
# ============================================================================

class ClaimsBotService:
    """
    AI-powered Claims Bot Service.
    
    Analyzes claim evidence and generates probability reports for fraud detection.
    Cross-references with underwriting data to detect hidden conditions.
    
    DATA INTEGRITY: All customer/policy/underwriting data is READ-ONLY.
    """
    
    # Contestability period (typically 2 years)
    CONTESTABILITY_PERIOD_YEARS = 2.0

    # Maximum probability reports retained in memory (advisory artifacts).
    MAX_RETAINED_REPORTS = 5000
    
    # Weights for probability calculation
    SCORE_WEIGHTS = {
        'document_authenticity': 0.15,
        'medical_consistency': 0.25,
        'timing_legitimacy': 0.15,
        'amount_reasonability': 0.15,
        'customer_history': 0.10,
        'underwriting_alignment': 0.20
    }
    
    # Known high-risk medical conditions
    HIGH_RISK_CONDITIONS = {
        'heart_disease': {'icd_prefix': 'I', 'risk_factor': 0.8},
        'cancer': {'icd_prefix': 'C', 'risk_factor': 0.9},
        'diabetes': {'icd_prefix': 'E11', 'risk_factor': 0.6},
        'stroke': {'icd_prefix': 'I6', 'risk_factor': 0.85},
        'chronic_kidney': {'icd_prefix': 'N18', 'risk_factor': 0.7},
        'copd': {'icd_prefix': 'J44', 'risk_factor': 0.65},
        'heart_surgery': {'icd_prefix': 'Z95', 'risk_factor': 0.9}
    }
    
    def __init__(self,
                 customers: Dict = None,
                 policies: Dict = None,
                 claims: Dict = None,
                 underwriting: Dict = None,
                 audit_service = None):
        """
        Initialize Claims Bot Service.
        
        All data stores are READ-ONLY except for bot's own reports.
        """
        self.bot_id = f"CLM-BOT-{uuid.uuid4().hex[:8]}"
        self.version = "1.0.0"
        
        # Data stores (READ-ONLY). Empty portal dicts keep their identity so
        # records added after start-up are visible to this instance.
        self._customers = customers if customers is not None else {}
        self._policies = policies if policies is not None else {}
        self._claims = claims if claims is not None else {}
        self._underwriting = underwriting if underwriting is not None else {}
        self._audit = audit_service
        
        # Bot's own data (WRITE allowed). Durable in DB mode (A4): rows in
        # ``agent_artifacts`` (agent claims_bot / kind probability_report) with a
        # read-through cache, so reports survive restarts and every web/worker
        # instance sees the same set. Plain dict semantics in memory mode.
        self.reports: Dict[str, ClaimProbabilityReport] = artifact_store(
            'claims_bot.reports', agent_id='claims_bot', kind='probability_report',
            record_type=ClaimProbabilityReport,
            subject=lambda r: ('claim', r.claim_id),
        )
        
        print(f"[CLAIMS-BOT] Initialized: {self.bot_id}")
    
    def _generate_id(self, prefix: str) -> str:
        """Generate unique ID"""
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        unique = uuid.uuid4().hex[:6].upper()
        return f"{prefix}-{timestamp}-{unique}"
    
    def _log_event(self, action: str, entity: str, entity_id: str, details: Dict = None):
        """Log event to the in-process audit service and the durable audit store.

        Best-effort and non-fatal: a logging failure must never break claim
        assessment. Failures are logged at warning level rather than silently
        swallowed, so audit gaps are observable instead of invisible.
        """
        if self._audit:
            # An in-process AuditService already persists durably to the
            # audit_logs table via its own _persist_event path, so mirroring
            # again here would create duplicate rows for the same event.
            try:
                self._audit.log('claims_bot', action, entity, entity_id, details or {})
            except Exception as exc:
                logger.warning("claims_bot in-process audit log failed: %s", exc)
        else:
            # Durable audit parity: with no in-process audit service wired,
            # mirror to the audit_logs table when a database is configured.
            # No-op in pure in-memory/demo runtimes.
            try:
                from services.ai_audit_bridge import record_ai_audit
                record_ai_audit(
                    action=f'claims_bot_{action}',
                    entity_type=entity,
                    entity_id=entity_id,
                    details=details or {},
                    username='claims_bot',
                    customer_id=(details or {}).get('customer_id'),
                )
            except Exception as exc:
                logger.warning("claims_bot durable audit mirror failed: %s", exc)
        print(f"[CLAIMS-BOT] {action}: {entity}:{entity_id}")
    
    # =========================================================================
    # Core Analysis Methods
    # =========================================================================
    
    @instrument_agent('claims_bot', decision_key='recommendation')
    def generate_probability_report(self, claim_id: str) -> Optional[ClaimProbabilityReport]:
        """
        Generate a comprehensive probability report for a claim.
        
        This is the main entry point for claim assessment.
        """
        start_time = datetime.now()
        
        # Get claim data (READ-ONLY)
        claim = self._claims.get(claim_id)
        if not claim:
            print(f"[CLAIMS-BOT] Claim not found: {claim_id}")
            return None

        filing = _claim_chat_provenance(claim_id, claim) if claim.get('claims_chat_id') else None
        customer, policy, underwriting = claim_assessment_inputs(
            claim, self._customers, self._policies, self._underwriting)
        customer_id = str(claim.get('customer_id') or '').strip() or policy.get('customer_id')
        policy_id = claim.get('policy_id')
        # Local read models only: DatabaseDict records write through on mutation.
        claim = {**claim, 'customer_id': customer_id,
                 'files': claim['files'] if isinstance(claim.get('files'), list) else [],
                 'files_count': max(0, safe_int(claim.get('files_count')))}
        declared, declarations_complete = claim_declared_conditions(underwriting)
        if underwriting:
            underwriting = {**underwriting, 'medical_conditions': declared,
                            'disability_percentage': safe_float(underwriting.get('disability_percentage'),
                                                                default=None, finite_only=True),
                            'bmi': safe_float(underwriting.get('bmi'), default=None, finite_only=True)}
        
        # Calculate timeline. Both dates have to parse. A policy withheld
        # from this assessment (an owner conflict clears it) has no elapsed
        # time — that is not a claim filed on day zero.
        policy_start = self._parse_date(policy.get('start_date'))
        claim_filed = self._parse_date(claim.get('filed_date') or claim.get('created_date'))
        
        days_since_policy = 0
        years_since_policy = 0.0
        within_contestability = True
        elapsed_days = None
        
        if policy_start and claim_filed:
            days_since_policy = (claim_filed - policy_start).days
            years_since_policy = days_since_policy / 365.25
            within_contestability = years_since_policy < self.CONTESTABILITY_PERIOD_YEARS
            elapsed_days = days_since_policy
        
        # Shared evidence pipeline (B1): facts the Document Intelligence
        # pipeline already extracted from this claim's documents.
        evidence = self._evidence_bundle(claim_id, customer_id) if customer_id else None
        
        # Calculate component scores
        document_score = self._analyze_document_authenticity(claim, evidence)
        medical_score = self._analyze_medical_consistency(claim, underwriting, declarations_complete)
        timing_score = self._analyze_timing_legitimacy(claim, policy, elapsed_days)
        amount_score = self._analyze_amount_reasonability(claim, policy)
        history_score = self._analyze_customer_history(customer_id)
        uw_alignment_score = self._analyze_underwriting_alignment(claim, underwriting)
        
        # Detect hidden conditions
        hidden_conditions = self._detect_hidden_conditions(claim, declared, policy_start) if declarations_complete else []
        hidden_impact = sum(hc.deliberate_concealment_score for hc in hidden_conditions) / max(len(hidden_conditions), 1)
        
        # Detect fraud indicators
        fraud_indicators = self._detect_fraud_indicators(
            claim, customer, policy, underwriting,
            elapsed_days, hidden_conditions
        )
        
        # Calculate overall probability
        base_authenticity = (
            document_score * self.SCORE_WEIGHTS['document_authenticity'] +
            medical_score * self.SCORE_WEIGHTS['medical_consistency'] +
            timing_score * self.SCORE_WEIGHTS['timing_legitimacy'] +
            amount_score * self.SCORE_WEIGHTS['amount_reasonability'] +
            history_score * self.SCORE_WEIGHTS['customer_history'] +
            uw_alignment_score * self.SCORE_WEIGHTS['underwriting_alignment']
        )
        
        # Apply penalties
        fraud_penalty = sum(fi.severity * 0.1 for fi in fraud_indicators)
        hidden_penalty = hidden_impact * 0.3 if hidden_conditions else 0
        
        authenticity_probability = max(0.0, min(1.0, base_authenticity - fraud_penalty - hidden_penalty))
        fraud_probability = 1.0 - authenticity_probability
        
        # Determine risk level
        if authenticity_probability >= 0.85:
            risk_level = "low"
        elif authenticity_probability >= 0.65:
            risk_level = "medium"
        elif authenticity_probability >= 0.45:
            risk_level = "high"
        else:
            risk_level = "critical"
        
        # Make recommendation
        recommendation, confidence, explanation = self._make_recommendation(
            authenticity_probability, fraud_indicators, hidden_conditions,
            within_contestability, claim
        )
        
        # Generate AI summary
        ai_summary, key_findings, red_flags, green_flags = self._generate_ai_summary(
            claim, authenticity_probability, fraud_indicators,
            hidden_conditions, risk_level, declarations_complete
        )
        self._append_evidence_findings(evidence, key_findings, red_flags)
        evidence_summary = evidence.to_dict() if evidence else {}
        evidence_count = _evidence_record_count(claim, evidence)
        if filing is not None:
            note, needs_review = _filing_finding(filing)
            key_findings.append(note)
            (red_flags if needs_review else green_flags).append(note)
            evidence_summary['claims_chat'] = filing
            evidence_count += int(filing['status'] == 'verified')

        # Shadow model + AI decision log (B1): the rules above decided; the
        # ``claims_scorer`` artifact (if any) is compared and logged only.
        shadow_features = {
            'document_score': document_score, 'medical_score': medical_score,
            'timing_score': timing_score, 'amount_score': amount_score,
            'history_score': history_score, 'uw_alignment_score': uw_alignment_score,
            'fraud_indicators': len(fraud_indicators), 'hidden_conditions': len(hidden_conditions),
            'days_since_policy': days_since_policy,
        }
        shadow = self._shadow(shadow_features, authenticity_probability, claim_id)
        
        # Create report
        report_id = self._generate_id('PROB-RPT')
        report = ClaimProbabilityReport(
            id=report_id,
            claim_id=claim_id,
            customer_id=customer_id,
            policy_id=policy_id,
            assessment_date=datetime.now(),
            authenticity_probability=authenticity_probability,
            fraud_probability=fraud_probability,
            document_authenticity_score=document_score,
            medical_consistency_score=medical_score,
            timing_legitimacy_score=timing_score,
            amount_reasonability_score=amount_score,
            customer_history_score=history_score,
            underwriting_alignment_score=uw_alignment_score,
            hidden_conditions_detected=hidden_conditions,
            hidden_condition_impact=hidden_impact,
            fraud_indicators=fraud_indicators,
            time_since_policy_start_days=days_since_policy,
            time_since_policy_start_years=years_since_policy,
            is_within_contestability=within_contestability,
            recommendation=recommendation,
            confidence_level=confidence,
            risk_level=risk_level,
            explanation=explanation,
            ai_summary=ai_summary,
            key_findings=key_findings,
            red_flags=red_flags,
            green_flags=green_flags,
            evidence_processed=evidence_count,
            processing_time_seconds=(datetime.now() - start_time).total_seconds(),
            evidence=evidence_summary,
            evidence_provenance=self._provenance_refs(evidence),
            model_shadow=shadow,
        )
        report.decision_id = self._record_decision(report, shadow_features, shadow, customer)
        
        # Store report (bounded to avoid unbounded memory growth on a
        # long-running server; oldest reports are evicted first).
        self.reports[report_id] = report
        self._enforce_report_cap()
        self._persist_report(report, claim_id=claim_id, customer_id=customer_id)
        
        self._log_event('probability_report_generated', 'claim', claim_id, {
            'report_id': report_id,
            'customer_id': customer_id,
            'authenticity': authenticity_probability,
            'fraud_indicators': len(fraud_indicators),
            'hidden_conditions': len(hidden_conditions)
        })
        
        return report

    def _persist_report(self, report: 'ClaimProbabilityReport', *,
                        claim_id: str, customer_id: str) -> None:
        """Append the generated report to the durable assessment history.

        Reports were previously held only in process memory (``self.reports``)
        so a restart erased the audit trail. Every generated report is now
        also written append-only through the assessment record service
        (assessment_type='claims_probability_report'); the in-memory map
        stays as the fast read path. Best-effort — a persistence failure
        never blocks report generation.
        """
        try:
            from services.assessment_record_service import get_assessment_record_service
            get_assessment_record_service().record_assessment(
                subject_type="claim",
                subject_id=claim_id,
                assessment_type="claims_probability_report",
                customer_id=customer_id,
                score=report.fraud_probability,
                level=getattr(report.risk_level, "value", report.risk_level),
                recommendation=getattr(report.recommendation, "value",
                                       report.recommendation),
                details=report.to_dict(),
                engine="claims_bot",
                engine_version="probability-report-1",
            )
        except Exception as exc:
            logger.warning("claims_bot report persistence skipped: %s", exc)

    def _enforce_report_cap(self) -> None:
        """Keep at most ``MAX_RETAINED_REPORTS`` reports (memory or table).

        Probability reports are advisory artifacts (the authoritative claim
        state lives on the claim record), so evicting the oldest ones is safe
        and prevents unbounded growth in long-lived processes.
        """
        try:
            if getattr(self.reports, 'durable', False):
                # DB-side prune: the table is the shared truth, so the cap is
                # enforced there (oldest by created_date) and mirrored into
                # this instance's cache.
                self.reports.prune_durable(self.MAX_RETAINED_REPORTS)
                return
            overflow = len(self.reports) - self.MAX_RETAINED_REPORTS
            if overflow <= 0:
                return
            oldest = sorted(
                self.reports.values(), key=lambda r: r.assessment_date
            )[:overflow]
            for report in oldest:
                self.reports.pop(report.id, None)
        except Exception as exc:
            logger.warning("claims_bot report cap enforcement failed: %s", exc)
    
    # =========================================================================
    # Component Analysis Methods
    # =========================================================================
    
    def _parse_date(self, date_str) -> Optional[datetime]:
        """Parse date string to datetime"""
        if not date_str:
            return None
        if isinstance(date_str, datetime):
            return date_str
        if isinstance(date_str, date):
            return datetime.combine(date_str, datetime.min.time())
        try:
            # Handle ISO format
            if 'T' in str(date_str):
                return datetime.fromisoformat(str(date_str).replace('Z', '+00:00').split('+')[0])
            return datetime.strptime(str(date_str), '%Y-%m-%d')
        except:
            return None
    
    def _analyze_document_authenticity(self, claim: Dict, evidence=None) -> float:
        """Analyze document authenticity score.

        ``evidence`` is the claim's :class:`~services.evidence_facts.EvidenceBundle`
        (documents ingested through Document Intelligence). Pipeline documents
        count as supporting evidence exactly like ``claim['files']``; a
        recorded cross-document contradiction lowers the score and is
        surfaced as a red flag — it is never resolved here.
        """
        score = 0.85  # Base score
        
        # Check for files/evidence
        files = claim.get('files', [])
        files_count = claim.get('files_count', 0)
        pipeline_docs = evidence.document_count if evidence is not None else 0
        
        if files or files_count > 0 or pipeline_docs > 0:
            score += 0.05  # Has supporting documents
        
        # Check for tampering flags (simulated)
        if claim.get('tampering_detected'):
            score -= 0.5

        if evidence is not None:
            if evidence.contradictions:
                score -= 0.25  # documents disagree on a one-true-value field
            if evidence.extraction_incomplete():
                score -= 0.05  # a document yielded no text (scan/OCR gap)
        
        # Check description quality
        description = claim.get('description') or ''  # DB rows carry None, not ''
        if len(description) > 50:
            score += 0.05  # Detailed description
        
        return max(0.0, min(1.0, score))

    # ---- Shared evidence pipeline / model shadow (B1) ----------------------

    SHADOW_MODEL_NAME = 'claims_scorer'
    MAX_PROVENANCE_REFS = 100

    def _evidence_bundle(self, claim_id: str, customer_id: Optional[str]):
        """Facts for the documents attached to ``claim_id``; None if unavailable."""
        try:
            from services.evidence_facts import bundle_for_entity
            return bundle_for_entity('claim', claim_id, customer_id=customer_id)
        except Exception as exc:  # advisory input, never a dependency
            logger.warning("claims_bot evidence bundle skipped for %s: %s", claim_id, exc)
            return None

    @classmethod
    def _provenance_refs(cls, evidence) -> List[Dict[str, Any]]:
        """Provenance references without the source snippet (no raw text in reports)."""
        if evidence is None:
            return []
        refs = []
        for f in evidence.facts[:cls.MAX_PROVENANCE_REFS]:
            refs.append({
                'fact_id': f.get('fact_id'), 'fact_type': f.get('fact_type'),
                'label': f.get('label'), 'confidence': f.get('confidence'),
                'document_id': f.get('source_document_id'),
                'document_sha256': f.get('source_document_sha256'),
                'page': f.get('page'), 'char_start': f.get('char_start'),
                'char_end': f.get('char_end'), 'timestamp_start': f.get('timestamp_start'),
                'timestamp_end': f.get('timestamp_end'),
            })
        return refs

    @staticmethod
    def _append_evidence_findings(evidence, key_findings: List[str], red_flags: List[str]) -> None:
        if evidence is None or (not evidence.facts and not evidence.contradictions):
            return
        if evidence.facts:
            key_findings.append(
                f"{evidence.fact_count} fact(s) from {evidence.document_count} pipeline document(s) "
                f"consumed with provenance")
        for c in evidence.contradictions[:10]:
            field_name = (c.get('metadata') or {}).get('label') or c.get('label') or 'field'
            red_flags.append(f"Cross-document contradiction on {field_name} (recorded by Document Intelligence)")
        if evidence.extraction_incomplete():
            red_flags.append("A claim document yielded no extractable text")

    def _shadow(self, features: Dict[str, Any], rule_score: float, claim_id: str) -> Dict[str, Any]:
        try:
            from services.model_shadow import shadow_score
            return shadow_score(self.SHADOW_MODEL_NAME, features, rule_score,
                                agent_id='claims_bot', entity_id=claim_id).as_log_fields()
        except Exception as exc:
            logger.warning("claims_bot model shadow skipped: %s", exc)
            return {'rule_score': round(float(rule_score), 4), 'model_score': None,
                    'model_version': 'rules-v1', 'divergence': None, 'drift_alert': False}

    def _record_decision(self, report: 'ClaimProbabilityReport', features: Dict[str, Any],
                         shadow: Dict[str, Any], customer: Dict[str, Any]) -> str:
        """Append the recommendation to the AI decision log; '' if unavailable."""
        try:
            from services.ai_decision_log import get_ai_decision_log
            try:
                from services.ai_threshold_config import segment_key
                segment = segment_key(dict(customer or {}))
            except Exception:
                segment = 'global'
            return get_ai_decision_log().record(
                decision_type='claims_bot_assessment',
                output={
                    'decision': report.recommendation.value,
                    'authenticity_probability': round(report.authenticity_probability, 4),
                    'risk_level': report.risk_level,
                    'report_id': report.id,
                    **shadow,
                },
                inputs={k: (round(v, 4) if isinstance(v, float) else v) for k, v in features.items()},
                entity_type='claim',
                entity_id=report.claim_id,
                model_version=shadow.get('model_version') or 'rules-v1',
                confidence=report.confidence_level,
                segment=segment,
            ) or ''
        except Exception as exc:
            logger.warning("claims_bot decision log unavailable for %s: %s", report.id, exc)
            return ''
    
    def _analyze_medical_consistency(self, claim: Dict, underwriting: Dict, declarations_complete: bool) -> float:
        """Analyze medical consistency with underwriting data"""
        score = 0.80  # Base score
        
        claim_type = (claim.get('type', '') or '').lower()
        
        # Check if claim type matches policy coverage
        uw_medical_conditions = underwriting.get('medical_conditions', [])
        uw_disability = underwriting.get('disability_percentage', 0)
        
        # Medical/disability claims need more scrutiny
        if 'disability' in claim_type or 'medical' in claim_type:
            if uw_medical_conditions:
                # Has declared conditions - check consistency
                score += 0.10
            elif declarations_complete and uw_disability == 0:
                # Only a recorded negative is comparable; unknown is not zero.
                score -= 0.15
        
        # Check BMI and health indicators
        uw_bmi = underwriting.get('bmi', 0)
        if uw_bmi and uw_bmi > 35:
            # High BMI - health claims more expected
            if 'health' in claim_type or 'medical' in claim_type:
                score += 0.05
        
        return max(0.0, min(1.0, score))
    
    def _analyze_timing_legitimacy(self, claim: Dict, policy: Dict,
                                    days_since_policy: Optional[int]) -> float:
        """Analyze timing legitimacy"""
        score = 0.85  # Base score
        if days_since_policy is None:
            return score
        
        # Very early claims are suspicious
        if days_since_policy < 30:
            score -= 0.30  # Very suspicious
        elif days_since_policy < 90:
            score -= 0.15  # Somewhat suspicious
        elif days_since_policy < 180:
            score -= 0.05  # Slightly suspicious
        
        # Claims around 7-8 years (contestability just passed for some conditions)
        years = days_since_policy / 365.25
        if 7 <= years <= 8:
            # This is the user's mentioned ~7.66 year suspicious window
            score -= 0.10
        
        # Very old policies have more legitimacy
        if years > 5:
            score += 0.05
        
        return max(0.0, min(1.0, score))
    
    def _recorded_coverage(self, policy: Dict) -> Optional[float]:
        """Coverage for an amount ratio.

        A policy that is not on this assessment is not the $500,000 stand-in.
        A policy that is on the assessment and omits coverage keeps that stand-in.
        """
        if not policy:
            return None
        try:
            return float(policy.get('coverage_amount', 0) or 500000)
        except (TypeError, ValueError):
            return None

    def _analyze_amount_reasonability(self, claim: Dict, policy: Dict) -> float:
        """Analyze claim amount reasonability"""
        score = 0.85  # Base score
        
        claimed_amount = float(claim.get('claimed_amount', 0) or 0)
        coverage_amount = self._recorded_coverage(policy)
        
        if coverage_amount and coverage_amount > 0:
            ratio = claimed_amount / coverage_amount
            
            if ratio >= 0.95:
                # Nearly full coverage claim - very suspicious
                score -= 0.25
            elif ratio >= 0.80:
                # High proportion - suspicious
                score -= 0.15
            elif ratio >= 0.50:
                # Moderate - slightly concerning
                score -= 0.05
            elif ratio < 0.10:
                # Small claim - more likely legitimate
                score += 0.05
        
        return max(0.0, min(1.0, score))
    
    def _analyze_customer_history(self, customer_id: str) -> float:
        """Analyze customer's claims history"""
        score = 0.90  # Base score
        if not customer_id:
            return score
        
        # Count past claims
        past_claims = [c for c in self._claims.values() 
                      if c.get('customer_id') == customer_id]
        
        claim_count = len(past_claims)
        
        if claim_count == 0:
            score += 0.05  # First claim - slightly positive
        elif claim_count <= 2:
            pass  # Normal
        elif claim_count <= 5:
            score -= 0.10  # Multiple claims
        else:
            score -= 0.20  # Excessive claims
        
        # Check for past rejections
        rejected = sum(1 for c in past_claims 
                      if (c.get('status', '') or '').lower() in ['rejected', 'denied'])
        if rejected > 0:
            score -= rejected * 0.08
        
        return max(0.0, min(1.0, score))
    
    def _analyze_underwriting_alignment(self, claim: Dict, underwriting: Dict) -> float:
        """Analyze alignment between claim and underwriting data"""
        score = 0.80  # Base score
        
        if not underwriting:
            return 0.50  # No UW data - neutral score
        
        # Check declared conditions vs claim
        declared_conditions = underwriting.get('medical_conditions', [])
        uw_disability = underwriting.get('disability_percentage', 0)
        uw_smoking = underwriting.get('smoking_status', '')
        
        claim_type = (claim.get('type', '') or '').lower()
        claim_desc = (claim.get('description', '') or '').lower()
        
        # If filing disability claim and declared disability at UW - good alignment
        if 'disability' in claim_type and uw_disability is not None and uw_disability > 0:
            score += 0.15
        
        # If medical claim mentions conditions declared at UW - good
        if any(name in claim_desc for name in declared_conditions):
            score += 0.10
        
        # Smoking-related claim from non-smoker - suspicious
        if 'lung' in claim_desc or 'respiratory' in claim_desc:
            if uw_smoking == 'never':
                score -= 0.10
        
        return max(0.0, min(1.0, score))
    
    # =========================================================================
    # Hidden Condition Detection
    # =========================================================================
    
    def _detect_hidden_conditions(self, claim: Dict, declared_names: List[str],
                                   policy_start: Optional[datetime]) -> List[HiddenCondition]:
        """
        Detect potentially hidden conditions by comparing claim data with UW data.
        
        This is the core of fraud detection - identifying if the customer hid
        significant medical conditions during the underwriting process.
        """
        hidden = []
        
        claim_desc = (claim.get('description', '') or '').lower()
        claim_type = (claim.get('type', '') or '').lower()
        
        # Check for undeclared conditions mentioned in claim
        suspicious_conditions = [
            ('heart', 'heart_disease', 'I25.9', 'Heart disease/cardiac condition'),
            ('cardiac', 'heart_disease', 'I25.9', 'Cardiac condition'),
            ('surgery', 'surgery_history', 'Z98.89', 'Prior surgery'),
            ('cancer', 'cancer', 'C80.1', 'Cancer/malignancy'),
            ('tumor', 'cancer', 'C80.1', 'Tumor/neoplasm'),
            ('diabetes', 'diabetes', 'E11.9', 'Diabetes mellitus'),
            ('stroke', 'stroke', 'I63.9', 'Stroke/CVA'),
            ('kidney', 'kidney_disease', 'N18.9', 'Kidney disease'),
            ('liver', 'liver_disease', 'K76.9', 'Liver disease'),
            ('lung', 'lung_disease', 'J98.4', 'Lung/respiratory disease'),
            ('copd', 'copd', 'J44.9', 'COPD'),
            ('transplant', 'transplant', 'Z94', 'Organ transplant'),
        ]
        
        for keyword, condition_type, icd, display_name in suspicious_conditions:
            if keyword in claim_desc:
                # Check if this was declared
                if not any(keyword in d for d in declared_names):
                    # Potentially hidden condition
                    
                    # Estimate concealment score based on severity
                    severity = self.HIGH_RISK_CONDITIONS.get(condition_type, {}).get('risk_factor', 0.5)
                    
                    # Check if within contestability period
                    causal_link = keyword in claim_type or 'medical' in claim_type
                    
                    hidden.append(HiddenCondition(
                        condition_name=display_name,
                        icd_code=icd,
                        evidence_source=f"Claim description mentions '{keyword}'",
                        detection_confidence=0.75,
                        estimated_onset_date=policy_start - timedelta(days=365) if policy_start else None,
                        was_before_policy=True,  # Assumed for this analysis
                        causal_link_to_claim=causal_link,
                        severity='high' if severity > 0.7 else 'moderate',
                        deliberate_concealment_score=severity * 0.8
                    ))
        
        # Special case: Heart surgery example from user
        if 'heart' in claim_desc and 'surgery' in claim_desc:
            if not any('heart' in d or 'cardiac' in d or 'surgery' in d for d in declared_names):
                hidden.append(HiddenCondition(
                    condition_name='Prior Heart Surgery (Undisclosed)',
                    icd_code='Z95.1',
                    evidence_source='Claim indicates heart surgery history not disclosed at underwriting',
                    detection_confidence=0.90,
                    estimated_onset_date=policy_start - timedelta(days=365) if policy_start else None,
                    was_before_policy=True,
                    causal_link_to_claim=True,
                    severity='critical',
                    deliberate_concealment_score=0.95
                ))
        
        return hidden
    
    # =========================================================================
    # Fraud Detection
    # =========================================================================
    
    def _detect_fraud_indicators(self, claim: Dict, customer: Dict, policy: Dict,
                                   underwriting: Dict, days_since_policy: Optional[int],
                                   hidden_conditions: List[HiddenCondition]) -> List[FraudIndicator]:
        """Detect fraud indicators based on multiple factors"""
        indicators = []
        
        claimed_amount = float(claim.get('claimed_amount', 0) or 0)
        coverage_amount = self._recorded_coverage(policy)
        years_since_policy = None if days_since_policy is None else days_since_policy / 365.25
        
        # 1. Timing-based fraud indicators. Unknown elapsed time is not day zero.
        if days_since_policy is not None and days_since_policy < 30:
            indicators.append(FraudIndicator(
                id=self._generate_id('FI'),
                indicator_type=FraudIndicatorType.TIMING_SUSPICIOUS,
                severity=0.8,
                evidence=[f"Claim filed only {days_since_policy} days after policy start"],
                explanation="Claims filed within 30 days of policy activation are statistically associated with fraud",
                recommendation="Require additional documentation and medical records",
                requires_investigation=True
            ))
        elif days_since_policy is not None and days_since_policy < 90:
            indicators.append(FraudIndicator(
                id=self._generate_id('FI'),
                indicator_type=FraudIndicatorType.TIMING_SUSPICIOUS,
                severity=0.5,
                evidence=[f"Claim filed {days_since_policy} days after policy start"],
                explanation="Early claims warrant additional scrutiny",
                recommendation="Request pre-policy medical records",
                requires_investigation=False
            ))
        
        # Special case: 7-8 year window (user mentioned ~7.66 years)
        if (years_since_policy is not None and coverage_amount and coverage_amount > 0
                and 7 <= years_since_policy <= 8 and claimed_amount >= coverage_amount * 0.8):
            indicators.append(FraudIndicator(
                id=self._generate_id('FI'),
                indicator_type=FraudIndicatorType.TIMING_SUSPICIOUS,
                severity=0.6,
                evidence=[
                    f"Claim filed {years_since_policy:.2f} years after policy start",
                    f"Claim amount (${claimed_amount:,.2f}) is {claimed_amount/coverage_amount*100:.1f}% of coverage"
                ],
                explanation="High-value claims filed after contestability period may indicate long-term fraud planning",
                recommendation="Request complete medical history and conduct thorough investigation",
                requires_investigation=True
            ))
        
        # 2. Amount-based fraud indicators
        if coverage_amount and coverage_amount > 0:
            ratio = claimed_amount / coverage_amount
            if ratio >= 0.95:
                indicators.append(FraudIndicator(
                    id=self._generate_id('FI'),
                    indicator_type=FraudIndicatorType.AMOUNT_SUSPICIOUS,
                    severity=0.75,
                    evidence=[f"Claim for ${claimed_amount:,.2f} is {ratio*100:.1f}% of total coverage"],
                    explanation="Near-maximum coverage claims are statistically associated with inflated or fraudulent claims",
                    recommendation="Require independent medical examination and itemized billing",
                    requires_investigation=True
                ))
        
        # 3. Hidden condition indicators
        for hc in hidden_conditions:
            if hc.deliberate_concealment_score > 0.7:
                indicators.append(FraudIndicator(
                    id=self._generate_id('FI'),
                    indicator_type=FraudIndicatorType.CONDITION_HIDDEN_AT_UW,
                    severity=hc.deliberate_concealment_score,
                    evidence=[
                        f"Condition '{hc.condition_name}' found in claim but not declared at underwriting",
                        hc.evidence_source
                    ],
                    explanation=f"Material misrepresentation during underwriting. {hc.condition_name} appears to have existed before policy inception.",
                    recommendation="Consider claim denial under contestability provisions" if hc.causal_link_to_claim else "Flag for medical review",
                    requires_investigation=True
                ))
        
        # 4. Excessive claim history
        customer_id = claim.get('customer_id')
        if not customer_id:
            return indicators
        past_claims = [c for c in self._claims.values()
                       if c.get('customer_id') == customer_id and c.get('id') != claim.get('id')]
        if len(past_claims) >= 5:
            indicators.append(FraudIndicator(
                id=self._generate_id('FI'),
                indicator_type=FraudIndicatorType.EXCESSIVE_CLAIM_HISTORY,
                severity=0.5,
                evidence=[f"Customer has filed {len(past_claims)} previous claims"],
                explanation="Excessive claim frequency may indicate systematic abuse",
                recommendation="Review all past claims for patterns",
                requires_investigation=False
            ))
        
        return indicators
    
    # =========================================================================
    # Decision Making
    # =========================================================================
    
    def _make_recommendation(self, authenticity: float, 
                              fraud_indicators: List[FraudIndicator],
                              hidden_conditions: List[HiddenCondition],
                              within_contestability: bool,
                              claim: Dict) -> Tuple[ClaimDecisionType, float, str]:
        """Make claim decision recommendation"""
        
        # Check for critical fraud indicators
        critical_indicators = [fi for fi in fraud_indicators if fi.severity > 0.8]
        investigation_required = any(fi.requires_investigation for fi in fraud_indicators)
        
        # Check for causally-linked hidden conditions
        causal_hidden = [hc for hc in hidden_conditions if hc.causal_link_to_claim]
        
        # Decision logic
        if authenticity >= 0.85 and not critical_indicators and not causal_hidden:
            return (
                ClaimDecisionType.APPROVE_FULL,
                0.90,
                f"High authenticity score ({authenticity:.1%}). No significant fraud indicators detected. Recommend full approval."
            )
        
        elif authenticity >= 0.70 and not critical_indicators:
            if hidden_conditions:
                return (
                    ClaimDecisionType.REFER_MEDICAL_REVIEW,
                    0.75,
                    f"Moderate authenticity ({authenticity:.1%}) with potential hidden conditions. Medical review recommended."
                )
            return (
                ClaimDecisionType.APPROVE_PARTIAL,
                0.80,
                f"Good authenticity score ({authenticity:.1%}). Minor concerns noted. Partial approval recommended."
            )
        
        elif causal_hidden and within_contestability:
            return (
                ClaimDecisionType.DENY_HIDDEN_CONDITION,
                0.85,
                f"Hidden pre-existing condition detected that is causally linked to claim. Policy is within contestability period. Denial recommended."
            )
        
        elif critical_indicators:
            if any(fi.indicator_type == FraudIndicatorType.DOCUMENT_TAMPERED for fi in critical_indicators):
                return (
                    ClaimDecisionType.DENY_FRAUD_SUSPECTED,
                    0.90,
                    "Document tampering detected. Strong evidence of fraud. Denial recommended with SIU referral."
                )
            return (
                ClaimDecisionType.REFER_INVESTIGATION,
                0.80,
                f"Critical fraud indicators detected. Special Investigation Unit review required."
            )
        
        elif investigation_required:
            return (
                ClaimDecisionType.REFER_INVESTIGATION,
                0.70,
                f"Multiple fraud indicators require investigation. Authenticity score: {authenticity:.1%}"
            )
        
        elif authenticity < 0.45:
            return (
                ClaimDecisionType.DENY_FRAUD_SUSPECTED,
                0.75,
                f"Low authenticity score ({authenticity:.1%}). Multiple red flags detected. Denial recommended."
            )
        
        else:
            return (
                ClaimDecisionType.PENDING_MORE_INFO,
                0.60,
                f"Insufficient confidence for decision. Additional documentation required. Current authenticity: {authenticity:.1%}"
            )
    
    def _generate_ai_summary(self, claim: Dict, authenticity: float,
                              fraud_indicators: List[FraudIndicator],
                              hidden_conditions: List[HiddenCondition],
                              risk_level: str, declarations_complete: bool) -> Tuple[str, List[str], List[str], List[str]]:
        """Generate AI analysis summary"""
        
        claim_type = claim.get('type', 'General')
        claimed_amount = float(claim.get('claimed_amount', 0) or 0)
        
        # Key findings
        findings = []
        findings.append(f"Claim type: {claim_type}, Amount: ${claimed_amount:,.2f}")
        findings.append(f"Overall authenticity probability: {authenticity:.1%}")
        findings.append(f"Risk level assessment: {risk_level.upper()}")
        if fraud_indicators:
            findings.append(f"{len(fraud_indicators)} fraud indicator(s) detected")
        if hidden_conditions:
            findings.append(f"{len(hidden_conditions)} potential hidden condition(s) identified")
        elif not declarations_complete:
            findings.append("Hidden conditions not assessed: no complete, linked underwriting declaration.")
        
        # Red flags
        red_flags = []
        for fi in fraud_indicators:
            if fi.severity > 0.5:
                red_flags.append(f"⚠️ {fi.explanation[:100]}...")
        for hc in hidden_conditions:
            if hc.deliberate_concealment_score > 0.6:
                red_flags.append(f"🔴 Undisclosed: {hc.condition_name}")
        
        # Green flags
        green_flags = []
        if authenticity > 0.7:
            green_flags.append("✅ High document authenticity score")
        if not fraud_indicators:
            green_flags.append("✅ No fraud indicators detected")
        if declarations_complete and not hidden_conditions:
            green_flags.append("✅ No hidden conditions detected")
        if claim.get('files_count', 0) > 0:
            green_flags.append("✅ Supporting documentation provided")
        
        # Summary. Missing declarations qualify the headline; they do not
        # replace the authenticity band already established by the score.
        if authenticity >= 0.85:
            summary = f"This {claim_type} claim appears to be LEGITIMATE with high confidence. The customer's documentation is consistent with their underwriting profile and no significant red flags were identified."
        elif authenticity >= 0.65:
            summary = f"This {claim_type} claim has MODERATE legitimacy indicators. Some concerns were noted that warrant additional review, but no definitive fraud signals detected."
        elif authenticity >= 0.45:
            summary = f"This {claim_type} claim has ELEVATED RISK indicators. Multiple concerns were identified that require careful investigation before any approval."
        else:
            summary = f"This {claim_type} claim has HIGH FRAUD PROBABILITY. Significant red flags detected including potential hidden pre-existing conditions and/or suspicious timing patterns."
        if not declarations_complete:
            summary += " The available underwriting evidence does not establish whether conditions were disclosed."
        
        return summary, findings, red_flags, green_flags
    
    # =========================================================================
    # Public API Methods
    # =========================================================================
    
    def get_report(self, report_id: str) -> Optional[ClaimProbabilityReport]:
        """Get a report by ID"""
        return self.reports.get(report_id)
    
    def get_report_by_claim(self, claim_id: str) -> Optional[ClaimProbabilityReport]:
        """Get the latest report for a claim"""
        for report in sorted(self.reports.values(), 
                            key=lambda r: r.assessment_date, reverse=True):
            if report.claim_id == claim_id:
                return report
        return None
    
    def get_all_reports(self) -> List[Dict]:
        """Get all reports as dictionaries"""
        return [r.to_dict() for r in self.reports.values()]

    def list_reports(self, claim_id: Optional[str] = None) -> List[Dict]:
        """List stored reports (optionally filtered by claim), newest first."""
        reports = sorted(
            self.reports.values(), key=lambda r: r.assessment_date, reverse=True
        )
        if claim_id:
            reports = [r for r in reports if r.claim_id == claim_id]
        return [r.to_dict() for r in reports]


# ============================================================================
# Factory
# ============================================================================

_bot_instance: Optional[ClaimsBotService] = None


# =============================================================================
# Threshold calibration against reviewer decisions (read-only)
# =============================================================================

# Live authenticity cut-offs used by ClaimsBotService._make_recommendation.
LIVE_AUTHENTICITY_THRESHOLDS = {'approve_full': 0.85, 'approve_partial': 0.70, 'deny': 0.45}
# Minimum labelled decisions (reviewer approved or rejected a claim that has
# an authenticity score on record) before any alternative is proposed.
CALIBRATION_MIN_LABELLED = 30

_APPROVING_DECISIONS = {'approved', 'auto_approved', 'paid'}
_REJECTING_DECISIONS = {'rejected', 'denied'}


def _authenticity_only_recommendation(authenticity: float, approve_full: float,
                                      approve_partial: float, deny: float) -> str:
    """The authenticity-only spine of ``_make_recommendation``.

    Fraud indicators and hidden conditions are not on the assessment record,
    so the sweep can only move the three authenticity cut-offs; the recorded
    recommendation (which did see them) is reported separately.
    """
    if authenticity >= approve_full:
        return 'approve'
    if authenticity >= approve_partial:
        return 'approve'  # approve_partial / refer_medical_review share this band
    if authenticity < deny:
        return 'deny'
    return 'pending'


def calibrate_claims_thresholds(assessment_records: List[Dict[str, Any]],
                                min_labelled: int = CALIBRATION_MIN_LABELLED) -> Dict[str, Any]:
    """Test the claims-bot authenticity cut-offs against reviewer decisions.

    Input: assessment records of type ``claims_fraud`` (see
    ``services/assessment_record_service.py``) carrying
    ``details.authenticity_probability`` and the human ``decision`` attached
    at approval/rejection time. Referred decisions are counted but carry no
    approve/deny label.

    For the live thresholds and a coarse grid of alternatives the report gives
    the agreement of the authenticity-only recommendation with the reviewer's
    final decision, plus the two costly disagreements: recommended approve but
    reviewer rejected (leakage), recommended deny but reviewer approved
    (false denial). Below ``min_labelled`` labelled decisions the report is
    ``insufficient_data`` and proposes nothing. Read-only: the live cut-offs
    are constants in ``_make_recommendation`` and are never changed here.
    """
    labelled: List[Tuple[float, str]] = []
    referred = 0
    without_score = 0
    recorded_aligned = 0
    recorded_labelled = 0
    for rec in assessment_records or []:
        if not isinstance(rec, dict) or str(rec.get('assessment_type') or '') != 'claims_fraud':
            continue
        decision = str(rec.get('decision') or '').strip().lower()
        if not decision:
            continue
        details = rec.get('details') or {}
        try:
            auth = float(details.get('authenticity_probability'))
        except (TypeError, ValueError):
            without_score += 1
            continue
        if rec.get('decision_aligned') is not None:
            recorded_labelled += 1
            if rec.get('decision_aligned') is True:
                recorded_aligned += 1
        if decision in _APPROVING_DECISIONS:
            labelled.append((auth, 'approve'))
        elif decision in _REJECTING_DECISIONS:
            labelled.append((auth, 'deny'))
        else:
            referred += 1

    n = len(labelled)

    # The confusion tally is the shared evaluation primitive (A6); this
    # function keeps its bespoke report shape and thresholds on top of it.
    from services import agent_eval
    samples = [agent_eval.LabelledSample(score=auth,
                                         label=agent_eval.APPROVE if label == 'approve' else agent_eval.REJECT)
               for auth, label in labelled]

    def _claims_scorer(score: float, thresholds: Dict[str, float]) -> str:
        rec = _authenticity_only_recommendation(
            score, thresholds['approve_full'], thresholds['approve_partial'], thresholds['deny'])
        return {'approve': agent_eval.APPROVE, 'deny': agent_eval.REJECT}.get(rec, agent_eval.REVIEW)

    def _score(approve_full: float, approve_partial: float, deny: float) -> Dict[str, Any]:
        table = agent_eval.confusion_counts(
            samples, _claims_scorer,
            {'approve_full': approve_full, 'approve_partial': approve_partial, 'deny': deny})
        pending = sum(table[agent_eval.REVIEW].values())
        agree = table[agent_eval.APPROVE][agent_eval.APPROVE] + table[agent_eval.REJECT][agent_eval.REJECT]
        leak = table[agent_eval.APPROVE][agent_eval.REJECT]
        false_denial = table[agent_eval.REJECT][agent_eval.APPROVE]
        decided = n - pending
        return {
            'approve_full': approve_full, 'approve_partial': approve_partial, 'deny': deny,
            'agreement_rate': round(agree / decided, 4) if decided else None,
            'recommended_approve_reviewer_rejected': leak,
            'recommended_deny_reviewer_approved': false_denial,
            'pending_share': round(pending / n, 4) if n else None,
            'disagreement_cost': leak + false_denial,
        }

    live = LIVE_AUTHENTICITY_THRESHOLDS
    report: Dict[str, Any] = {
        'read_only': True,
        'source': 'assessment_records[claims_fraud] with reviewer decisions',
        'labelled_decisions': n,
        'referred_decisions_unlabelled': referred,
        'decisions_without_authenticity_score': without_score,
        'min_labelled': int(min_labelled),
        'insufficient_data': n < int(min_labelled),
        'live_thresholds': dict(live),
        'recorded_recommendation_agreement_rate': (
            round(recorded_aligned / recorded_labelled, 4) if recorded_labelled else None),
        'basis': ('authenticity-only spine of _make_recommendation swept over a coarse grid; fraud indicators '
                  'and hidden conditions are not on the record, so the sweep is a lower bound on the live logic'),
        'adjust_via': ('constants in services/claims_bot_service.py:_make_recommendation; not exposed via API '
                       '(change in code, with this report as evidence)'),
    }
    if n == 0:
        report['live_performance'] = None
        return report

    report['live_performance'] = _score(live['approve_full'], live['approve_partial'], live['deny'])
    if report['insufficient_data']:
        return report

    grid = []
    for af in (0.75, 0.80, 0.85, 0.90, 0.95):
        for ap in (0.60, 0.65, 0.70, 0.75, 0.80):
            if ap >= af:
                continue
            for dn in (0.35, 0.40, 0.45, 0.50, 0.55):
                if dn >= ap:
                    continue
                grid.append(_score(af, ap, dn))
    # Fewest costly disagreements first; ties broken by leaving fewer claims pending,
    # then by staying closest to the live cut-offs (conservative).
    def _distance(row: Dict[str, Any]) -> float:
        return abs(row['approve_full'] - live['approve_full']) + abs(row['approve_partial'] - live['approve_partial']) \
            + abs(row['deny'] - live['deny'])
    best = min(grid, key=lambda r: (r['disagreement_cost'], r['pending_share'] or 0.0, _distance(r)))
    report['sweep_size'] = len(grid)
    report['best_grid_point'] = best
    live_perf = report['live_performance']
    if best['disagreement_cost'] < live_perf['disagreement_cost']:
        report['proposed_thresholds'] = {k: best[k] for k in ('approve_full', 'approve_partial', 'deny')}
        report['proposal_basis'] = (
            f"reduces costly disagreements with reviewers from {live_perf['disagreement_cost']} to "
            f"{best['disagreement_cost']} on {n} labelled decisions; recommend-only")
    else:
        report['proposed_thresholds'] = None
        report['proposal_basis'] = 'live thresholds are already the fewest-disagreement grid point'
    return report


def get_claims_bot_service(customers: Dict = None,
                           policies: Dict = None,
                           claims: Dict = None,
                           underwriting: Dict = None,
                           audit_service = None) -> ClaimsBotService:
    """Get or create claims bot service instance"""
    global _bot_instance
    if _bot_instance is None:
        _bot_instance = ClaimsBotService(
            customers=customers,
            policies=policies,
            claims=claims,
            underwriting=underwriting,
            audit_service=audit_service
        )
    return _bot_instance


def init_claims_bot_service(customers: Dict,
                            policies: Dict,
                            claims: Dict,
                            underwriting: Dict,
                            audit_service = None) -> ClaimsBotService:
    """Initialize claims bot service with dependencies.

    Reuses the process singleton when it already exists so approve/pay
    snapshots and explicit probability-report requests share one durable
    report store instead of minting a new ``CLM-BOT-*`` id on every call
    (observed as repeated ``[CLAIMS-BOT] Initialized`` lines in deploy logs).
    """
    global _bot_instance
    if _bot_instance is None:
        _bot_instance = ClaimsBotService(
            customers=customers,
            policies=policies,
            claims=claims,
            underwriting=underwriting,
            audit_service=audit_service
        )
        return _bot_instance
    _bot_instance._customers = customers
    _bot_instance._policies = policies
    _bot_instance._claims = claims
    _bot_instance._underwriting = underwriting
    if audit_service is not None:
        _bot_instance._audit = audit_service
    return _bot_instance


# ---------------------------------------------------------------------------
# Agent runtime registration (discovery + health only; no behaviour change).
# See docs/agent_operations_optimization_design.md §A1.
# ---------------------------------------------------------------------------
def _claims_bot_health() -> Dict[str, Any]:
    """Read-only probe: never instantiates the service."""
    instance = _bot_instance
    if instance is None:
        return {'status': 'ok', 'initialized': False, 'reports_retained': 0}
    reports = getattr(instance, 'reports', {})
    # Probe the cache, not the table: a health check must not issue queries.
    store = reports.snapshot() if hasattr(reports, 'snapshot') else None
    return {
        'status': 'ok',
        'initialized': True,
        'reports_retained': store['cached'] if store else len(reports or {}),
        'retention_cap': ClaimsBotService.MAX_RETAINED_REPORTS,
        'durable': bool(store and store['durable']),
        'store': store,
        'version': getattr(instance, 'version', None),
    }


try:
    from services.agent_runtime import AgentDescriptor as _AgentDescriptor, register as _register_agent
    _register_agent(_AgentDescriptor(
        id='claims_bot',
        name='Claims Probability Bot',
        version='1.0.0',
        module=__name__,
        description=(
            'Generates a fraud/authenticity probability report for a claim by '
            'cross-referencing documents, medical consistency, timing, amount, '
            'customer history, and underwriting alignment.'
        ),
        entry_url='/claims-adjuster-dashboard.html',
        api={'method': 'POST', 'path': '/api/claims/probability-report'},
        roles=('admin', 'claims_adjuster', 'underwriter'),
        deterministic=True,
        sample_prompts=(
            'Generate a probability report for claim CLM-12345',
            'Is there fraud risk on this claim?',
        ),
    ), health_fn=_claims_bot_health)
except Exception as _reg_exc:  # pragma: no cover - registration must never break the agent
    logger.warning("claims bot agent registration skipped: %s", _reg_exc)


__all__ = [
    'ClaimsBotService',
    'get_claims_bot_service',
    'init_claims_bot_service',
    'calibrate_claims_thresholds',
    'LIVE_AUTHENTICITY_THRESHOLDS',
    'CALIBRATION_MIN_LABELLED',
    'ClaimMetadataType',
    'FraudIndicatorType',
    'ClaimDecisionType',
    'HiddenCondition',
    'FraudIndicator',
    'ClaimProbabilityReport'
]
