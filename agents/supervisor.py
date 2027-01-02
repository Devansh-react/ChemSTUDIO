from typing import Literal, cast, Optional
from uuid import UUID
from datetime import datetime
from typing import List, Dict, Any

from utils.schema import ReactionState as State
from langgraph.graph import StateGraph, START, END
from langgraph.types import Command
from langgraph.checkpoint.memory import MemorySaver
from langchain_core.runnables import RunnableConfig

from prompts.supervisor_prompt import SUPERVISOR_PROMPT
from Config.settings import get_settings
from utils.agent_registry import AGENT_REGISTRY

from database.service import DatabaseService
from database.database import Database


class SupervisorAgent:
    def __init__(self, db_service: Optional[DatabaseService] = None, user_id: Optional[UUID] = None):
        self.agent_registry = AGENT_REGISTRY
        self.skills = []
        self.config = None
        self.model_name = get_settings().model
        self.Supervisor_prompt = SUPERVISOR_PROMPT
        
        # Database persistence
        self.db_service = db_service
        self.user_id = user_id
        self.workflow_run_id: Optional[UUID] = None
        self.step_counter = 0
        # Predictions can rerun for predictor *or* retriever retries, so a
        # dedicated counter is required to keep (run_id, attempt_no) unique.
        self.prediction_attempt = 0
        
        # Build the supervisor workflow graph
        self.workflow = self._build_workflow()

    def _build_workflow(self) -> StateGraph:
        """Build the supervisor workflow graph using Command pattern."""
        workflow = StateGraph(State)
        
        # Add agent nodes
        for agent_name, agent_info in self.agent_registry.items():
            workflow.add_node(agent_name, self._create_agent_node(agent_name, agent_info))
        
        # Add supervisor routing node
        workflow.add_node("supervisor", self._supervisor_router)
        
        # Add edges: each agent returns to supervisor
        for agent_name in self.agent_registry.keys():
            workflow.add_edge(agent_name, "supervisor")
        
        # Start at supervisor
        workflow.add_edge(START, "supervisor")
        
        # Compile with checkpointer for interrupt/resume support
        checkpointer = MemorySaver()
        return workflow.compile(checkpointer=checkpointer)

    def _create_agent_node(self, agent_name: str, agent_info: dict):
        """Create a node function for an agent that returns Command to route back to supervisor."""
        agent_callable = agent_info["callable"]
        middleware_list = agent_info.get("middleware", [])
        
        def agent_node(state: State) -> Command:
            import asyncio
            
            # Create workflow step record
            step_id = None
            if self.workflow_run_id:
                input_state = {k: v for k, v in state.items() if k not in ["warnings", "retry_count"]}
                try:
                    step_id = asyncio.run(self._create_workflow_step(agent_name, input_state))
                except RuntimeError:
                    pass

            # BEFORE middlewares
            for m in middleware_list:
                if m["position"] == "before":
                    middleware_result = m["callable"](state)
                    state = self.handle_middleware(state, m["name"], middleware_result)

            # AGENT
            state["current_agent"] = agent_name
            
            # Update workflow run status
            if self.workflow_run_id:
                try:
                    asyncio.run(self._update_workflow_run_status("running", agent_name))
                except RuntimeError:
                    pass

            result = agent_callable(state)

            if isinstance(result, dict):
                state.update(result)

            # AFTER middlewares
            for m in middleware_list:
                if m["position"] == "after":
                    middleware_result = m["callable"](state)
                    state = self.handle_middleware(state, m["name"], middleware_result)

            # Complete workflow step
            if step_id:
                output_state = {k: v for k, v in state.items() if k not in ["warnings", "retry_count"]}
                status = "completed" if state.get("status") != "failed" else "failed"
                error = state.get("warnings", [])[-1] if state.get("status") == "failed" else None
                try:
                    asyncio.run(self._complete_workflow_step(step_id, status, output_state, error))
                except RuntimeError:
                    pass

            # Store prediction if this was the predictor (Phase 2 selection, attempt 1).
            if agent_name == "predictor" and state.get("prediction"):
                try:
                    asyncio.run(self._store_prediction(state))
                except RuntimeError:
                    pass

            # Store the final prediction after verifier + confidence assessment
            # (attempt 2+), preserving the Phase 2 row as a historical record.
            if agent_name == "confidence_assessment" and state.get("prediction"):
                try:
                    asyncio.run(self._store_final_prediction(state))
                except RuntimeError:
                    pass

            # Return Command to route back to supervisor
            return Command(goto="supervisor", update=state)
        
        return agent_node

    def _supervisor_router(self, state: State) -> Command:
        """Supervisor decides which agent to run next using Command pattern."""
        # If workflow is complete or failed, end
        if state.get("status") in ("completed", "failed"):
            return Command(goto=END, update=state)
        
        # If no next agent planned, use workflow plan
        if "next_agent" not in state:
            intent = state.get("task_type")
            if intent not in {"prediction", "validation", "explanation"}:
                intent = self.classify_intent(state.get("user_query", ""), state)
            
            workflow = self.plan(intent)
            state["workflow_plan"] = workflow
            state["workflow_index"] = 0
            state["next_agent"] = workflow[0] if workflow else "__end__"
        
        # If we have a next_agent but the previous agent just completed,
        # advance the workflow index
        completed_statuses = {
            "validated",
            "retrieved",
            "pre_reviewed",
            "predicted",
            "ranked",
            "verified",
            "unverified",
            "mechanism_inferred",
            "confidence_assessed",
            "explained",
        }
        if state.get("status") in completed_statuses:
            workflow = state.get("workflow_plan", [])
            index = state.get("workflow_index", 0)
            # Advance to next agent
            index += 1
            state["workflow_index"] = index
            if index < len(workflow):
                state["next_agent"] = workflow[index]
            else:
                state["next_agent"] = "__end__"
                state["status"] = "completed"
        
        next_agent = state.get("next_agent")
        if next_agent == "__end__" or next_agent not in self.agent_registry:
            return Command(goto=END, update=state)
        
        return Command(goto=next_agent, update=state)

    def _route_to_agent(self, state: State) -> str:
        """Determine which agent to route to next."""
        if state.get("status") in ("completed", "failed"):
            return "__end__"
        
        next_agent = state.get("next_agent")
        if next_agent and next_agent in self.agent_registry:
            return next_agent
        
        # Check workflow plan
        workflow = state.get("workflow_plan", [])
        index = state.get("workflow_index", 0)
        
        if index < len(workflow):
            return workflow[index]
        
        return "__end__"

    def _get_db(self) -> Optional[DatabaseService]:
        """Lazy-initialize DB service if not provided."""
        if self.db_service is None:
            db = Database()
            db.initialize()
            self.db_service = DatabaseService(db)
        return self.db_service

    async def _create_workflow_run(self, state: State) -> Optional[UUID]:
        """Create workflow run record in database."""
        db = self._get_db()
        if not db or not self.user_id:
            return None
        
        run = await db.create_workflow_run(
            user_id=self.user_id,
            task_type=state.get("task_type", "prediction"),
            smiles=state.get("smiles", ""),
            canonical_smiles=state.get("canonical_smiles"),
            conditions=state.get("conditions", {}),
            mechanism=state.get("mechanism"),
            user_query=state.get("user_query"),
            session_id=state.get("session_id"),
        )
        self.workflow_run_id = run.id
        return run.id

    async def _create_workflow_step(self, agent_name: str, input_state: dict) -> Optional[UUID]:
        """Create workflow step record."""
        db = self._get_db()
        if not db or not self.workflow_run_id:
            return None
        
        self.step_counter += 1
        step = await db.create_workflow_step(
            run_id=self.workflow_run_id,
            step_number=self.step_counter,
            agent_name=agent_name,
            status="running",
            input_state=input_state,
        )
        return step.id

    async def _complete_workflow_step(self, step_id: UUID, status: str, output_state: dict = None, error: str = None):
        """Complete workflow step record."""
        db = self._get_db()
        if not db or not step_id:
            return
        
        await db.complete_workflow_step(
            step_id=step_id,
            status=status,
            output_state=output_state,
            error=error,
        )

    async def _update_workflow_run_status(self, status: str, current_agent: str = None):
        """Update workflow run status."""
        db = self._get_db()
        if not db or not self.workflow_run_id:
            return
        
        await db.update_workflow_run_status(
            run_id=self.workflow_run_id,
            status=status,
            current_agent=current_agent,
        )

    async def _store_prediction(self, state: State):
        """Store prediction result."""
        db = self._get_db()
        if not db or not self.workflow_run_id:
            return
        
        prediction_text = state.get("prediction")
        if not prediction_text:
            return

        self.prediction_attempt += 1
        attempt_no = self.prediction_attempt

        await db.create_prediction(
            run_id=self.workflow_run_id,
            attempt_no=attempt_no,
            prediction=prediction_text,
            confidence=state.get("confidence"),
            mechanism=state.get("prediction_mechanism") ,
            metadata=state.get("prediction_metadata", {}),
            validation_results=state.get("validation_results", {}),
            validation_score=state.get("validation_scores", {}).get("overall") if state.get("validation_scores") else None,
            model_name=state.get("prediction_metadata", {}).get("model"),
            model_version=state.get("prediction_metadata", {}).get("version"),
        )

    async def _store_final_prediction(self, state: State):
        """Store the final post-verifier prediction outcome.

        This is called after the verifier (and confidence/mechanism inference)
        have run, so the stored row contains the final ranked/verified
        prediction, verification status, ranking/selection metadata, confidence
        assessment, and mechanism inference. A new attempt row is created
        (incremented ``prediction_attempt``) so the earlier Phase 2 predictor
        row is preserved as a historical record.

        Uses only existing ``predictions`` columns (no new schema):
          - ``prediction``: final product SMILES
          - ``confidence``: ``None`` — no calibrated probability is produced
            (the numeric column is constrained to 0..1); the ordinal confidence
            level is stored in ``prediction_metadata["confidence_assessment"]``
          - ``prediction_mechanism``: mechanism from inference
          - ``prediction_metadata``: full final metadata (ranking, selection,
            verification, confidence, mechanism inference, original prediction)
          - ``validation_results``: verifier validation results
          - ``validation_score``: verifier overall score
          - ``warnings``: workflow warnings
          - ``model_name`` / ``model_version``: from prediction metadata
        """
        db = self._get_db()
        if not db or not self.workflow_run_id:
            return

        prediction_text = state.get("prediction")
        if not prediction_text:
            return

        self.prediction_attempt += 1
        attempt_no = self.prediction_attempt

        prediction_metadata = state.get("prediction_metadata") or {}
        final_metadata = {
            **prediction_metadata,
            "original_prediction": state.get("original_prediction"),
            "selected_candidate": state.get("selected_candidate"),
            "selection_metadata": state.get("selection_metadata"),
            "verification_metadata": state.get("verification_metadata"),
            "correctness_result": state.get("correctness_result"),
            "verification_status": state.get("verification_status"),
            "product_ranking": state.get("product_ranking"),
            "product_ranking_version": state.get("product_ranking_version"),
            "product_ranking_method": state.get("product_ranking_method"),
            "mechanism_inference": state.get("mechanism_inference"),
            "confidence_assessment": state.get("confidence_assessment"),
            "finalized": True,
        }

        validation_results = state.get("validation_results", {}) or {}
        validation_scores = state.get("validation_scores", {}) or {}

        # ``confidence`` column is constrained to BETWEEN 0 AND 1 and holds a
        # calibrated probability. We deliberately produce no calibrated
        # probability, so store None and keep the confidence level in metadata.
        await db.create_prediction(
            run_id=self.workflow_run_id,
            attempt_no=attempt_no,
            prediction=prediction_text,
            confidence=None,
            mechanism=state.get("mechanism_inference", {}).get("mechanism")
            if isinstance(state.get("mechanism_inference"), dict)
            else None,
            metadata=final_metadata,
            validation_results=validation_results,
            validation_score=(
                validation_scores.get("overall")
                if isinstance(validation_scores, dict)
                else None
            ),
            model_name=prediction_metadata.get("model"),
            model_version=prediction_metadata.get("version"),
            warnings=state.get("warnings", []),
        )

    def classify_intent(self, query: str, state: State):
        """Classify the user's query into an intent."""
        query_lower = query.lower()
        if "explain" in query_lower or "why" in query_lower:
            intent = "explanation"
        elif "valid" in query_lower or "check" in query_lower:
            intent = "validation"
        else:
            intent = "prediction"
        
        state["task_type"] = cast(Literal["prediction", "validation", "explanation"], intent)
        return intent

    def plan(self, intent: str) -> list[str]:
        if intent == "prediction":
            return [
                "validator",
                "retriever",
                "pre_review",
                "predictor",
                "product_ranker",
                "verifier",
                "mechanism_inference",
                "confidence_assessment",
                "explainer",
            ]
        elif intent == "validation":
            return ["validator"]
        elif intent == "explanation":
            return ["explainer"]
        raise ValueError(f"Invalid intent : {intent}")

    def handle_middleware(self, state: State, middleware_name: str, middleware_result: dict):
        # Retry Middleware
        if middleware_name == "retry":
            if not middleware_result.get("retry", False):
                return state

            target = middleware_result["target"]
            state["retry_count"][target] += 1
            state["retry_count"]["workflow"] += 1
            state["status"] = "retrying"

            if target == "predictor":
                workflow = [
                    "predictor",
                    "product_ranker",
                    "verifier",
                    "mechanism_inference",
                    "confidence_assessment",
                    "explainer",
                ]
            elif target == "retriever":
                workflow = [
                    "retriever",
                    "pre_review",
                    "predictor",
                    "product_ranker",
                    "verifier",
                    "mechanism_inference",
                    "confidence_assessment",
                    "explainer",
                ]
            else:
                raise ValueError(f"Unknown retry target : {target}")

            state["workflow_plan"] = workflow
            state["workflow_index"] = 0
            state["next_agent"] = workflow[0]
            return state

        # Post Prediction Human Review
        elif middleware_name == "post_review":
            if not middleware_result.get("interrupt", False):
                return state

            warning = (
                "Human review recommended: "
                f"{middleware_result.get('reason', 'verification policy')}."
            )
            warnings = state.get("warnings", [])
            if warning not in warnings:
                state["warnings"] = warnings + [warning]
            return state

        return state

    def _recover_workflow_state(
        self,
        state: State,
        config: Optional[RunnableConfig],
    ) -> tuple[State, str]:
        """Recover the latest checkpointed state and the stage that failed."""
        partial_state: State = cast(State, dict(state))
        failed_stage: Optional[str] = None

        if config is not None:
            try:
                snapshot = self.workflow.get_state(config)
            except Exception:
                snapshot = None

            if snapshot is not None:
                values = getattr(snapshot, "values", None)
                if isinstance(values, dict) and values:
                    partial_state = cast(State, dict(values))
                next_nodes = getattr(snapshot, "next", ()) or ()
                if next_nodes:
                    failed_stage = str(next_nodes[0])

        if not failed_stage:
            failed_stage = str(
                partial_state.get("next_agent")
                or partial_state.get("current_agent")
                or "workflow"
            )

        return partial_state, failed_stage

    def run(self, state: State):
        import asyncio
        from uuid import uuid4
        from langchain_core.runnables import RunnableConfig

        config: Optional[RunnableConfig] = None
        try:
            state["status"] = "initialized"
            state["current_agent"] = "supervisor"

            intent = state.get("task_type")
            if intent not in {"prediction", "validation", "explanation"}:
                intent = self.classify_intent(state.get("user_query", ""), state)

            workflow = self.plan(intent)
            state["workflow_plan"] = workflow
            state["workflow_index"] = 0
            state["next_agent"] = workflow[0] if workflow else None

            # Create workflow run in database
            thread_id = str(uuid4())
            if self.user_id:
                try:
                    asyncio.run(self._create_workflow_run(state))
                    if self.workflow_run_id:
                        thread_id = str(self.workflow_run_id)
                except RuntimeError:
                    pass

            # Run the workflow graph with checkpointer config
            config = RunnableConfig(
                recursion_limit=100,
                configurable={"thread_id": thread_id}
            )
            result = self.workflow.invoke(state, config=config)

            # Update final status
            if self.workflow_run_id:
                final_status = result.get("status", "failed")
                try:
                    asyncio.run(self._update_workflow_run_status(final_status))
                except RuntimeError:
                    pass

            return result
        except Exception as error:
            partial_state, failed_stage = self._recover_workflow_state(
                state, config
            )
            last_completed_agent = partial_state.get("current_agent")
            error_type = type(error).__name__
            error_message = str(error).strip() or error_type

            partial_state["status"] = "failed"
            partial_state["current_agent"] = failed_stage
            partial_state["workflow_error"] = {
                "stage": failed_stage,
                "error_type": error_type,
                "message": error_message,
                "last_completed_agent": last_completed_agent,
                "workflow_index": partial_state.get("workflow_index"),
                "next_agent": partial_state.get("next_agent"),
            }

            warnings = list(partial_state.get("warnings") or [])
            warning = (
                f"Workflow failed at {failed_stage}: "
                f"{error_type}: {error_message}"
            )
            if warning not in warnings:
                warnings.append(warning)
            partial_state["warnings"] = warnings

            if self.workflow_run_id:
                try:
                    asyncio.run(
                        self._update_workflow_run_status(
                            "failed", failed_stage
                        )
                    )
                except RuntimeError:
                    pass

            return partial_state
