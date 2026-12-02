"""
FastAPI Backend Gateway & Real-Time WebSocket Telemetry Server.
Part of the Adaptive Self-Healing Framework for Quantum Machine Learning (Stage 7).

Exposes:
  - REST endpoints for experiment lifecycle, manual failure injection, and telemetry inspection.
  - Asynchronous background worker for continuous autonomous self-healing training.
  - High-frequency WebSockets broadcasting live quantum metrics, Bloch coordinates,
    anomalies, root-cause diagnosis, digital-twin predictions, bandit decisions, and deployment events.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import json
import math
import os
import re
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set
import numpy as np

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator

# Ensure root directory is on PYTHONPATH
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, PROJECT_ROOT)

# Ensure data directory exists for SQLite and bandit storage
os.makedirs(os.path.join(PROJECT_ROOT, "data"), exist_ok=True)

if TYPE_CHECKING:
    from backend.qml_model import CircuitConfig, FailureType, VQCModel, load_dataset
    from backend.repair_library import CandidateRepair, RepairArm
    from backend.deployment import DeploymentStatus
    from backend.pipeline import PipelineState, PipelineStepResult, SelfHealingPipeline

_ML_LOAD_LOCK = threading.Lock()
_ML_LOADED = False

CircuitConfig: Any = None
FailureType: Any = None
VQCModel: Any = None
load_dataset: Any = None
CandidateRepair: Any = None
RepairArm: Any = None
DeploymentStatus: Any = None
PipelineState: Any = None
PipelineStepResult: Any = None
SelfHealingPipeline: Any = None


def _ensure_ml_loaded() -> None:
    """Lazy-load PennyLane/scikit-learn modules so Uvicorn binds and answers /health immediately."""
    global _ML_LOADED
    global CircuitConfig, FailureType, VQCModel, load_dataset
    global CandidateRepair, RepairArm, DeploymentStatus
    global PipelineState, PipelineStepResult, SelfHealingPipeline

    if _ML_LOADED:
        return
    with _ML_LOAD_LOCK:
        if _ML_LOADED:
            return
        from backend.qml_model import (
            CircuitConfig as _CircuitConfig,
            FailureType as _FailureType,
            VQCModel as _VQCModel,
            load_dataset as _load_dataset,
        )
        from backend.repair_library import (
            CandidateRepair as _CandidateRepair,
            RepairArm as _RepairArm,
        )
        from backend.deployment import DeploymentStatus as _DeploymentStatus
        from backend.pipeline import (
            PipelineState as _PipelineState,
            PipelineStepResult as _PipelineStepResult,
            SelfHealingPipeline as _SelfHealingPipeline,
        )

        CircuitConfig = _CircuitConfig
        FailureType = _FailureType
        VQCModel = _VQCModel
        load_dataset = _load_dataset
        CandidateRepair = _CandidateRepair
        RepairArm = _RepairArm
        DeploymentStatus = _DeploymentStatus
        PipelineState = _PipelineState
        PipelineStepResult = _PipelineStepResult
        SelfHealingPipeline = _SelfHealingPipeline
        _ML_LOADED = True


# ----------------------------------------------------------------------
# Pydantic Schemas
# ----------------------------------------------------------------------

class StartExperimentRequest(BaseModel):
    dataset: str = Field(default="moons", description="Dataset name: 'moons', 'circles', or 'iris'")
    seed: int = Field(default=42, description="Random seed")
    learning_rate: float = Field(default=0.05, ge=1e-4, le=1.0)
    n_layers: int = Field(default=2, ge=1, le=8)
    n_qubits: int = Field(default=2, ge=2, le=4)
    feature_map: str = Field(default="angle")
    optimizer_name: str = Field(default="adam")
    step_delay_ms: int = Field(default=250, ge=0, le=5000, description="Delay between autonomous steps")
    max_steps: int = Field(default=60, ge=1, le=500)
    confidence_threshold: float = Field(default=0.60, ge=0.1, le=1.0, description="Diagnosis confidence threshold")
    validation_window: int = Field(default=3, ge=1, le=10, description="Repair validation window steps")
    oscillation_window: int = Field(default=4, ge=1, le=10, description="Safety filter anti-oscillation window")


class InjectFailureRequest(BaseModel):
    failure_type: str = Field(description="One of the 6 FailureTypes")
    severity: float = Field(default=1.0, ge=0.1, le=5.0)


class SimulateTwinRequest(BaseModel):
    repair_arm: Optional[str] = Field(default=None, description="One of the 6 RepairArms")
    arm: Optional[str] = Field(default=None, description="Alias for repair_arm")
    horizon: int = Field(default=3, description="Simulation horizon")

    @model_validator(mode="before")
    @classmethod
    def resolve_arm(cls, data: Any) -> Any:
        if isinstance(data, dict):
            val = data.get("repair_arm") or data.get("arm")
            if val:
                data["repair_arm"] = val
        return data


class TriggerRepairRequest(BaseModel):
    repair_arm: Optional[str] = Field(default=None, description="One of the 6 RepairArms")
    arm: Optional[str] = Field(default=None, description="Alias for repair_arm")

    @model_validator(mode="before")
    @classmethod
    def resolve_arm(cls, data: Any) -> Any:
        if isinstance(data, dict):
            val = data.get("repair_arm") or data.get("arm")
            if val:
                data["repair_arm"] = val
        return data


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str = "1.0.0"
    framework: str = "PennyLane 0.45.1"
    timestamp: float = Field(default_factory=time.time)


# ----------------------------------------------------------------------
# Global Application & Pipeline State Manager
# ----------------------------------------------------------------------

def json_safe(obj: Any) -> Any:
    """Make a payload strictly JSON-compliant: NaN/Inf become null and NumPy scalars/arrays become
    plain Python values. (A diverged model produces NaN losses; json.dumps would otherwise raise
    and break the step endpoint and the WebSocket stream.)"""
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return json_safe(obj.tolist())
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return f if math.isfinite(f) else None
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    return obj


class LabSession:
    """One visitor's lab: pipeline instance, background runner and WebSocket connections.

    Every visitor gets their own LabSession (see SessionRegistry), so one person's start, reset or
    injected fault never affects another person's run. The failure memory (SQLite) and the bandit
    posteriors are deliberately shared: they are the system's accumulated experience.
    """

    def __init__(self, session_id: str = "default"):
        self.session_id = session_id
        self.last_used = time.monotonic()
        self.pipeline: Optional[SelfHealingPipeline] = None
        self.model: Optional[VQCModel] = None
        self.X_train: Optional[Any] = None
        self.y_train: Optional[Any] = None
        self.X_val: Optional[Any] = None
        self.y_val: Optional[Any] = None

        self.is_running = False
        self.step_delay_ms = 250
        self.max_steps = 60
        self.runner_task: Optional[asyncio.Task] = None

        self.active_connections: Set[WebSocket] = set()
        self.telemetry_history: List[Dict[str, Any]] = []
        self._init_lock = threading.Lock()

    def ensure_initialized(self) -> None:
        """Lazily initialize the default experiment once ML modules are ready."""
        if self.pipeline is not None and self.model is not None:
            return
        with self._init_lock:
            if self.pipeline is None or self.model is None:
                self.initialize_experiment(StartExperimentRequest())

    def initialize_experiment(self, req: StartExperimentRequest) -> None:
        """Initialize or reset the QML model, dataset, and self-healing pipeline."""
        _ensure_ml_loaded()
        X_tr, y_tr, X_v, y_v = load_dataset(req.dataset, seed=req.seed)
        self.X_train, self.y_train, self.X_val, self.y_val = X_tr, y_tr, X_v, y_v

        config = CircuitConfig(
            n_qubits=req.n_qubits,
            n_layers=req.n_layers,
            feature_map=req.feature_map,
            ansatz_type="basic_entangling",
            optimizer_name=req.optimizer_name,
            learning_rate=req.learning_rate,
            seed=req.seed,
        )
        self.model = VQCModel(config)
        self.pipeline = SelfHealingPipeline(
            model=self.model,
            experiment_id=f"exp_{req.dataset}_{int(time.time())}",
            memory_db_path=os.path.join(PROJECT_ROOT, "data", "api_failure_memory.db"),
            bandit_storage_path=os.path.join(PROJECT_ROOT, "data", "api_bandit_posteriors.json"),
            confidence_threshold=req.confidence_threshold,
            validation_window=req.validation_window,
            oscillation_window=req.oscillation_window,
            seed=req.seed,
        )
        self.step_delay_ms = req.step_delay_ms
        self.max_steps = req.max_steps
        self.telemetry_history.clear()

    async def connect_client(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections.add(websocket)

    def disconnect_client(self, websocket: WebSocket) -> None:
        self.active_connections.discard(websocket)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        """Safely broadcast a JSON event to all connected WebSocket clients."""
        if not self.active_connections:
            return

        dead_connections = set()
        msg_text = json.dumps(json_safe(message), allow_nan=False)
        for client in self.active_connections:
            try:
                await client.send_text(msg_text)
            except Exception:
                dead_connections.add(client)

        for dead in dead_connections:
            self.active_connections.discard(dead)

    def execute_single_step(self) -> Dict[str, Any]:
        """Execute one autonomous cycle of the pipeline and format payload."""
        if self.pipeline is None:
            raise RuntimeError("Pipeline not initialized")

        res: PipelineStepResult = self.pipeline.step(
            self.X_train, self.y_train, self.X_val, self.y_val
        )

        bloch = self.model.get_bloch_coordinates()

        payload = {
            "step": res.step,
            "timestamp": time.time(),
            "state": res.state.value,
            "loss": float(res.metrics.loss),
            "val_loss": float(res.metrics.val_loss),
            "accuracy": float(res.metrics.accuracy),
            "val_accuracy": float(res.metrics.val_accuracy),
            "gradient_norm": float(res.metrics.gradient_norm),
            "gradient_variance": float(res.metrics.gradient_variance),
            "parameter_velocity": float(res.metrics.parameter_velocity),
            "learning_rate": float(res.metrics.learning_rate),
            "circuit_depth": int(res.metrics.circuit_depth),
            "optimizer_name": self.model.config.optimizer_name,
            "feature_map": self.model.config.feature_map,
            "bloch": bloch,
            "anomalies": [a.failure_type.value for a in res.anomalies],
            "diagnosis": None,
            "bandit_decision": None,
            "twin_prediction": None,
            "deployment": None,
            "evaluation": None,
            "events": [{"state": e.state.value, "message": e.message} for e in res.events],
        }

        if res.diagnosis:
            payload["diagnosis"] = {
                "primary_cause": res.diagnosis.primary_cause.value if res.diagnosis.primary_cause else None,
                "confidence": float(res.diagnosis.confidence),
                "probabilities": res.diagnosis.probabilities,
                "confidence_gate_cleared": bool(res.diagnosis.confidence_gate_cleared),
                "supporting_evidence": res.diagnosis.supporting_evidence,
            }

        if res.bandit_decision:
            payload["bandit_decision"] = {
                "selected_arm": res.bandit_decision.selected_arm.value,
                "sampled_reward": float(res.bandit_decision.sampled_reward),
                "expected_reward": float(res.bandit_decision.expected_reward),
                "eligible_arms": [a.value for a in res.bandit_decision.eligible_arms],
                "decision_mode": res.bandit_decision.decision_mode,
            }

        if res.deployment_record:
            payload["deployment"] = {
                "deployment_id": res.deployment_record.deployment_id,
                "repair_arm": res.deployment_record.repair_arm.value,
                "status": res.deployment_record.status.value,
                "rollback_reason": res.deployment_record.rollback_reason,
                "loss_pre": float(res.deployment_record.loss_pre),
                "loss_post": float(res.deployment_record.loss_post),
            }

        if res.evaluation:
            payload["evaluation"] = {
                "evaluation_id": res.evaluation.evaluation_id,
                "actual_reward": float(res.evaluation.actual_reward),
                "predicted_reward": float(res.evaluation.predicted_reward),
                "prediction_error": float(res.evaluation.prediction_error),
                "was_rolled_back": bool(res.evaluation.was_rolled_back),
                "components": res.evaluation.components,
            }

        if getattr(res, "twin_prediction", None):
            pred = res.twin_prediction
            payload["twin_prediction"] = {
                "arm": pred.arm.value if hasattr(pred.arm, "value") else str(pred.arm),
                "horizon": int(pred.horizon),
                "initial_loss": float(pred.initial_loss),
                "predicted_loss_final": float(pred.predicted_loss_final),
                "predicted_loss_delta": float(pred.predicted_loss_delta),
                "normalized_predicted_delta": float(pred.normalized_predicted_delta),
                "proxy_loss_trajectory": [float(v) for v in pred.proxy_loss_trajectory],
                "proxy_stability": float(pred.proxy_stability),
                "proxy_grad_variance": float(pred.proxy_grad_variance),
                "circuit_evaluations": int(pred.circuit_evaluations),
                "is_viable": bool(pred.is_viable),
                "rejection_reason": pred.rejection_reason,
            }

        payload = json_safe(payload)
        self.telemetry_history.append(payload)
        return payload

    async def run_training_loop(self) -> None:
        """Asynchronous autonomous training worker."""
        try:
            def _validating() -> bool:
                dep = self.pipeline.deployment_mgr.active_deployment if self.pipeline else None
                return dep is not None and getattr(dep.status, "value", str(dep.status)) == "VALIDATING"

            # Finish an in-flight validation window before stopping, so a run never ends with a
            # dangling, never-committed/never-rolled-back deployment (bounded overrun).
            hard_cap = self.max_steps + 10
            while self.is_running and self.pipeline and (
                self.pipeline.step_count < self.max_steps
                or (_validating() and self.pipeline.step_count < hard_cap)
            ):
                payload = self.execute_single_step()
                await self.broadcast({"type": "step_telemetry", "payload": payload})
                if self.step_delay_ms > 0:
                    await asyncio.sleep(self.step_delay_ms / 1000.0)
        except asyncio.CancelledError:
            pass
        finally:
            self.is_running = False
            await self.broadcast({"type": "training_stopped", "payload": {"final_step": self.pipeline.step_count if self.pipeline else 0}})


# Backwards-compatible name (tests and tools import it)
GlobalStateManager = LabSession

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_SESSIONS = int(os.environ.get("LAB_MAX_SESSIONS", "16"))
MAX_RUNNING = int(os.environ.get("LAB_MAX_RUNNING", "6"))
IDLE_TTL_S = float(os.environ.get("LAB_IDLE_TTL_S", "1800"))


class SessionRegistry:
    """Per-visitor lab sessions with an upper bound and idle expiry (protects a small server)."""

    def __init__(self, default: LabSession):
        self.sessions: Dict[str, LabSession] = {"default": default}

    def _evict_one(self) -> None:
        candidates = [x for k, x in self.sessions.items() if k != "default"]
        if not candidates:
            return
        # prefer sessions that are neither running nor being watched, then least recently used
        candidates.sort(key=lambda x: (x.is_running or bool(x.active_connections), x.last_used))
        self.drop(candidates[0].session_id)

    def drop(self, session_id: str) -> None:
        sess = self.sessions.pop(session_id, None)
        if sess is None:
            return
        sess.is_running = False
        if sess.runner_task and not sess.runner_task.done():
            sess.runner_task.cancel()

    def get(self, session_id: Optional[str]) -> LabSession:
        sid = session_id if (session_id and SESSION_ID_RE.match(session_id)) else "default"
        sess = self.sessions.get(sid)
        if sess is None:
            while len(self.sessions) >= MAX_SESSIONS + 1:  # +1: the default session
                self._evict_one()
            sess = LabSession(sid)
            sess.initialize_experiment(StartExperimentRequest())
            self.sessions[sid] = sess
        else:
            sess.ensure_initialized()
        sess.last_used = time.monotonic()
        return sess

    def running_count(self) -> int:
        return sum(1 for x in self.sessions.values() if x.is_running)

    def expire_idle(self) -> int:
        now = time.monotonic()
        stale = [k for k, x in self.sessions.items()
                 if k != "default" and not x.active_connections and now - x.last_used > IDLE_TTL_S]
        for k in stale:
            self.drop(k)
        return len(stale)


state_mgr = LabSession("default")
sessions = SessionRegistry(state_mgr)


def lab_session(x_lab_session: Optional[str] = Header(default=None)) -> LabSession:
    """FastAPI dependency: the caller's own lab session (X-Lab-Session header)."""
    return sessions.get(x_lab_session)


def ensure_capacity(s: LabSession) -> None:
    if not s.is_running and sessions.running_count() >= MAX_RUNNING:
        raise HTTPException(status_code=429, detail="The lab is busy right now. Please try again in a minute.")


# ----------------------------------------------------------------------
# Lifespan and Application Initialization
# ----------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Warm up heavy ML/QML modules in the background so /health responds immediately on cold boot.
    warmup_task = asyncio.create_task(asyncio.to_thread(state_mgr.ensure_initialized))

    async def janitor():
        while True:
            await asyncio.sleep(60)
            sessions.expire_idle()

    janitor_task = asyncio.create_task(janitor())
    yield
    janitor_task.cancel()
    if not warmup_task.done():
        warmup_task.cancel()
    # Gracefully stop runners on shutdown
    for sess in list(sessions.sessions.values()):
        if sess.runner_task and not sess.runner_task.done():
            sess.runner_task.cancel()


app = FastAPI(
    title="Adaptive Self-Healing Quantum Machine Learning API",
    description="Full-stack REST and WebSocket interface for autonomous VQC training and self-healing.",
    version="1.0.0",
    lifespan=lifespan,
)

# Enable CORS for Next.js frontend across Vercel and local development environments
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://adaptive-self-healing-framework-for.vercel.app",
        "https://adaptive-self-healing-framework-for-quar.vercel.app",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ----------------------------------------------------------------------
# REST Endpoints
# ----------------------------------------------------------------------

@app.get("/")
@app.get("/api")
@app.get("/api/")
def get_root(request: Request):
    """Root landing info endpoint, supporting both JSON API and interactive HTML gateway."""
    accept = request.headers.get("accept", "")
    if "text/html" in accept and "application/json" not in accept:
        html_content = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Adaptive Self-Healing Quantum ML Gateway</title>
  <style>
    :root {
      --bg: #0C0D0E;
      --surface: #141618;
      --border: #22262A;
      --text-pri: #F5F4F0;
      --text-sec: #8E9296;
      --accent: #D97736;
      --emerald: #34D399;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background-color: var(--bg);
      color: var(--text-pri);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Helvetica Neue", sans-serif;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      padding: 24px;
      line-height: 1.5;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 40px;
      max-width: 680px;
      width: 100%;
      box-shadow: 0 20px 40px rgba(0,0,0,0.5);
    }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 12px;
      border-radius: 999px;
      background: rgba(52, 211, 153, 0.1);
      border: 1px solid rgba(52, 211, 153, 0.3);
      color: var(--emerald);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.05em;
      margin-bottom: 20px;
    }
    .dot {
      width: 7px;
      height: 7px;
      background: var(--emerald);
      border-radius: 50%;
      box-shadow: 0 0 8px var(--emerald);
    }
    h1 {
      font-size: 24px;
      font-weight: 700;
      letter-spacing: -0.02em;
      margin-bottom: 8px;
      line-height: 1.25;
    }
    p.desc {
      color: var(--text-sec);
      font-size: 14px;
      margin-bottom: 28px;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 12px;
      margin-bottom: 28px;
    }
    .btn {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 14px 18px;
      border-radius: 12px;
      background: #1A1D20;
      border: 1px solid var(--border);
      color: var(--text-pri);
      text-decoration: none;
      font-size: 13px;
      font-weight: 500;
      transition: all 0.15s ease;
    }
    .btn:hover {
      background: #22262B;
      border-color: #353B42;
      transform: translateY(-1px);
    }
    .btn.primary {
      background: var(--accent);
      border-color: var(--accent);
      color: #FFFFFF;
      font-weight: 600;
      grid-column: 1 / -1;
    }
    .btn.primary:hover {
      background: #E58744;
      border-color: #E58744;
    }
    .code-box {
      background: #090A0B;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 16px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      color: #9CA3AF;
      overflow-x: auto;
    }
    .code-box span.hi { color: var(--emerald); }
    footer {
      margin-top: 24px;
      font-size: 11px;
      color: var(--text-sec);
      text-align: center;
      font-family: ui-monospace, monospace;
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">
      <div class="dot"></div>
      GATEWAY ONLINE &bull; PENNYLANE 0.45.1
    </div>
    <h1>Adaptive Self-Healing Quantum ML Gateway</h1>
    <p class="desc">
      High-frequency telemetry server and autonomous closed-loop MAPE-K orchestration engine for Variational Quantum Classifiers.
    </p>

    <div class="grid">
      <a href="https://adaptive-self-healing-framework-for.vercel.app/" class="btn primary">
        <span>Launch Web Research Platform</span>
        <span>&rarr;</span>
      </a>
      <a href="/docs" class="btn">
        <span>Interactive API Documentation</span>
        <span style="color:var(--text-sec);">&nearr;</span>
      </a>
      <a href="/api/health" class="btn">
        <span>System Diagnostics (/health)</span>
        <span style="color:var(--text-sec);">&nearr;</span>
      </a>
      <a href="/api/experiment/status" class="btn">
        <span>Live Experiment Status</span>
        <span style="color:var(--text-sec);">&nearr;</span>
      </a>
      <a href="/api/benchmarks/summary" class="btn">
        <span>Stage 8 Empirical Benchmarks</span>
        <span style="color:var(--text-sec);">&nearr;</span>
      </a>
    </div>

    <div class="code-box">
      <span class="hi"># Real-time WebSocket Telemetry:</span><br>
      wss://qml-backend-nczx.onrender.com/ws/telemetry<br><br>
      <span class="hi"># Check Status via curl:</span><br>
      curl https://qml-backend-nczx.onrender.com/api/experiment/status
    </div>
  </div>
  <footer>
    Autonomous Self-Healing VQC Platform &bull; Open Source Under MIT License
  </footer>
</body>
</html>"""
        return HTMLResponse(content=html_content)

    return {
        "service": "Adaptive Self-Healing Quantum ML Gateway",
        "status": "online",
        "version": "1.0.0",
        "framework": "PennyLane 0.45.1",
        "documentation": "/docs",
        "health": "/health",
        "frontend": "https://adaptive-self-healing-framework-for.vercel.app/"
    }


@app.get("/health", response_model=HealthResponse)
@app.get("/api/health", response_model=HealthResponse)
def get_health():
    """System health status and framework verification."""
    return HealthResponse()


@app.head("/", include_in_schema=False)
@app.head("/api", include_in_schema=False)
@app.head("/api/", include_in_schema=False)
@app.head("/health", include_in_schema=False)
@app.head("/api/health", include_in_schema=False)
def head_health():
    """Lightweight HEAD probe for uptime monitors and external cron services (e.g., cron-job.org)."""
    return Response(status_code=200, media_type="application/json")


@app.get("/api/experiment/status")
def get_experiment_status(s: LabSession = Depends(lab_session)):
    """Current experiment configuration, running state, and latest step."""
    if not s.pipeline or not s.model:
        return {"status": "NOT_INITIALIZED"}

    latest = s.telemetry_history[-1] if s.telemetry_history else None
    return {
        "is_running": s.is_running,
        "step_count": s.pipeline.step_count,
        "max_steps": s.max_steps,
        "pipeline_state": s.pipeline.state.value,
        "config": asdict(s.model.config),
        "latest_telemetry": latest,
    }


@app.post("/api/experiment/start")
async def start_experiment(req: StartExperimentRequest, s: LabSession = Depends(lab_session)):
    """Start autonomous training loop in the background."""
    if s.is_running:
        return {"status": "ALREADY_RUNNING", "message": "Training loop is already active."}
    ensure_capacity(s)

    # If new configuration or reset requested, initialize
    s.initialize_experiment(req)
    s.is_running = True
    s.runner_task = asyncio.create_task(s.run_training_loop())

    await s.broadcast({"type": "training_started", "payload": {"config": asdict(s.model.config)}})
    return {"status": "STARTED", "experiment_id": s.pipeline.experiment_id}


@app.post("/api/experiment/stop")
async def stop_experiment(s: LabSession = Depends(lab_session)):
    """Pause or stop the autonomous background training loop."""
    if s.is_running and s.runner_task:
        s.is_running = False
        s.runner_task.cancel()
        await s.broadcast({"type": "training_stopped", "payload": {"step": s.pipeline.step_count if s.pipeline else 0}})
        return {"status": "STOPPED"}
    return {"status": "IDLE"}


@app.post("/api/experiment/pause")
async def pause_experiment(s: LabSession = Depends(lab_session)):
    """Pause autonomous training loop cleanly without resetting state."""
    if s.is_running and s.runner_task:
        s.is_running = False
        s.runner_task.cancel()
        step = s.pipeline.step_count if s.pipeline else 0
        await s.broadcast({"type": "training_paused", "payload": {"step": step}})
        return {"status": "PAUSED", "step": step}
    return {"status": "NOT_RUNNING"}


@app.post("/api/experiment/resume")
async def resume_experiment(s: LabSession = Depends(lab_session)):
    """Resume autonomous background training worker from current step."""
    if s.is_running:
        return {"status": "ALREADY_RUNNING"}
    if not s.pipeline:
        raise HTTPException(status_code=400, detail="Experiment not initialized")
    ensure_capacity(s)
    s.is_running = True
    s.runner_task = asyncio.create_task(s.run_training_loop())
    step = s.pipeline.step_count
    await s.broadcast({"type": "training_resumed", "payload": {"step": step}})
    return {"status": "RESUMED", "step": step}


@app.post("/api/experiment/simulate-twin")
async def simulate_twin(req: SimulateTwinRequest, s: LabSession = Depends(lab_session)):
    """Run an isolated H=3 forward simulation in the Digital Twin sandbox without mutating model weights."""
    if not s.pipeline or not s.model:
        raise HTTPException(status_code=400, detail="Model not initialized")
    try:
        arm = RepairArm(req.repair_arm)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid arm: {req.repair_arm}. Must be one of {[a.value for a in RepairArm]}"
        )
    
    candidates = s.pipeline.repair_lib.generate_candidate_repairs(s.model.get_state(), all_arms=True)
    cand = next((c for c in candidates if c.arm == arm), None)
    if not cand:
        raise HTTPException(status_code=400, detail=f"Candidate repair for arm {arm.value} not available")
    
    pred = s.pipeline.digital_twin.simulate_candidate(
        s.model,
        cand,
        s.X_val,
        s.y_val,
    )
    data = {
        "arm": pred.arm.value,
        "horizon": int(pred.horizon),
        "initial_loss": float(pred.initial_loss),
        "predicted_loss_final": float(pred.predicted_loss_final),
        "predicted_loss_delta": float(pred.predicted_loss_delta),
        "normalized_predicted_delta": float(pred.normalized_predicted_delta),
        "proxy_loss_trajectory": [float(v) for v in pred.proxy_loss_trajectory],
        "proxy_stability": float(pred.proxy_stability),
        "proxy_grad_variance": float(pred.proxy_grad_variance),
        "circuit_evaluations": int(pred.circuit_evaluations),
        "is_viable": bool(pred.is_viable),
        "rejection_reason": pred.rejection_reason,
    }
    await s.broadcast({"type": "twin_simulated", "payload": data})
    return data


@app.post("/api/experiment/trigger-repair")
async def trigger_repair(req: TriggerRepairRequest, s: LabSession = Depends(lab_session)):
    """Manually trigger deployment of a candidate repair through safety filtering and atomic validation."""
    if not s.pipeline or not s.model:
        raise HTTPException(status_code=400, detail="Model not initialized")
    try:
        arm = RepairArm(req.repair_arm)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid arm: {req.repair_arm}. Must be one of {[a.value for a in RepairArm]}"
        )
    
    candidates = s.pipeline.repair_lib.generate_candidate_repairs(s.model.get_state(), all_arms=True)
    cand = next((c for c in candidates if c.arm == arm), None)
    if not cand:
        raise HTTPException(status_code=400, detail=f"Candidate repair for arm {arm.value} not available")
    
    # Check safety filter
    decisions = s.pipeline.safety_filter.filter_candidates([cand], s.model.get_state())
    decision = decisions[0] if decisions else None
    if decision and not decision.is_safe:
        return {"status": "BLOCKED_BY_SAFETY_FILTER", "reason": decision.rejection_reason}
    
    # Snapshot checkpoint & deploy
    latest = s.telemetry_history[-1] if s.telemetry_history else None
    cur_loss = float(latest["loss"]) if latest else 0.693
    cur_val_loss = float(latest["val_loss"]) if latest else 0.693
    cur_acc = float(latest["accuracy"]) if latest else 0.50
    cur_val_acc = float(latest["val_accuracy"]) if latest else 0.50
    cur_grad_norm = float(latest["gradient_norm"]) if latest else 0.05

    ckpt = s.pipeline.deployment_mgr.create_checkpoint(
        model=s.model,
        experiment_id=s.pipeline.experiment_id,
        step=s.pipeline.step_count,
        loss=cur_loss,
        val_loss=cur_val_loss,
        accuracy=cur_acc,
        val_accuracy=cur_val_acc,
        grad_norm=cur_grad_norm,
    )
    record = s.pipeline.deployment_mgr.deploy_repair(s.model, cand, ckpt)
    s.pipeline.state = PipelineState.VALIDATING_REPAIR
    s.pipeline.is_recovering = True
    
    dep_data = {
        "deployment_id": record.deployment_id,
        "repair_arm": record.repair_arm.value,
        "status": record.status.value,
        "loss_pre": float(record.loss_pre),
    }
    await s.broadcast({"type": "repair_deployed", "payload": dep_data})
    return {"status": "DEPLOYED", "deployment": dep_data}


@app.post("/api/experiment/commit")
async def commit_active_repair(s: LabSession = Depends(lab_session)):
    """Manually commit active repair during validation."""
    if not s.pipeline or not s.pipeline.deployment_mgr.active_deployment:
        raise HTTPException(status_code=400, detail="No active deployment to commit")
    dep = s.pipeline.deployment_mgr.finalize_deployment(s.model)
    eval_rec = s.pipeline._finalize_recovery(dep, was_rolled_back=False)
    s.pipeline.state = PipelineState.COMMITTED
    s.pipeline.is_recovering = False
    payload = {
        "status": "COMMITTED",
        "reward": float(eval_rec.actual_reward),
        "deployment_id": dep.deployment_id,
    }
    await s.broadcast({"type": "repair_committed", "payload": payload})
    return payload


@app.post("/api/experiment/rollback")
async def rollback_active_repair(s: LabSession = Depends(lab_session)):
    """Manually rollback active repair during validation."""
    if not s.pipeline or not s.pipeline.deployment_mgr.active_deployment:
        raise HTTPException(status_code=400, detail="No active deployment to rollback")
    dep = s.pipeline.deployment_mgr.force_rollback(s.model, reason="Manual user rollback request")
    eval_rec = s.pipeline._finalize_recovery(dep, was_rolled_back=True)
    s.pipeline.state = PipelineState.ROLLED_BACK
    s.pipeline.is_recovering = False
    payload = {
        "status": "ROLLED_BACK",
        "reason": dep.rollback_reason,
        "reward": float(eval_rec.actual_reward),
        "deployment_id": dep.deployment_id,
    }
    await s.broadcast({"type": "repair_rolled_back", "payload": payload})
    return payload


@app.post("/api/experiment/step")
async def step_experiment(s: LabSession = Depends(lab_session)):
    """Execute exactly one step synchronously and broadcast telemetry."""
    if not s.pipeline:
        raise HTTPException(status_code=400, detail="Experiment not initialized")

    payload = s.execute_single_step()
    await s.broadcast({"type": "step_telemetry", "payload": payload})
    return payload


@app.post("/api/experiment/reset")
async def reset_experiment(req: Optional[StartExperimentRequest] = None, s: LabSession = Depends(lab_session)):
    """Reset model, optimizer, memory, and pipeline to step 0."""
    if s.is_running and s.runner_task:
        s.is_running = False
        s.runner_task.cancel()

    r = req or StartExperimentRequest()
    s.initialize_experiment(r)
    await s.broadcast({"type": "experiment_reset", "payload": {}})
    return {"status": "RESET", "step": 0}


@app.post("/api/experiment/inject-failure")
async def inject_failure(req: InjectFailureRequest, s: LabSession = Depends(lab_session)):
    """Inject a controlled synthetic failure into the live running model."""
    if not s.model:
        raise HTTPException(status_code=400, detail="Model not initialized")

    try:
        ft = FailureType(req.failure_type)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid failure type. Must be one of {[f.value for f in FailureType]}")

    report = s.model.inject_failure(ft, severity=req.severity)
    await s.broadcast({"type": "failure_injected", "payload": report})
    return {"status": "INJECTED", "report": report}


@app.get("/api/telemetry/history")
def get_telemetry_history(s: LabSession = Depends(lab_session)):
    """Return complete time-series history of training telemetry."""
    return {"count": len(s.telemetry_history), "history": s.telemetry_history}


@app.get("/api/bandit/posteriors")
def get_bandit_posteriors(s: LabSession = Depends(lab_session)):
    """Inspect current Bayesian linear regression posteriors for all 6 locked arms."""
    if not s.pipeline:
        raise HTTPException(status_code=400, detail="Pipeline not initialized")

    res = {}
    for arm, post in s.pipeline.bandit.posteriors.items():
        res[arm.value] = {
            "update_count": post.update_count,
            "mu": post.mu.tolist(),
            "mu_norm": float(np.linalg.norm(post.mu)),
            "diag_cov": np.diag(post.B_inv).tolist(),
        }
    return res


@app.get("/api/memory/episodes")
def get_memory_episodes(s: LabSession = Depends(lab_session)):
    """Query persistent SQLite failure memory repository (DEF-007)."""
    if not s.pipeline:
        raise HTTPException(status_code=400, detail="Pipeline not initialized")

    count = s.pipeline.memory.count()
    # Retrieve recent episodes chronologically without dummy vectors
    recent_episodes = s.pipeline.memory.get_recent_episodes(limit=20)

    episodes = []
    for ep in recent_episodes:
        episodes.append({
            "episode_id": ep.episode_id,
            "iso_timestamp": ep.iso_timestamp,
            "diagnosed_cause": ep.diagnosed_cause,
            "confidence": ep.diagnosis_confidence,
            "selected_repair": ep.selected_repair,
            "loss_before": ep.loss_before,
            "loss_after": ep.loss_after,
            "loss_improvement": ep.loss_improvement,
            "reward": ep.reward,
            "status": ep.status,
        })
    return {"total_count": count, "episodes": episodes}


@app.get("/api/benchmarks/summary")
def get_benchmarks_summary():
    """Return verified frozen Stage 8 empirical evaluation summary data."""
    calib_path = os.path.join(PROJECT_ROOT, "benchmark_results", "calibration_n300_results.json")
    policy_path = os.path.join(PROJECT_ROOT, "benchmark_results", "policy_regret_benchmark.json")
    ablation_path = os.path.join(PROJECT_ROOT, "benchmark_results", "ablation_study_results.json")
    per_class_path = os.path.join(PROJECT_ROOT, "benchmark_results", "per_class_performance.json")
    
    out: Dict[str, Any] = {}
    if os.path.exists(calib_path):
        try:
            with open(calib_path, "r", encoding="utf-8") as f:
                d = json.load(f)
                out["calibration"] = d.get("test_split_metrics", {})
        except Exception:
            pass
    if os.path.exists(policy_path):
        try:
            with open(policy_path, "r", encoding="utf-8") as f:
                d = json.load(f)
                out["policy_regret"] = d.get("summary", {})
        except Exception:
            pass
    if os.path.exists(ablation_path):
        try:
            with open(ablation_path, "r", encoding="utf-8") as f:
                d = json.load(f)
                out["ablation"] = d.get("summary", {})
        except Exception:
            pass
    if os.path.exists(per_class_path):
        try:
            with open(per_class_path, "r", encoding="utf-8") as f:
                d = json.load(f)
                out["per_class"] = d.get("classification_report", d.get("per_class_recovery_rates", {}))
        except Exception:
            pass

    def _sanitize_nan(val: Any) -> Any:
        if isinstance(val, float):
            if np.isnan(val) or np.isinf(val):
                return None
            return val
        elif isinstance(val, dict):
            return {k: _sanitize_nan(v) for k, v in val.items()}
        elif isinstance(val, list):
            return [_sanitize_nan(v) for v in val]
        return val

    return _sanitize_nan(out)


# ----------------------------------------------------------------------
# WebSocket Telemetry Stream
# ----------------------------------------------------------------------

@app.websocket("/ws/telemetry")
async def websocket_telemetry_endpoint(websocket: WebSocket):
    """
    Real-time bidirectional WebSocket stream.
    Broadcasts step metrics, Bloch coordinates, diagnosis, digital twin,
    bandit actions, and recovery events.
    """
    s = sessions.get(websocket.query_params.get("session"))
    await s.connect_client(websocket)
    # Send welcome handshake with initial state and full history
    try:
        await websocket.send_text(json.dumps(json_safe({
            "type": "connection_established",
            "payload": {
                "step_count": s.pipeline.step_count if s.pipeline else 0,
                "is_running": s.is_running,
                "history": s.telemetry_history,
                "bloch": s.model.get_bloch_coordinates() if s.model else None,
            }
        })))

        # Keep connection alive and accept incoming command messages
        while True:
            data_text = await websocket.receive_text()
            try:
                cmd = json.loads(data_text)
                action = cmd.get("action")
                if action == "step":
                    payload = s.execute_single_step()
                    await s.broadcast({"type": "step_telemetry", "payload": payload})
                elif action == "pause":
                    s.is_running = False
                    await s.broadcast({"type": "training_stopped", "payload": {}})
            except Exception:
                pass  # Ignore malformed client command messages safely
    except WebSocketDisconnect:
        s.disconnect_client(websocket)
    except Exception:
        s.disconnect_client(websocket)
