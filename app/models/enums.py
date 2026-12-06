from enum import StrEnum


class CauseCategory(StrEnum):
    MANUFACTURING_DEFECT = "MANUFACTURING_DEFECT"
    PREMATURE_WEAR = "PREMATURE_WEAR"
    ELECTRICAL_FAULT = "ELECTRICAL_FAULT"
    ACCIDENT_DAMAGE = "ACCIDENT_DAMAGE"
    MISUSE = "MISUSE"
    OTHER = "OTHER"


class RepairAction(StrEnum):
    REPLACED = "REPLACED"
    REPAIRED = "REPAIRED"


class ClaimStatus(StrEnum):
    PENDING_REVIEW = "PENDING_REVIEW"  # held for manager review (exception raised)
    FILED = "FILED"  # accepted and filed
    REJECTED = "REJECTED"  # rejected by manager
    VOIDED = "VOIDED"  # withdrawn (undo) by the mechanic or a manager


class ClaimStage(StrEnum):
    """Where the claim is in the dealer -> manufacturer -> supplier chain."""

    AWAITING_DEALER = "AWAITING_DEALER"  # mechanic report in; the showroom decides
    INFO_FROM_MECHANIC = "INFO_FROM_MECHANIC"  # showroom asked the mechanic for more information
    WITH_MANUFACTURER = "WITH_MANUFACTURER"  # showroom submitted it for reimbursement
    INFO_FROM_DEALER = "INFO_FROM_DEALER"  # manufacturer asked the showroom for more information
    REIMBURSED = "REIMBURSED"  # manufacturer paid the dealer; supplier recovery can start
    CUSTOMER_PAY = "CUSTOMER_PAY"  # not covered by warranty: paid repair, not submitted
    REJECTED = "REJECTED"  # manufacturer rejected it
    VOIDED = "VOIDED"


class Verdict(StrEnum):
    WARRANTY = "WARRANTY"  # covered: free for the customer, eligible to submit to the manufacturer
    CUSTOMER_PAY = "CUSTOMER_PAY"  # not covered: the customer pays
    NEED_INFO = "NEED_INFO"  # the report is not clear enough to decide


class JobCardStatus(StrEnum):
    OPEN = "OPEN"  # opened at the showroom, waiting for the mechanic
    DIAGNOSED = "DIAGNOSED"  # mechanic filed the warranty claim
    CLOSED = "CLOSED"


class Role(StrEnum):
    SHOWROOM = "showroom"
    MECHANIC = "mechanic"
    MANUFACTURER = "manufacturer"


class ExceptionReason(StrEnum):
    OUT_OF_WARRANTY_PERIOD = "OUT_OF_WARRANTY_PERIOD"
    OUT_OF_WARRANTY_MILEAGE = "OUT_OF_WARRANTY_MILEAGE"
    PART_NOT_COVERED = "PART_NOT_COVERED"
    NO_WARRANTY_POLICY = "NO_WARRANTY_POLICY"
    DUPLICATE_CLAIM = "DUPLICATE_CLAIM"
    ACCIDENT_OR_MISUSE = "ACCIDENT_OR_MISUSE"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    HIGH_VALUE = "HIGH_VALUE"
    ODOMETER_INCONSISTENT = "ODOMETER_INCONSISTENT"


class RecoveryStatus(StrEnum):
    PENDING_APPROVAL = "PENDING_APPROVAL"
    SUBMITTED_TO_SUPPLIER = "SUBMITTED_TO_SUPPLIER"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"  # claim voided before the recovery went to the supplier
    RECOVERED = "RECOVERED"  # supplier has paid
    DISPUTED = "DISPUTED"  # supplier disputes the recovery; the manufacturer follows up


class ApprovalType(StrEnum):
    CLAIM_EXCEPTION_REVIEW = "CLAIM_EXCEPTION_REVIEW"
    SUPPLIER_RECOVERY_APPROVAL = "SUPPLIER_RECOVERY_APPROVAL"


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class ApprovalDecision(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"


class VoiceSessionStatus(StrEnum):
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    ABANDONED = "ABANDONED"
    FAILED = "FAILED"


class EventActor(StrEnum):
    MECHANIC = "MECHANIC"
    AGENT = "AGENT"
    SYSTEM = "SYSTEM"
    MANAGER = "MANAGER"
    SHOWROOM = "SHOWROOM"
    MANUFACTURER = "MANUFACTURER"


class EventType(StrEnum):
    SESSION_STARTED = "SESSION_STARTED"
    SESSION_ENDED = "SESSION_ENDED"
    MECHANIC_UTTERANCE = "MECHANIC_UTTERANCE"
    AGENT_UTTERANCE = "AGENT_UTTERANCE"
    TURN_COMPLETED = "TURN_COMPLETED"
    TOOL_INVOKED = "TOOL_INVOKED"
    FIELD_CAPTURED = "FIELD_CAPTURED"
    FIELD_CORRECTED = "FIELD_CORRECTED"
    CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
    READBACK_PREPARED = "READBACK_PREPARED"
    MECHANIC_CONFIRMED = "MECHANIC_CONFIRMED"
    DRAFT_RESET = "DRAFT_RESET"
    SUBMISSION_BLOCKED = "SUBMISSION_BLOCKED"
    CLAIM_FILED = "CLAIM_FILED"
    CLAIM_ESCALATED = "CLAIM_ESCALATED"
    RECOVERY_INITIATED = "RECOVERY_INITIATED"
    MANAGER_DECISION = "MANAGER_DECISION"
    MECHANIC_NOTIFIED = "MECHANIC_NOTIFIED"
    RECOVERY_SUBMITTED = "RECOVERY_SUBMITTED"
    CLAIM_VOID_REQUESTED = "CLAIM_VOID_REQUESTED"
    CLAIM_VOIDED = "CLAIM_VOIDED"
    RECOVERY_AGENT_STARTED = "RECOVERY_AGENT_STARTED"
    RECOVERY_STAGE = "RECOVERY_STAGE"
    RECOVERY_DECIDED = "RECOVERY_DECIDED"
    RECOVERY_REVIEWED = "RECOVERY_REVIEWED"
    SALE_RECORDED = "SALE_RECORDED"
    JOB_CARD_OPENED = "JOB_CARD_OPENED"
    DEALER_DECISION = "DEALER_DECISION"
    MANUFACTURER_DECISION = "MANUFACTURER_DECISION"
    INFO_REQUESTED = "INFO_REQUESTED"
    INFO_PROVIDED = "INFO_PROVIDED"
    ERROR = "ERROR"
