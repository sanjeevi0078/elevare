"""
Autonomous Agent API (JWT-Authenticated & Tenant-Scoped)
Exposes the multi-agent workflow via FastAPI with SSE streaming support.
"""

from __future__ import annotations

import json
import logging
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sse_starlette.sse import EventSourceResponse

from exceptions import BusinessLogicError, ElevareException, ExternalServiceError
from logger import logger
from security import Principal, get_current_principal, scope_room_to_tenant
from services.agent_workflow import app as workflow_app

# Tenant-scoped in-memory buffer for Sprint 1 (migrated to PostgreSQL in Sprint 3)
CONVERSATIONS: dict[str, dict] = {}

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["Autonomous Agent"])


# ============================================================================
# REQUEST/RESPONSE MODELS
# ============================================================================

class AgentInvokeRequest(BaseModel):
    """Request model for invoking the autonomous agent workflow."""

    raw_idea: str = Field(
        ...,
        description="The raw, natural language description of the startup idea",
        min_length=10,
        max_length=5000,
        examples=["A mobile app that helps freelancers track time and generate invoices"],
    )
    conversation_id: str = Field(
        default="default",
        min_length=1,
        max_length=128,
        description="Unique ID for the user's conversation session",
    )
    team_id: str = Field(
        default="default",
        min_length=1,
        max_length=128,
        description="Team identifier for real-time collaboration and notifications",
    )
    stream: bool = Field(
        default=True,
        description="Whether to stream results in real-time via SSE",
    )

    model_config = ConfigDict(extra="forbid")


class AgentStatusResponse(BaseModel):
    """Response model for agent status."""

    status: str
    available_agents: list[str]
    version: str


def _scoped_conversation_key(tenant_id: str, conversation_id: str) -> str:
    return f"{tenant_id}:{conversation_id}"


def _build_initial_state(
    raw_idea: str,
    *,
    tenant_id: str,
    actor_id: int,
    scoped_team_id: str,
) -> dict:
    return {
        "raw_idea": raw_idea,
        "tenant_id": tenant_id,
        "actor_id": actor_id,
        "team_id": scoped_team_id,
        "messages": [],
        "validation_profile": {},
        "dimensions": {},
        "dimension_explanations": {},
        "domain": [],
        "domain_confidence": 0.0,
        "overall_score": 0.0,
        "cofounder_matches": [],
        "market_insights": {},
        "funding_report": "",
        "legal_report": "",
        "final_report": "",
        "next_action": "start",
    }


# ============================================================================
# ENDPOINTS
# ============================================================================

@router.get("/status", response_model=AgentStatusResponse)
async def get_agent_status(
    _principal: Principal = Depends(get_current_principal),
):
    """Get the status and capabilities of the autonomous agent system."""
    return AgentStatusResponse(
        status="active",
        available_agents=[
            "idea_validation_agent",
            "dimensional_analysis_agent",
            "team_building_agent",
            "funding_analysis_agent",
            "legal_compliance_agent",
            "recommendation_agent",
        ],
        version="2.1.0-sprint1",
    )


@router.post("/invoke")
async def invoke_agent_workflow(
    request: AgentInvokeRequest,
    principal: Principal = Depends(get_current_principal),
):
    """Invoke the tenant-scoped autonomous agent workflow."""
    try:
        if not request.raw_idea or len(request.raw_idea.strip()) < 10:
            raise HTTPException(
                status_code=400,
                detail="Idea description must be at least 10 characters",
            )

        scoped_team = scope_room_to_tenant(principal.tenant_id, request.team_id)
        scoped_conv = _scoped_conversation_key(principal.tenant_id, request.conversation_id)

        initial_state = _build_initial_state(
            request.raw_idea,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            scoped_team_id=scoped_team,
        )

        config = {"configurable": {"thread_id": scoped_conv}}

        if request.stream:
            return EventSourceResponse(
                stream_workflow_events(initial_state, config),
                media_type="text/event-stream",
            )

        final_state = await execute_workflow(initial_state, config)

        msgs = []
        for m in final_state.get("messages", []):
            try:
                role = getattr(m, "type", None) or (
                    "ai" if m.__class__.__name__.startswith("AI") else "user"
                )
                content = getattr(m, "content", "")
                msgs.append({"role": role, "content": content})
            except Exception:
                pass
        CONVERSATIONS[scoped_conv] = {
            "tenant_id": principal.tenant_id,
            "user_id": principal.user_id,
            "messages": msgs,
        }

        return {
            "status": "completed",
            "conversation_id": request.conversation_id,
            "tenant_id": principal.tenant_id,
            "final_report": final_state.get("final_report", ""),
            "validation_profile": final_state.get("validation_profile", {}),
            "dimensions": final_state.get("dimensions", {}),
            "dimension_explanations": final_state.get("dimension_explanations", {}),
            "domain": final_state.get("domain", []),
            "domain_confidence": final_state.get("domain_confidence", 0.0),
            "overall_score": final_state.get("overall_score", 0.0),
            "cofounder_matches": final_state.get("cofounder_matches", []),
            "funding_report": final_state.get("funding_report", ""),
            "legal_report": final_state.get("legal_report", ""),
        }

    except (ElevareException, HTTPException):
        raise
    except Exception as e:
        logger.exception("Error invoking agent workflow")
        raise HTTPException(status_code=500, detail=f"Workflow execution failed: {str(e)}")


@router.get("/invoke/stream")
async def invoke_agent_workflow_stream(
    raw_idea: str,
    conversation_id: str = "default",
    team_id: str = "default",
    principal: Principal = Depends(get_current_principal),
):
    """Browser-friendly SSE endpoint for EventSource (JWT-authenticated)."""
    try:
        if not raw_idea or len(raw_idea.strip()) < 10:
            raise BusinessLogicError(message="Idea description must be at least 10 characters")

        scoped_team = scope_room_to_tenant(principal.tenant_id, team_id)
        scoped_conv = _scoped_conversation_key(principal.tenant_id, conversation_id)

        initial_state = _build_initial_state(
            raw_idea,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            scoped_team_id=scoped_team,
        )
        config = {"configurable": {"thread_id": scoped_conv}}

        return EventSourceResponse(
            stream_workflow_events(initial_state, config),
            media_type="text/event-stream",
        )
    except (ElevareException, HTTPException):
        raise
    except Exception as e:
        logger.error(f"Error invoking agent workflow (GET stream): {e}", exc_info=True)
        raise ExternalServiceError(
            service_name="Agent Workflow",
            message="Workflow execution failed",
            original_error=e,
        )


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

async def stream_workflow_events(
    initial_state: dict, config: dict
) -> AsyncGenerator[dict, None]:
    """Stream workflow execution events in real-time."""
    try:
        yield {
            "event": "workflow_started",
            "data": json.dumps(
                {
                    "status": "started",
                    "conversation_id": config["configurable"]["thread_id"],
                    "idea": initial_state["raw_idea"][:100] + "...",
                }
            ),
        }

        async for event in workflow_app.astream_events(
            initial_state, config=config, version="v1"
        ):
            event_type = event.get("event", "unknown")
            event_data = event.get("data", {})

            if event_type in [
                "on_chain_start",
                "on_chain_end",
                "on_tool_start",
                "on_tool_end",
            ]:
                yield {
                    "event": event_type,
                    "data": json.dumps(
                        {
                            "type": event_type,
                            "name": event.get("name", ""),
                            "data": str(event_data)[:500],
                        }
                    ),
                }

        yield {
            "event": "workflow_completed",
            "data": json.dumps({"status": "completed"}),
        }

    except Exception as e:
        logger.exception("Error streaming workflow events")
        yield {"event": "error", "data": json.dumps({"error": str(e)})}


async def execute_workflow(initial_state: dict, config: dict) -> dict:
    """Execute the workflow without streaming and return the final state."""
    return await workflow_app.ainvoke(initial_state, config=config)


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """Return conversation history strictly inside the caller's tenant namespace."""
    scoped_conv = _scoped_conversation_key(principal.tenant_id, conversation_id)
    payload = CONVERSATIONS.get(scoped_conv)
    if not payload:
        return {"messages": []}
    return {"messages": payload.get("messages", [])}


@router.post("/invoke-simple")
async def invoke_simple(
    request: AgentInvokeRequest,
    principal: Principal = Depends(get_current_principal),
):
    """Simplified endpoint returning just the final report (fixes missing `config` arg bug)."""
    try:
        scoped_team = scope_room_to_tenant(principal.tenant_id, request.team_id)
        scoped_conv = _scoped_conversation_key(principal.tenant_id, request.conversation_id)

        initial_state = _build_initial_state(
            request.raw_idea,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            scoped_team_id=scoped_team,
        )
        config = {"configurable": {"thread_id": scoped_conv}}

        final_state = await execute_workflow(initial_state, config)

        return {
            "idea": request.raw_idea,
            "tenant_id": principal.tenant_id,
            "report": final_state.get("final_report", "Analysis in progress..."),
            "overall_score": final_state.get("overall_score", 0.0),
        }

    except (ElevareException, HTTPException):
        raise
    except Exception as e:
        logger.error(f"Error in simple invoke: {e}", exc_info=True)
        raise ExternalServiceError(
            service_name="Agent Workflow",
            message="Analysis failed",
            original_error=e,
        )
