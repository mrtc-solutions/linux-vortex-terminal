"""Conversation turn: intent → plan → council → Guardian → optional execution."""
from __future__ import annotations

import time
from typing import Any


def _with_local_ai(base: str, advisory: dict[str, Any] | None) -> str:
    advisory = advisory or {}
    message = str(advisory.get("message") or "").strip()
    if advisory.get("state") == "responded" and message:
        return (base.rstrip() + " Local AI: " + message).strip()
    fallback = advisory.get("fallback") or {}
    if fallback.get("used"):
        note = (
            f"Secondary agents checked: {fallback.get('agents_available', 0)} present, "
            f"{fallback.get('agents_missing', 0)} missing; deterministic advisor used."
        )
        return (base.rstrip() + " " + note).strip()
    return base


def _secondary_roster() -> list[dict[str, Any]]:
    """Honest per-agent availability for the secondary (fallback) advisory layer.

    The agent council is the deterministic secondary layer that answers when the
    primary local model is unavailable. Every agent is reported by its real
    installed/missing status; external agents are advisory-only and are never
    invoked, so their contribution is an honest status string rather than
    invented model output.
    """
    try:
        from agents.council import discover
    except ImportError:
        from backend.agents.council import discover
    roster: list[dict[str, Any]] = []
    for item in discover():
        health = item.get("health") or {}
        healthy = bool(health.get("healthy"))
        state = item.get("status") or ("installed" if healthy else "missing")
        name = item.get("name") or item.get("id")
        if healthy:
            contribution = (
                f"{name} is installed. Advisory-only secondary agent; Vortex Terminal does not "
                "invoke its model-backed workflow without a reviewed non-executing consult "
                "interface, so no agent output is fabricated."
            )
        else:
            contribution = str(health.get("message") or f"{name} is not installed.")
        roster.append({
            "id": item.get("id"),
            "name": name,
            "state": state,
            "healthy": healthy,
            "availability": item.get("availability") or health.get("availability"),
            "execution_mode": item.get("execution_mode"),
            "contribution": contribution[:400],
            "fabricated": False,
        })
    return roster


def compose_secondary_advisory(primary: dict[str, Any] | None, council: dict[str, Any] | None = None, plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fall back to the agent council when the primary local model did not respond.

    This is the single source of truth for "primary local LLM → secondary agent
    council". It never fabricates model output: the only substantive content is
    the deterministic advisor's honest commentary (missing tools, legal
    adapters), and every other agent is reported by its real status. When the
    primary model did respond, the result is passed through unchanged with an
    explicit ``fallback.used == False`` marker.
    """
    primary = dict(primary or {})
    if primary.get("state") in {"running", "deferred"}:
        return primary  # nothing failed: the orchestrator's review comes later
    if primary.get("state") == "responded":
        # The local router may already have fallen back from a configured or
        # failed primary to another installed advisory model. Preserve that
        # truthful marker instead of overwriting it merely because some routed
        # local model answered.
        if not isinstance(primary.get("fallback"), dict):
            primary["fallback"] = {"used": False, "reason": "a routed local model responded"}
        return primary
    council = council or {}
    consultations = list(council.get("consultations") or [])
    responded = [item for item in consultations if str(item.get("state")) == "responded"]
    content = " ".join(str(item.get("message") or "").strip() for item in responded).strip()
    roster = _secondary_roster()
    available = [item for item in roster if item["healthy"]]
    missing = [item for item in roster if not item["healthy"]]
    primary_state = primary.get("state") or "unavailable"
    label = "disabled" if primary_state == "disabled" else "unavailable"
    reason = str(
        primary.get("message")
        or ((primary.get("synthesis") or {}).get("unknowns"))
        or f"primary local model {label}"
    )
    if content:
        summary = f"Deterministic advisor: {content[:360]}"
    else:
        summary = f"{len(available)} agent(s) present, {len(missing)} missing. No model output was fabricated."
    return {
        **primary,
        "state": "fallback",
        "provider": "agent-council",
        "fallback": {
            "used": True,
            "primary_state": primary_state,
            "reason": reason[:240],
            "agents_checked": len(roster),
            "agents_available": len(available),
            "agents_missing": len(missing),
            "summary": summary[:600],
        },
        "agents": roster,
        "synthesis": {
            "state": "deterministic-fallback",
            "fact_summary": content[:400],
            "meaning": "",
            "unknowns": f"Primary local model {label} ({reason[:160]}).",
            "next_steps": [],
            "caution": "Secondary agent-council advisory is deterministic and honest; no local model text was generated.",
            "model": None,
        },
        "message": (
            f"Local AI {label}; {len(roster)} secondary agents checked "
            f"({len(available)} present, {len(missing)} missing). {content}"
        ).strip(),
    }


def interpret_operation(plan: dict[str, Any], operation: dict[str, Any]) -> str:
    if not operation:
        return "No operation ran."
    status = operation.get("status")
    commands = operation.get("commands") or []
    local_ai = ((operation.get("analysis") or {}).get("local_ai") or {})
    if status == "succeeded":
        bits = []
        for command in commands:
            summary = (command.get("stdout") or command.get("stderr") or "").strip().splitlines()
            head = summary[0][:220] if summary else "no output"
            bits.append(f"{command.get('display')}: {head}")
        return _with_local_ai("Objective completed with observed command output. " + " | ".join(bits[:6]), local_ai)
    if status == "awaiting_confirmation":
        return _with_local_ai("Fresh preflight facts were observed. Review them before approving the mutation.", local_ai)
    if status == "unavailable":
        return _with_local_ai("A required tool was missing. No fabricated result was stored.", local_ai)
    if status in {"cancelled", "interrupted"}:
        return _with_local_ai("Execution stopped before completion.", local_ai)
    if status == "timed_out":
        return _with_local_ai("A command hit its timeout or output cap.", local_ai)
    return _with_local_ai(f"Operation ended as {status}. Review the command timeline for observed evidence.", local_ai)


def _start_operation(workspace: Any, executor: Any, task_id: str, plan: dict[str, Any], token: str | None, allow_root: bool, offline: bool, settings: dict[str, Any]) -> dict[str, Any]:
    """Start execution, failing the task honestly when the start is refused.

    Without this, a refused start (bad token, changed DNS, offline policy)
    leaves the task stuck in EXECUTING with no operation behind it.
    """
    try:
        return executor.start(plan, True, token, allow_root, offline, settings=settings)
    except Exception as exc:
        try:
            task = workspace.get_task(task_id) or {}
            result = dict(task.get("result") or {})
            result["start_error"] = str(exc)[:240]
            result["operation_status"] = "not_started"
            workspace.update_task(task_id, state="FAILED", result=result)
            workspace.add_task_event(task_id, "start_failed", {"error": str(exc)[:240]})
        except Exception:
            pass
        raise


def _intelligence_available(settings: dict[str, Any], store: Any = None) -> bool:
    """True only when the setting is on and an approved local model is installed."""
    if settings.get("intelligence_enabled") is False:
        return False
    try:
        try:
            from .intelligence.governance import approved_models
        except ImportError:
            from intelligence.governance import approved_models  # type: ignore
        return bool(approved_models(settings, store=store).get("eligible"))
    except Exception:
        return False


def _orchestrator_owns_review(store: Any, settings: dict[str, Any], plan: dict[str, Any],
                             operation: dict[str, Any], task: dict[str, Any] | None = None) -> bool:
    """True when the local AI orchestrator is the designated reviewer of an operation."""
    try:
        try:
            from .models import local_registry, orchestrator
        except ImportError:
            from models import local_registry, orchestrator  # type: ignore
        override = settings.get("local_ai_task_mode") or local_registry.session_mode(
            store, f"plan:{plan.get('id')}")
        owns, _, _ = orchestrator.takes_over(
            store, settings, override, (task or {}).get("conversation_id"),
            str(plan.get("request") or ""), 1,
        )
        return bool(owns)
    except Exception:
        return False


def _run_intelligence(objective: str, *, settings: dict[str, Any], workspace: Any = None,
                      store: Any = None, conversation: dict[str, Any] | None = None,
                      plan: dict[str, Any] | None = None,
                      operation: dict[str, Any] | None = None,
                      guardian: dict[str, Any] | None = None,
                      conversation_id: str | None = None,
                      message_id: str | None = None,
                      operation_id: str | None = None,
                      explicit_profile: str | None = None,
                      requires_verification: bool = False) -> dict[str, Any] | None:
    """Best-effort evidence-grounded analysis using existing local models.

    Never touches planning, Guardian or execution. A failure here never
    prevents the deterministic turn from completing.
    """
    try:
        try:
            from .intelligence.engine import IntelligenceEngine
            from .intelligence.profiles import select_profile
        except ImportError:
            from intelligence.engine import IntelligenceEngine  # type: ignore
            from intelligence.profiles import select_profile  # type: ignore
        profile = select_profile(
            objective, explicit_profile=explicit_profile,
            has_operation_evidence=bool(operation and operation.get("commands")),
            requires_verification=requires_verification,
        )
        if profile.profile_id == "creative" and not requires_verification:
            return None
        engine = IntelligenceEngine()
        record = engine.analyse(
            objective,
            settings=settings,
            explicit_profile=explicit_profile,
            plan=plan,
            operation=operation,
            guardian=guardian,
            conversation=conversation,
            store=store or (workspace.store if workspace else None),
            conversation_id=conversation_id,
            message_id=message_id,
            operation_id=operation_id,
            requires_verification=requires_verification,
        )
        return record.to_dict()
    except Exception:
        return None


def _conversation_turn(workspace: Any, request: str, conversation: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """Pure conversation: AI provider and arbitration layer.

    No plan is fabricated, no Guardian commentary is attached, and nothing
    can execute from this path. The Guardian remains mandatory for every
    action turn; conversation simply never reaches the execution pipeline.
    """
    try:
        from backend.conversation import respond
        from backend.models import orchestrator
    except ImportError:
        from conversation import respond
        from models import orchestrator
    history = []
    try:
        history = [
            {"role": item.get("role"), "content": item.get("content")}
            for item in (workspace.list_messages(conversation["id"]) or [])[-12:]
            if item.get("role") in {"user", "vortex"} and item.get("content")
        ][:-1]  # the current user message was just appended
    except Exception:
        history = []
    if orchestrator.owns_conversation(workspace.store, settings, conversation["id"], request):
        result = orchestrator.answer_conversation(
            workspace.store, request, settings, conversation_id=conversation["id"], history=history,
            run_id=settings.get("local_ai_run_id"))
    else:
        result = respond(
            request, settings, history=history,
            workspace=workspace, store=workspace.store if workspace else None,
            conversation_id=conversation["id"],
        )
    if result.get("state") == "responded":
        reply = str(result.get("reply") or "").strip()
    else:
        attempts = result.get("attempts") or []
        details = "; ".join(
            f"{item.get('provider')}: {item.get('detail')}" for item in attempts[:6] if item.get("detail")
        )
        reply = str(result.get("message") or "All configured free AI providers are currently unavailable.")
        if details:
            reply += " (" + details + ")"
    meta = {
        "mode": "conversation",
        "ai": {key: result.get(key) for key in ("state", "provider", "provider_name", "model", "free", "latency_ms", "mode") if key in result},
        "arbitration": result.get("arbitration"),
        "historical_contribution": result.get("historical_contribution") or "none",
        "orchestration": result.get("orchestration"),
    }
    verification = None
    # When the local orchestrator owns this turn it already ran its own
    # evidence-grounded review. Running a second model pass or replacing the
    # reply would violate the single-authority rule and lose its verification.
    orchestrator_owned = bool(result.get("orchestration"))
    if (not orchestrator_owned and result.get("state") == "responded"
            and workspace and _intelligence_available(settings, store=workspace.store)):
        try:
            try:
                from .intelligence.profiles import select_profile
            except ImportError:
                from intelligence.profiles import select_profile  # type: ignore
            profile = select_profile(request, requires_verification=settings.get("intelligence_verify_conversation", True) is True)
            if profile.profile_id in {"research", "data_analysis", "coding", "cybersecurity", "operational_recommendation"}:
                verification = _run_intelligence(
                    request, settings=settings, workspace=workspace,
                    conversation=conversation, conversation_id=conversation["id"],
                    requires_verification=True,
                )
                if verification and verification.get("synthesis", {}).get("answer"):
                    reply = verification["synthesis"]["answer"]
                    consulted = [
                        f"{item.get('provider')}:{item.get('model')}"
                        for item in (verification.get("models_consulted") or [])
                        if item.get("state") == "responded"
                    ]
                    meta["ai"]["intelligence_verification"] = True
                    meta["ai"]["provider"] = "vortex-intelligence"
                    meta["ai"]["provider_name"] = "Vortex Evidence Synthesis"
                    meta["ai"]["model"] = ", ".join(consulted) or "deterministic-only"
                    meta["ai"]["mode"] = "local"
        except Exception:
            verification = None
    if verification:
        meta["verification"] = verification
    assistant = workspace.add_message(conversation["id"], "vortex", reply, meta)
    if result.get("arbitration") and workspace:
        try:
            workspace.save_arbitration({
                **(result["arbitration"]),
                "message_id": assistant.get("id"),
                "conversation_id": conversation["id"],
                "request": request,
            })
        except Exception:
            pass
    return {
        "mode": "conversation",
        "conversation": workspace.get_conversation(conversation["id"]),
        "message": assistant,
        "reply": reply,
        "explanation": reply,
        "ai": {**(meta["ai"]), "attempts": result.get("attempts") or [], "consensus": result.get("consensus")},
        "arbitration": result.get("arbitration"),
        "historical_contribution": result.get("historical_contribution") or "none",
        "orchestration": result.get("orchestration"),
        "task": None,
        "plan": None,
        "guardian": None,
        "council": None,
        "operation": None,
        "auto_executed": False,
        "verification": verification,
    }


def run_turn(store: Any, workspace: Any, executor: Any, request: str, *, cwd: str | None, engagement_id: str | None, conversation_id: str | None, settings: dict[str, Any], confirm: bool = False, approval_token: str | None = None, allow_root: bool = False, force_plan: bool = False) -> dict[str, Any]:
    try:
        from agents.council import consult
        from models import orchestrator
        from models.orchestrator import advise as local_ai_advise
        from models.router import advisory_workers
        from security.guardian import evaluate
        from vortex_backend import build_plan
    except ImportError:
        from backend.agents.council import consult
        from backend.models import orchestrator
        from backend.models.orchestrator import advise as local_ai_advise
        from backend.models.router import advisory_workers
        from backend.security.guardian import evaluate
        from backend.vortex_backend import build_plan

    settings = settings or {}
    offline = settings.get("offline") is True
    conversation = workspace.get_conversation(conversation_id) if conversation_id else None
    if conversation_id and not conversation:
        raise ValueError("conversation not found")
    if not conversation:
        conversation = workspace.create_conversation(request[:60] or "New conversation")
    workspace.add_message(conversation["id"], "user", request)
    # A turn carrying an approval token refers to an already reviewed plan —
    # it must never divert into the conversation path. (`confirm` alone is
    # just "auto-approve if a plan is produced", e.g. CLI -y, and still
    # allows conversational routing.)
    if not force_plan and not approval_token:
        try:
            from backend.conversation import classify
        except ImportError:
            from conversation import classify
        routing = classify(request)
        if routing.get("category") != "conversation" and orchestrator.is_review_request(store, settings, request, conversation["id"]):
            routing = {**routing, "category": "conversation", "reason": "pasted material for the selected local AI mode"}
        if routing.get("category") == "conversation":
            result = _conversation_turn(workspace, request, conversation, settings)
            result["routing"] = routing
            return result
    task = workspace.create_task(request, conversation["id"], engagement_id)
    workspace.update_task(task["id"], state="PLANNING")
    workspace.add_task_event(task["id"], "created", {"request": request[:200]})
    plan = build_plan(store, request, cwd, engagement_id, offline=offline)
    try:
        from episode import observe
    except ImportError:
        from backend.episode import observe
    observation = observe(plan)
    procedure = workspace.matching_procedure(plan.get("kind") or request)
    if procedure:
        plan.setdefault("notes", []).insert(0, f"Retrieved validated procedure {procedure['name']} (used {procedure.get('uses', 1)} time(s)). Commands still come from reviewed adapters.")
    # The agent council is consulted before the local model so that, when the
    # primary local model is unavailable, the deterministic secondary advisory
    # is composed from the same consultation instead of fabricated text.
    started = time.monotonic()
    council = consult(plan, task, observation=observation)
    latency = int((time.monotonic() - started) * 1000)
    local_ai = local_ai_advise(store, request, plan=plan, phase="plan", settings=settings,
                               mode=settings.get("local_ai_task_mode"), conversation_id=conversation["id"], task_id=task["id"])
    local_ai = compose_secondary_advisory(local_ai, council, plan)
    if settings.get("local_ai_task_mode"):
        orchestrator.remember_plan_mode(store, plan["id"], settings["local_ai_task_mode"])
    plan_workers = list(plan.get("workers") or [])
    if plan_workers:
        plan_workers = [item for item in plan_workers if item.get("id") != "local-model"]
    plan["workers"] = plan_workers + advisory_workers(local_ai)
    for item in council.get("consultations") or []:
        workspace.record_agent_run(str(item.get("agent") or "unknown"), str(item.get("state") or "unavailable"), task["id"], latency, {"message": item.get("message")})
    engagement = workspace.enrich_engagement(store.get_engagement(engagement_id)) if engagement_id else None
    guardian = evaluate(plan, settings, engagement)
    try:
        from observe import log_event
        log_event(store, "turn", {"task_id": task["id"], "kind": plan.get("kind"), "guardian": guardian.get("decision"), "risk": guardian.get("risk")})
    except (OSError, ImportError):
        try:
            store.append_audit("observe_log_failed", {"task_id": task["id"]})
        except (OSError, Exception):
            pass
    workspace.update_task(task["id"], plan_id=plan["id"], risk=guardian["risk"], result={"kind": plan.get("kind"), "plan_status": plan.get("status"), "guardian": guardian, "council": council, "procedure": procedure["name"] if procedure else None, "observation": observation, "local_ai": local_ai})
    operation = None
    auto = False
    if guardian["blocked"] or plan["status"] in {"clarified", "unavailable", "rejected"} or not plan.get("commands"):
        workspace.update_task(task["id"], state="COMPLETED" if plan["status"] == "clarified" else ("FAILED" if plan["status"] in {"rejected", "unavailable"} else "COMPLETED"))
        workspace.record_approval("observe", plan["id"], task["id"], guardian.get("risk"), {"status": plan["status"]})
        explanation = _with_local_ai(" ".join(plan.get("notes") or [guardian["reasons"][0] if guardian["reasons"] else "No command was planned."]), local_ai)
    elif guardian["decision"] == "auto" and plan["status"] == "planned":
        workspace.update_task(task["id"], state="EXECUTING")
        workspace.record_approval("auto", plan["id"], task["id"], guardian.get("risk"), {"policy": settings.get("profile")})
        # Only the CLI can provide this explicit per-invocation override. The
        # desktop/API callers leave it false, so a renderer can never cause
        # UID 0 execution.
        operation = _start_operation(workspace, executor, task["id"], plan, plan["approval_token"], allow_root, offline, settings)
        auto = True
        workspace.update_task(task["id"], state="OBSERVING", operation_id=operation["id"])
        explanation = _with_local_ai("Guardian authorized a low-risk local diagnostic under the current policy. Real execution started.", local_ai)
    elif confirm:
        token = approval_token or (plan.get("approval_token") if settings.get("cli_yes") is True else None)
        if not token:
            workspace.update_task(task["id"], state="WAITING_FOR_APPROVAL")
            explanation = _with_local_ai("A typed plan is ready. Guardian requires recorded approval before execution.", local_ai)
        else:
            workspace.update_task(task["id"], state="EXECUTING")
            workspace.record_approval("approve", plan["id"], task["id"], guardian.get("risk"), {"cli_yes": True})
            operation = _start_operation(workspace, executor, task["id"], plan, token, allow_root, offline, settings)
            workspace.update_task(task["id"], state="OBSERVING", operation_id=operation["id"])
            explanation = _with_local_ai("Approved plan execution started.", local_ai)
    else:
        workspace.update_task(task["id"], state="WAITING_FOR_APPROVAL")
        explanation = _with_local_ai("A typed plan is ready. Guardian requires recorded approval before execution.", local_ai)
    assistant = workspace.add_message(conversation["id"], "vortex", explanation, {"task_id": task["id"], "plan_id": plan["id"], "guardian": guardian, "operation_id": operation["id"] if operation else None})
    return {
        "conversation": workspace.get_conversation(conversation["id"]),
        "message": assistant,
        "task": workspace.get_task(task["id"]),
        "plan": plan,
        "guardian": guardian,
        "council": council,
        "operation": operation,
        "auto_executed": auto,
        "explanation": explanation,
        "observation": observation,
        "local_ai": local_ai,
    }


MAX_REPLAN_ITERATIONS = 2
REPLANNABLE_KINDS = {"identity", "clock", "os_release", "cpu", "filesystem_list", "processes", "network_interfaces"}


def replan_budget(result: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    """Read the durable replan budget carried on the task result.

    Automatic follow-ups are started from the executor thread, so an in-memory
    recursion counter is lost between iterations. Persisting the budget on the
    task keeps the cap effective across those thread boundaries and across a
    sidecar restart.
    """
    stored = result.get("replan_budget") if isinstance(result.get("replan_budget"), dict) else {}
    try:
        iterations = max(int(stored.get("iterations", 0)), int(depth))
    except (TypeError, ValueError):
        iterations = int(depth)
    seen = stored.get("seen_digests")
    return {
        "iterations": max(0, iterations),
        "max_iterations": MAX_REPLAN_ITERATIONS,
        "seen_digests": [str(item) for item in seen][:32] if isinstance(seen, list) else [],
    }


def finish_task(workspace: Any, task_id: str, operation: dict[str, Any], plan: dict[str, Any], executor: Any = None, store: Any = None, depth: int = 0) -> dict[str, Any] | None:
    try:
        from reports.engine import markdown
        from replan import evaluate_objective
        from episode import step as episode_step
    except ImportError:
        from backend.reports.engine import markdown
        from backend.replan import evaluate_objective
        from backend.episode import step as episode_step

    task = workspace.get_task(task_id)
    if not task:
        return None
    status = operation.get("status")
    mapping = {"succeeded": "COMPLETED", "failed": "FAILED", "cancelled": "CANCELLED", "timed_out": "FAILED", "unavailable": "FAILED", "interrupted": "CANCELLED", "awaiting_confirmation": "WAITING_FOR_APPROVAL", "unknown_after_crash": "PAUSED"}
    state = mapping.get(status, "FAILED")
    # A deliberate pause is a cancellation transport-wise, but it remains
    # resumable in the durable task lifecycle rather than becoming CANCELLED.
    if task.get("state") == "PAUSED" and status in {"cancelled", "interrupted"}:
        state = "PAUSED"
    explanation = interpret_operation(plan, operation)
    result = dict(task.get("result") or {})
    episode = episode_step(plan, operation)
    result.update({
        "operation_status": status,
        "commands": [item.get("display") for item in operation.get("commands") or []],
        "kind": plan.get("kind"),
        "explanation": explanation,
        "episode": episode,
        "observation": episode.get("observation") or result.get("observation"),
    })
    workspace.add_task_event(task_id, "operation_finished", {"status": status, "operation_id": operation.get("id")})
    workspace.add_task_event(task_id, "episode_step", {"reward": (episode.get("evaluation") or {}).get("reward"), "done": (episode.get("evaluation") or {}).get("done")})
    objective = evaluate_objective(plan, operation)
    result["objective"] = objective
    for artifact in operation.get("artifacts") or []:
        for observation in (artifact.get("observations") or [])[:20]:
            if observation.get("type") == "open_port":
                workspace.add_finding(task_id, plan.get("engagement_id"), f"Open port observed {observation.get('port')}", "info", observation, "observed")
    validated = status == "succeeded" and bool(objective.get("achieved"))
    workspace.record_experience(workspace.get_task(task_id), status or "unknown", validated=validated)
    if hasattr(workspace, "record_candidate_feedback"):
        if validated and status == "succeeded":
            try:
                workspace.record_candidate_feedback(f"hist-task-{task_id}", "outcome_success", 15.0, operation_id=operation.get("id"))
            except Exception:
                pass
        elif status == "failed":
            try:
                workspace.record_candidate_feedback(f"hist-task-{task_id}", "outcome_failure", -20.0, operation_id=operation.get("id"))
            except Exception:
                pass
    report = None
    if operation.get("id"):
        existing = workspace.get_report_by_operation(operation["id"])
        if existing:
            report = existing
        else:
            report = workspace.save_report({
                "task_id": task_id,
                "operation_id": operation.get("id"),
                "kind": "task" if plan.get("kind") not in {"authorized_engagement"} else "security",
                "title": workspace.report_title(task_id, f"{task_id} {plan.get('kind') or 'task'}"),
                "body": {"markdown": markdown(operation, plan, workspace.get_task(task_id)), "status": status, "request": plan.get("request")},
            })
            workspace.add_memory("task", task_id, explanation, {"operation_id": operation.get("id")})
    final_state = state if state == "PAUSED" else ("REPLANNING" if objective.get("replan") and not objective.get("achieved") else state)
    verification = None
    if operation.get("commands"):
        try:
            try:
                from .config import load_settings
            except ImportError:
                from config import load_settings  # type: ignore
            settings = load_settings()
            settings.update(operation.get("settings_snapshot") or {})
            if settings.get("intelligence_enabled") is False:
                verification = None
            elif _orchestrator_owns_review(store, settings, plan, operation, task):
                # The local orchestrator reviews this operation; never run a
                # second sequential model pass against the same evidence.
                verification = None
            else:
                verification = _run_intelligence(
                    str(plan.get("request") or task.get("request") or ""),
                    settings=settings,
                    store=store,
                    plan=plan,
                    operation=operation,
                    conversation_id=task.get("conversation_id"),
                    operation_id=operation.get("id"),
                )
                if verification:
                    result["verification"] = verification
                    workspace.update_task(task_id, state=final_state, operation_id=operation.get("id"), result=result)
        except Exception:
            verification = None
    workspace.update_task(task_id, state=final_state, operation_id=operation.get("id"), result=result)
    if task.get("conversation_id") and status not in {"started", "running"}:
        extra = " Report generated." if report else ""
        workspace.add_message(task["conversation_id"], "vortex", explanation + extra, {
            "task_id": task_id,
            "operation_id": operation.get("id"),
            "report_id": report.get("id") if report else None,
            "status": status,
            "verification": verification,
        })
    budget = replan_budget(result, depth)
    # The plan that just ran counts as seen, so a follow-up cannot re-propose it.
    if plan.get("digest") and plan["digest"] not in budget["seen_digests"]:
        budget["seen_digests"] = budget["seen_digests"] + [plan["digest"]]
    if executor is not None and store is not None and objective.get("next_request") and not objective.get("achieved"):
        try:
            try:
                from config import load_settings
                from security.guardian import evaluate
                from vortex_backend import build_plan
            except ImportError:
                from backend.config import load_settings
                from backend.security.guardian import evaluate
                from backend.vortex_backend import build_plan
            stop_reason = None
            if budget["iterations"] >= MAX_REPLAN_ITERATIONS:
                stop_reason = f"Replan budget exhausted after {budget['iterations']} follow-up(s); Vortex Terminal stops instead of looping."
            if stop_reason is None:
                settings = load_settings()
                nxt = build_plan(store, objective["next_request"], plan.get("cwd"), plan.get("engagement_id"), offline=settings.get("offline") is True)
                # A follow-up that reproduces a plan this task already ran cannot
                # produce new evidence. Stop rather than repeat the same command.
                if nxt.get("digest") and nxt["digest"] in set(budget["seen_digests"]):
                    stop_reason = "The proposed follow-up repeats a plan this task already executed; Vortex Terminal stops instead of looping."
                else:
                    engagement = workspace.enrich_engagement(store.get_engagement(plan.get("engagement_id"))) if plan.get("engagement_id") else None
                    guardian = evaluate(nxt, settings, engagement)
                    if guardian.get("decision") == "auto" and nxt.get("status") == "planned" and nxt.get("kind") in REPLANNABLE_KINDS:
                        result["replan_budget"] = {
                            "iterations": budget["iterations"] + 1,
                            "max_iterations": MAX_REPLAN_ITERATIONS,
                            "seen_digests": (budget["seen_digests"] + [nxt["digest"]])[-MAX_REPLAN_ITERATIONS * 2:],
                        }
                        workspace.add_task_event(task_id, "replan", {"request": objective["next_request"], "plan_id": nxt["id"], "iteration": budget["iterations"] + 1})
                        if task.get("conversation_id"):
                            workspace.add_message(task["conversation_id"], "vortex", f"Objective not fully met. Starting a reviewed follow-up: {objective['next_request']}")
                        workspace.update_task(task_id, plan_id=nxt["id"], state="EXECUTING", result=result)
                        executor.start(nxt, True, nxt["approval_token"], False, settings.get("offline") is True, settings=settings)
                        return report
            if stop_reason:
                result["replan_budget"] = {**budget, "stopped": stop_reason}
                workspace.add_task_event(task_id, "replan_stopped", {"reason": stop_reason})
                workspace.update_task(task_id, state=state, result=result)
        except Exception as exc:
            try:
                workspace.store.append_audit("followup_failed", {"task_id": task_id, "error": str(exc)[:240]})
            except Exception:
                pass
    return report


def stop_all(executor: Any, sessions: Any, workspace: Any | None = None, remote: Any | None = None) -> dict[str, Any]:
    cancelled_ops = 0
    for op_id in list(getattr(executor, "cancel_events", {}) or {}):
        if executor.cancel(op_id):
            cancelled_ops += 1
    killed_sessions = 0
    for session in sessions.list():
        if session.get("status") == "running" and sessions.kill(session["id"]):
            killed_sessions += 1
    try:
        try:
            from backend.models import local_benchmark, orchestrator
        except ImportError:
            from models import local_benchmark, orchestrator
        inferences = orchestrator.cancel_run() + int(local_benchmark.cancel_job())
    except ImportError:
        inferences = 0
    paused = 0
    if workspace:
        for task in workspace.interrupted_tasks():
            workspace.update_task(task["id"], state="PAUSED")
            paused += 1
    remote_closed = 0
    if remote is not None:
        # Authorized remote-desktop sessions hold sockets and bridges of their
        # own; STOP ALL must close them or a "stopped" workbench would keep a
        # live remote desktop open.
        try:
            remote_closed = int(remote.close_all("operator_stop_all").get("remote_sessions_closed", 0))
        except Exception:
            remote_closed = 0
    return {
        "operations_cancelled": cancelled_ops,
        "sessions_killed": killed_sessions,
        "tasks_paused": paused,
        "remote_sessions_closed": remote_closed,
        "local_ai_cancelled": inferences,
    }
