"""Task 7 support-ticket understanding pipeline."""

from .cleaning import build_ticket_segments, parse_ticket_messages
from .extractors import ClaimExtractor, ExtractionOutcome, LLMClaimExtractor
from .failures import FailureFinding, detect_claim_failures
from .gateway import (
    GatewayClient,
    GatewayError,
    GatewayHTTPError,
    GatewayInvalidResponse,
    GatewayResponse,
    GatewayTerminated,
    GatewayTimeout,
    HTTPGatewayClient,
)
from .models import (
    CLEANING_VERSION,
    EXTRACTION_PROMPT_VERSION,
    EXTRACTION_VERSION,
    FAILURE_CODES,
    NORMALISATION_POLICY_VERSION,
    SUPPORT_PROMPT_VERSION,
    AccountingSettings,
    ExtractedClaim,
    RelevanceResult,
    SourceMessage,
    SupportResult,
    TicketSegment,
    VerifiedSpan,
)
from .normalisation import find_exact_normalised, normalise_text
from .pipeline import PipelineResult, UnderstandingPipeline
from .pricing import (
    DEFAULT_TOKENIZER_UPLIFT,
    MODEL_PRICES,
    estimate_cost_usd,
    estimate_extraction_cost_per_1000,
)
from .prompts import (
    build_extraction_messages,
    build_relevance_messages,
    build_support_messages,
    parse_extracted_claim,
    parse_relevance_result,
    parse_support_result,
    validate_claim_contract,
)
from .relevance import RelevanceFilter, evaluate_relevance, rule_relevance
from .support import SupportChecker, deterministic_signal

__all__ = [
    "AccountingSettings",
    "CLEANING_VERSION",
    "ClaimExtractor",
    "DEFAULT_TOKENIZER_UPLIFT",
    "EXTRACTION_PROMPT_VERSION",
    "EXTRACTION_VERSION",
    "ExtractedClaim",
    "ExtractionOutcome",
    "FAILURE_CODES",
    "FailureFinding",
    "GatewayClient",
    "GatewayError",
    "GatewayHTTPError",
    "GatewayInvalidResponse",
    "GatewayResponse",
    "GatewayTerminated",
    "GatewayTimeout",
    "HTTPGatewayClient",
    "LLMClaimExtractor",
    "MODEL_PRICES",
    "NORMALISATION_POLICY_VERSION",
    "PipelineResult",
    "RelevanceFilter",
    "RelevanceResult",
    "SUPPORT_PROMPT_VERSION",
    "SourceMessage",
    "SupportChecker",
    "SupportResult",
    "TicketSegment",
    "UnderstandingPipeline",
    "VerifiedSpan",
    "build_extraction_messages",
    "build_relevance_messages",
    "build_support_messages",
    "build_ticket_segments",
    "detect_claim_failures",
    "deterministic_signal",
    "estimate_cost_usd",
    "estimate_extraction_cost_per_1000",
    "evaluate_relevance",
    "find_exact_normalised",
    "normalise_text",
    "parse_extracted_claim",
    "parse_relevance_result",
    "parse_support_result",
    "parse_ticket_messages",
    "rule_relevance",
    "validate_claim_contract",
]
