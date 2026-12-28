"""
Elevare Strict Pydantic v2 Tool Contracts
=========================================
Single source of truth for:
- Constrained JSON Schema decoding (Sprint 2 local Ollama/MLX gateway & SLM fine-tuning)
- Durable execution & idempotency receipts (Sprint 3 AsyncPostgresSaver)
- Policy-as-Code & Tier-2 HITL gating (Sprint 5)
- Remote Stateless Streamable HTTP MCP discovery (Sprint 6)
"""

from contracts.tools import (
    TOOL_REGISTRY,
    ChunkCitation,
    CofounderCandidateSummary,
    FindCofoundersInput,
    FindCofoundersOutput,
    FundingOptionsInput,
    FundingOptionsOutput,
    KnowledgeQueryInput,
    KnowledgeQueryOutput,
    LegalComplianceInput,
    LegalComplianceOutput,
    MarketProfileInput,
    MarketProfileOutput,
    ScoreDimensionsInput,
    ScoreDimensionsOutput,
    SendConnectionEmailInput,
    SendConnectionEmailOutput,
    TeamNotificationInput,
    TeamNotificationOutput,
    ToolAnnotations,
    ToolCallContext,
    ToolErrorCode,
    ToolResult,
    ToolRiskTier,
    ToolSpec,
    ValidateIdeaInput,
    ValidateIdeaOutput,
    export_all_tool_schemas,
    export_openai_tools,
    export_tool_schema,
    get_tool_spec,
)

__all__ = [
    "ToolRiskTier",
    "ToolErrorCode",
    "ToolAnnotations",
    "ToolCallContext",
    "ToolResult",
    "ToolSpec",
    "TOOL_REGISTRY",
    "get_tool_spec",
    "export_tool_schema",
    "export_all_tool_schemas",
    "export_openai_tools",
    "ChunkCitation",
    "CofounderCandidateSummary",
    "ValidateIdeaInput",
    "ValidateIdeaOutput",
    "ScoreDimensionsInput",
    "ScoreDimensionsOutput",
    "FindCofoundersInput",
    "FindCofoundersOutput",
    "MarketProfileInput",
    "MarketProfileOutput",
    "KnowledgeQueryInput",
    "KnowledgeQueryOutput",
    "FundingOptionsInput",
    "FundingOptionsOutput",
    "LegalComplianceInput",
    "LegalComplianceOutput",
    "TeamNotificationInput",
    "TeamNotificationOutput",
    "SendConnectionEmailInput",
    "SendConnectionEmailOutput",
]
