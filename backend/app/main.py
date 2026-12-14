"""FastAPI application entry point."""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.adapters.connection import AgentConnectionCache
from app.adapters.factory import register_agents
from app.api.errors import register_exception_handlers
from app.api.routes.agent_connections import router as agent_connections_router
from app.api.routes.agents import router as agents_router
from app.api.routes.audit import router as audit_router
from app.api.routes.health import router as health_router
from app.api.routes.intelligence import router as intelligence_router
from app.api.routes.orchestrations import router as orchestrations_router
from app.api.routes.quality import router as quality_router
from app.api.routes.resilience import router as resilience_router
from app.api.routes.runtime_connections import router as runtime_connections_router
from app.api.routes.skills import router as skills_router
from app.api.routes.workflows import router as workflows_router
from app.assistant.auth import install_token_auth
from app.assistant.routes import register_assistant
from app.contracts.enums import AgentStatus as ContractAgentStatus
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.database.init_db import initialize_database
from app.database.session import SessionLocal
from app.engine.compensation_registry import CompensationRegistry
from app.engine.connections import (
    AgentConnectionRepository,
    ConnectedAgentCandidateBridge,
    ConnectedAgentRepository,
    ConnectionRegistryCoordinator,
)
from app.engine.demo_compensation import DEMO_COMPENSATION_HANDLER_NAME, DemoCompensationHandler
from app.engine.manager.protocol import ManagerModel
from app.engine.orchestration.events import OrchestrationEventSequence, OrchestrationEventSink
from app.engine.orchestration.execution import (
    InMemoryOrchestrationExecutionStore,
    OrchestrationExecutionCoordinator,
    ServiceFactory,
)
from app.engine.orchestration.models import OrchestrationRequest
from app.engine.orchestration.runtime import STATIC_AGENT_DESCRIPTORS, RegistryCandidateProvider
from app.engine.orchestration.service import EndToEndOrchestrationService
from app.engine.registry import ExecutorRegistry
from app.resilience.circuit_breaker import CircuitBreakerRegistry
from app.resilience.retry import RetryPolicy

configure_logging()
logger = logging.getLogger(__name__)

settings = get_settings()


def _build_orchestration_service_factory(app: FastAPI) -> ServiceFactory:
    """Returns the `ServiceFactory` the orchestration execution coordinator
    uses to build one fresh `EndToEndOrchestrationService` per execution.
    """

    def factory(
        request: OrchestrationRequest,
        event_sink: OrchestrationEventSink,
        event_sequence: OrchestrationEventSequence,
    ) -> tuple[EndToEndOrchestrationService, Callable[[], None]]:
        db = SessionLocal()
        merged_descriptors = dict(STATIC_AGENT_DESCRIPTORS)
        if hasattr(app.state, "connected_agent_repository") and hasattr(
            app.state, "agent_connection_repository"
        ):
            bridge = ConnectedAgentCandidateBridge(
                app.state.agent_connection_repository, app.state.connected_agent_repository
            )
            merged_descriptors.update(bridge.get_descriptors())

        status_service = getattr(app.state, "assistant_agent_status", None)
        status_resolver = None
        if request.planning_mode == "agent":
            # Assistant runs: the route activated exactly the agents whose own
            # CLI reported installed + signed in. Runtime evidence must take
            # precedence over these discovery results, including planner failures.
            activated = frozenset(request.available_agent_types)

            def status_resolver(agent: str) -> ContractAgentStatus | None:
                if status_service is not None and status_service.is_runtime_blocked(agent):
                    return ContractAgentStatus.UNAVAILABLE
                return ContractAgentStatus.AVAILABLE if agent in activated else None

        candidate_provider = RegistryCandidateProvider(
            registry=app.state.executor_registry,
            agent_types=tuple(request.available_agent_types),
            descriptors=merged_descriptors,
            connection_cache=app.state.agent_connection_cache,
            circuit_breakers=app.state.circuit_breaker_registry,
            status_resolver=status_resolver,
        )
        manager_model: ManagerModel | None = getattr(app.state, "orchestration_manager_model", None)
        assistant_kwargs: dict[str, Any] = {}
        if request.planning_mode == "agent":
            from app.assistant.planner import AgentTaskPlanner

            executables = status_service.executables() if status_service is not None else {}
            registry = app.state.executor_registry
            assistant_kwargs = {
                "check_sandbox_executable": settings.codex_executable,
                "task_planner": AgentTaskPlanner(
                    settings,
                    executables={
                        a: e for a, e in executables.items() if a in request.available_agent_types
                    },
                    on_unavailable=(
                        status_service.record_runtime_problem
                        if status_service is not None
                        else None
                    ),
                ),
                "repair_executor": lambda agent, step_request: registry.get(agent).execute(
                    step_request
                ),
            }
        service = EndToEndOrchestrationService(
            db=db,
            registry=app.state.executor_registry,
            candidate_provider=candidate_provider,
            manager_model=manager_model,
            circuit_breakers=app.state.circuit_breaker_registry,
            retry_policy=app.state.retry_policy,
            event_sink=event_sink,
            event_sequence=event_sequence,
            skill_registry=getattr(app.state, "skill_registry", None),
            skill_evidence_repo=getattr(app.state, "skill_evidence_repo", None),
            quality_coordinator=getattr(app.state, "quality_coordinator", None),
            intelligence_builder=getattr(app.state, "intelligence_builder", None),
            enable_worktree_isolation=settings.worktree_isolation_enabled,
            **assistant_kwargs,
        )
        return service, db.close

    return factory


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info(
        "%s v%s starting in %s mode", settings.app_name, settings.app_version, settings.environment
    )
    initialize_database()
    app.state.executor_registry = ExecutorRegistry()
    app.state.circuit_breaker_registry = CircuitBreakerRegistry(
        failure_threshold=settings.circuit_breaker_failure_threshold,
        recovery_timeout_seconds=settings.circuit_breaker_recovery_timeout_seconds,
    )
    app.state.retry_policy = RetryPolicy(
        base_delay_seconds=settings.retry_base_delay_seconds,
        max_delay_seconds=settings.retry_max_delay_seconds,
        jitter_ratio=settings.retry_jitter_ratio,
    )
    app.state.compensation_registry = CompensationRegistry()
    if settings.demo_enabled:
        app.state.compensation_registry.register(
            DEMO_COMPENSATION_HANDLER_NAME, DemoCompensationHandler()
        )
        logger.info(
            "compensation_handler_registered handler_name=%s", DEMO_COMPENSATION_HANDLER_NAME
        )
    register_agents(app.state.executor_registry, settings)
    app.state.agent_connection_cache = AgentConnectionCache(
        cache_seconds=settings.agent_connection_cache_seconds
    )
    connection_coordinator = ConnectionRegistryCoordinator()
    app.state.agent_connection_repository = AgentConnectionRepository(
        coordinator=connection_coordinator
    )
    app.state.connected_agent_repository = ConnectedAgentRepository(
        coordinator=connection_coordinator
    )
    app.state.orchestration_manager_model = None
    app.state.orchestration_execution_store = InMemoryOrchestrationExecutionStore()
    from app.assistant.agents import AgentStatusService

    app.state.assistant_agent_status = AgentStatusService(
        state_path=Path(settings.assistant_health_path) if settings.assistant_health_path else None,
        codex_model=settings.codex_model,
    )
    app.state.orchestration_execution_store.add_listener(
        app.state.assistant_agent_status.observe_event
    )
    app.state.orchestration_execution_coordinator = OrchestrationExecutionCoordinator(
        store=app.state.orchestration_execution_store,
        service_factory=_build_orchestration_service_factory(app),
        require_workspace=True,
    )

    from app.engine.quality.coordinator import QualityFactoryCoordinator
    from app.engine.quality.repository import SqlAlchemyQualityRepository
    from app.engine.skills.evidence import SqlAlchemySkillEvidenceRepository
    from app.engine.skills.foundry import CandidateSkillFoundry
    from app.engine.skills.lifecycle import SkillLifecycleManager
    from app.engine.skills.registry import SkillRegistry

    app.state.skill_evidence_repo = SqlAlchemySkillEvidenceRepository(session_factory=SessionLocal)
    app.state.skill_registry = SkillRegistry(
        evidence_repo=app.state.skill_evidence_repo,
        session_factory=SessionLocal,
    )
    app.state.candidate_skill_foundry = CandidateSkillFoundry(
        registry=app.state.skill_registry,
        evidence_repo=app.state.skill_evidence_repo,
    )
    app.state.skill_lifecycle_manager = SkillLifecycleManager(
        registry=app.state.skill_registry,
        evidence_repo=app.state.skill_evidence_repo,
    )

    # Stage 9D Software Quality Factory state
    app.state.quality_repository = SqlAlchemyQualityRepository(session_factory=SessionLocal)
    app.state.quality_coordinator = QualityFactoryCoordinator(
        repository=app.state.quality_repository
    )

    from app.engine.intelligence.builder import EngineeringIntelligenceGraphBuilder
    from app.engine.intelligence.graph_repository import SqlAlchemyIntelligenceGraphRepository
    from app.engine.intelligence.query_service import EngineeringIntelligenceQueryService

    # Stage 9E Engineering Intelligence Graph state -- projects the
    # already-persisted Stage 8C.1/9C/9D evidence above; owns no
    # execution/quality authority of its own (see
    # `app.engine.intelligence.builder`'s module docstring).
    app.state.intelligence_graph_repository = SqlAlchemyIntelligenceGraphRepository(
        session_factory=SessionLocal
    )
    app.state.intelligence_builder = EngineeringIntelligenceGraphBuilder(
        graph_repo=app.state.intelligence_graph_repository,
        db_session_factory=SessionLocal,
        quality_repository=app.state.quality_repository,
    )
    app.state.intelligence_query_service = EngineeringIntelligenceQueryService(
        app.state.intelligence_graph_repository
    )

    yield
    logger.info("%s shutting down", settings.app_name)
    # Never leave agent CLIs running after the backend stops.
    app.state.orchestration_execution_coordinator.cancel_all()


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

register_exception_handlers(app)
install_token_auth(app)

app.include_router(health_router, prefix="/api/v1")
app.include_router(workflows_router, prefix="/api/v1")
app.include_router(agents_router, prefix="/api/v1")
app.include_router(resilience_router, prefix="/api/v1")
app.include_router(audit_router, prefix="/api/v1")
app.include_router(orchestrations_router, prefix="/api/v1")
app.include_router(agent_connections_router, prefix="/api/v1")
app.include_router(runtime_connections_router, prefix="/api/v1")
app.include_router(skills_router, prefix="/api/v1")
app.include_router(quality_router, prefix="/api/v1")
app.include_router(intelligence_router, prefix="/api/v1")
register_assistant(app)


@app.get("/")
def read_root() -> dict[str, str]:
    """Root endpoint confirming the service is running."""
    return {"service": settings.app_name, "version": settings.app_version}
