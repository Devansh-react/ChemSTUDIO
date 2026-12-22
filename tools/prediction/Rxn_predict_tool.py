import math
import os
from datetime import datetime
from typing import Any, Dict, Mapping, Optional

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from Config.settings import Settings
from Config.settings import get_settings as _settings_getter
from tools.chemistry.reagent_resolver import (
    build_model_reactants,
    collect_reagent_smiles,
)
from tools.prediction.candidate_validator import validate_candidates
from tools.prediction.reaction_t5v2_adapter import (
    PredictionAPIError,
    PredictionConnectionError,
    PredictionTimeoutError,
    ReactionT5v2Adapter,
    ReactionT5v2ConfigurationError,
    ReactionT5v2HTTPError,
    ReactionT5v2ResponseError,
    format_conditions_as_reagent,
    resolve_reaction_t5v2_endpoint,
)

# Keep a module attribute so existing tests/callers can patch get_settings.
get_settings = _settings_getter

# Load .env for legacy MODEL_* compatibility, consistent with the rest of the
# application. The retired Modal host is still refused below.
load_dotenv()


def resolve_legacy_model_endpoint() -> str:
    """Return an explicitly configured legacy endpoint, or an empty string.

    The legacy single-product endpoint (``/predict``) is supported only when
    explicitly configured through ``MODEL_ENDPOINT`` or a Settings override.
    The retired Modal deployment is refused so an old ``.env`` value cannot
    silently redirect prediction or health traffic.
    """
    try:
        settings = get_settings()
    except Exception:
        settings = None
    raw = (
        os.getenv("MODEL_ENDPOINT")
        or getattr(settings, "model_endpoint", "")
        or ""
    )
    endpoint = str(raw).strip().rstrip("/")
    if "modal.run" in endpoint.lower():
        return ""
    return endpoint


_CONDITION_FIELDS = (
    "temperature",
    "pressure",
    "solvent",
    "catalyst",
    "time",
    "reagent",
    "reagents",
    "oxidant",
    "reducing_agent",
)


class ReactionPredictor:
    """
    ChemStudio Reaction Prediction Tool

    Compatibility boundary between the workflow and the deployed prediction
    service. When ``REACTION_T5V2_ENDPOINT`` is configured, requests are routed
    through :class:`ReactionT5v2Adapter` to ``POST /predict/forward``. An
    explicitly configured legacy ``MODEL_ENDPOINT`` (never the old Modal
    default) is still supported for backward compatibility.

    Responsibilities
    ----------------
    ✓ Build prediction payload
    ✓ Call deployed model API
    ✓ Parse API response
    ✓ Validate candidates chemically (RDKit parsing, canonicalization,
      reactant duplicate detection)
    ✓ Canonicalize and deduplicate candidate products
    ✓ Select the best chemically valid candidate
    ✓ Return standardized prediction object

    Does NOT
    --------
    ✗ Introduce carbon-count or atom-count rejection rules
    ✗ Implement ProductRanker or dynamic ranking
    ✗ Explain mechanisms
    ✗ Retrieve literature
    """

    def __init__(self, request: Dict[str, Any]):

        self.request = request

        self.model_name = os.getenv(
            "MODEL_NAME", "ChemStudio Reaction Predictor"
        )
        self.model_version = os.getenv("MODEL_VERSION", "1.0")

        # Filled by build_model_input(); surfaced in prediction metadata so
        # the verifier can apply the same atom budget the model saw.
        self.model_reactants: str | None = None
        self.resolved_reagents: list[str] = []

        self.t5v2_endpoint = self._resolve_t5v2_endpoint()
        self.mode = "t5v2" if self.t5v2_endpoint else "legacy"
        self.adapter: Optional[ReactionT5v2Adapter] = None

        if self.mode == "t5v2":
            self.adapter = ReactionT5v2Adapter(endpoint=self.t5v2_endpoint)
            self.base_url = self.adapter.endpoint
            self.predict_endpoint = self.adapter.predict_endpoint
            self.health_url = self.adapter.health_url
            self.timeout = self.adapter.timeout
            self.session = self.adapter.session
            self.health_session = self.adapter.health_session
            self._initial_session = self.session
            self._initial_health_session = self.health_session
            return

        self.base_url = self._resolve_legacy_endpoint()

        if not self.base_url:
            raise ValueError(
                "REACTION_T5V2_ENDPOINT is not configured and "
                "MODEL_ENDPOINT not found."
            )

        self.timeout = int(os.getenv("MODEL_TIMEOUT", "60"))

        self.session = requests.Session()
        retry_policy = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST"}),
        )
        adapter = HTTPAdapter(max_retries=retry_policy)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

        # Health checks should fail fast instead of multiplying timeouts.
        self.health_session = requests.Session()
        health_adapter = HTTPAdapter(max_retries=Retry(total=0))
        self.health_session.mount("https://", health_adapter)
        self.health_session.mount("http://", health_adapter)

        # Legacy deployed service exposes inference at /predict.
        self.predict_endpoint = f"{self.base_url}/predict"
        self.health_url = f"{self.base_url}/health"
        self._initial_session = self.session
        self._initial_health_session = self.health_session

    # --------------------------------------------------
    # Endpoint resolution
    # --------------------------------------------------

    @staticmethod
    def _resolve_t5v2_endpoint() -> str:
        env_value = os.getenv("REACTION_T5V2_ENDPOINT")
        if env_value is not None:
            return env_value.strip().rstrip("/")

        getter = globals().get("get_settings")
        if getter is not None and getter is not _settings_getter:
            try:
                settings = getter()
            except Exception:
                settings = None
            raw = (
                getattr(settings, "reaction_t5v2_endpoint", "")
                if settings is not None
                else ""
            )
            return str(raw or "").strip().rstrip("/")

        return resolve_reaction_t5v2_endpoint()

    @staticmethod
    def _resolve_legacy_endpoint() -> str:
        return resolve_legacy_model_endpoint()

    def _sync_t5v2_transport(self) -> None:
        """Keep transports replaceable for tests and callers."""
        if self.adapter is None:
            return
        if self.session is not self._initial_session:
            self.adapter.session = self.session
            self._initial_session = self.session
        elif self.adapter.session is not self._initial_session:
            self.session = self.adapter.session
            self._initial_session = self.session
        if self.health_session is not self._initial_health_session:
            self.adapter.health_session = self.health_session
            self._initial_health_session = self.health_session
        elif self.adapter.health_session is not self._initial_health_session:
            self.health_session = self.adapter.health_session
            self._initial_health_session = self.health_session

    # --------------------------------------------------
    # Health Check
    # --------------------------------------------------

    def check_health(self, timeout: float = 10) -> bool:
        """Return whether the configured prediction service `/health` is up."""
        if self.mode == "t5v2" and self.adapter is not None:
            self._sync_t5v2_transport()
            return self.adapter.check_health(timeout=timeout)

        try:
            response = self.health_session.get(
                self.health_url,
                timeout=timeout,
            )
            return bool(response.ok)

        except requests.RequestException:
            return False

    # --------------------------------------------------
    # Build Payload
    # --------------------------------------------------

    def _base_reactants(self) -> str:
        canonical_smiles = self.request.get("canonical_smiles")
        original_smiles = self.request.get("original_smiles")

        canonical = (
            canonical_smiles.strip()
            if isinstance(canonical_smiles, str)
            else ""
        )
        original = (
            original_smiles.strip()
            if isinstance(original_smiles, str)
            else ""
        )

        base_reactants = original or canonical
        if not base_reactants:
            raise ValueError(
                "Prediction requires a non-empty reactant SMILES string."
            )
        return base_reactants

    def _conditions(self) -> Dict[str, Any]:
        conditions = self.request.get("conditions") or {}
        if not isinstance(conditions, dict):
            raise ValueError("Reaction conditions must be a mapping.")
        return conditions

    def _effective_conditions(self, conditions: Dict[str, Any]) -> Dict[str, Any]:
        effective = dict(conditions)
        for field in _CONDITION_FIELDS:
            if field not in effective and self.request.get(field) is not None:
                effective[field] = self.request.get(field)
        return effective

    def build_model_input(self) -> Dict[str, Any]:
        base_reactants = self._base_reactants()
        conditions = self._conditions()

        if self.mode == "t5v2":
            assert self.adapter is not None
            effective_conditions = self._effective_conditions(conditions)
            # Resolve reagents for verification metadata without changing the
            # model-visible reactant/condition contract.
            self.model_reactants = build_model_reactants(
                base_reactants, effective_conditions
            )
            self.resolved_reagents = collect_reagent_smiles(
                effective_conditions
            )
            reagent = format_conditions_as_reagent(effective_conditions)
            return self.adapter.build_payload(base_reactants, reagent)

        mechanism = self.request.get("mechanism")

        # The legacy deployed endpoint accepts `reactants` and `mechanism`.
        # Fold resolvable reagents into the reactants string so oxidants,
        # reductants and catalysts actually reach the model.
        self.model_reactants = build_model_reactants(
            base_reactants, conditions
        )
        self.resolved_reagents = collect_reagent_smiles(conditions)

        payload: Dict[str, Any] = {
            "reactants": self.model_reactants,
        }
        if isinstance(mechanism, str) and mechanism.strip():
            payload["mechanism"] = mechanism

        for field in (*_CONDITION_FIELDS, "metadata"):

            value = self.request.get(field, conditions.get(field))

            if value is not None:
                payload[field] = value

        return payload

    # --------------------------------------------------
    # Call Model
    # --------------------------------------------------

    def call_model(
        self,
        payload: Dict[str, Any]
    ) -> Dict[str, Any]:

        if self.mode == "t5v2" and self.adapter is not None:
            self._sync_t5v2_transport()
            if not isinstance(payload, dict):
                raise PredictionAPIError(
                    "Prediction API returned an invalid response format."
                )
            reactant = payload.get("reactant")
            if reactant is None:
                reactant = payload.get("reactants")
            reagent = payload.get("reagent", "")
            conditions = payload.get("conditions")
            if conditions is not None and not reagent:
                reagent = conditions
            return self.adapter.predict_or_raise(
                reactant=reactant,
                reagent=reagent if reagent is not None else "",
                num_beams=payload.get("num_beams"),
                num_return_sequences=payload.get("num_return_sequences"),
            )

        try:

            response = self.session.post(

                self.predict_endpoint,

                json=payload,

                timeout=self.timeout
            )

            response.raise_for_status()

            try:
                data = response.json()
            except (ValueError, TypeError) as error:
                raise PredictionAPIError(
                    "Prediction API returned an invalid JSON response."
                ) from error

            if not isinstance(data, dict):
                raise PredictionAPIError(
                    "Prediction API returned an invalid response format."
                )

            if data.get("success") is not True:
                error = data.get("error") or data.get("detail")
                if not isinstance(error, str) or not error.strip():
                    error = "Prediction failed."
                raise PredictionAPIError(error.strip()[:500])

            prediction = data.get("prediction")
            if not isinstance(prediction, str) or not prediction.strip():
                raise PredictionAPIError(
                    "Prediction API returned no prediction."
                )

            return data

        except requests.Timeout:

            raise PredictionTimeoutError(
                "Prediction API timed out."
            )

        except requests.HTTPError as error:
            status_code = (
                error.response.status_code
                if error.response is not None
                else "unknown"
            )
            raise PredictionAPIError(
                f"Prediction API returned HTTP {status_code}."
            ) from error

        except requests.RequestException as error:

            raise PredictionConnectionError(
                "Prediction API request failed."
            ) from error

    # --------------------------------------------------
    # Postprocess
    # --------------------------------------------------

    def _postprocess_t5v2(
        self,
        model_output: Dict[str, Any],
    ) -> Dict[str, Any]:
        if model_output.get("success") is not True:
            error = model_output.get("error")
            message = (
                error.get("message")
                if isinstance(error, dict)
                else None
            )
            raise PredictionAPIError(message or "Prediction failed.")

        candidates = model_output.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise PredictionAPIError("Prediction API returned no predictions.")

        normalized: list[dict[str, Any]] = []
        for index, candidate in enumerate(candidates):
            if not isinstance(candidate, dict):
                raise PredictionAPIError(
                    "Prediction API returned a malformed response: "
                    f"candidate[{index}] must be an object."
                )
            rank = candidate.get("model_rank")
            smiles = candidate.get("smiles")
            score = candidate.get("model_score")
            if (
                isinstance(rank, bool)
                or not isinstance(rank, int)
                or rank < 1
            ):
                raise PredictionAPIError(
                    "Prediction API returned a malformed response: "
                    "model_rank must be a positive integer."
                )
            if not isinstance(smiles, str) or not smiles.strip():
                raise PredictionAPIError(
                    "Prediction API returned a malformed response: "
                    "smiles must be a non-empty string."
                )
            if (
                isinstance(score, bool)
                or not isinstance(score, (int, float))
                or not math.isfinite(float(score))
            ):
                raise PredictionAPIError(
                    "Prediction API returned a malformed response: "
                    "model_score must be a finite number."
                )
            normalized.append(
                {
                    "model_rank": rank,
                    "smiles": smiles,
                    "model_score": score,
                }
            )

        # Phase 2: Validate candidates chemically, canonicalize, deduplicate,
        # and select the best chemically valid candidate.
        reactants = (
            self.request.get("original_smiles")
            or self.request.get("canonical_smiles")
            or ""
        )
        validation_result = validate_candidates(normalized, reactants)
        selected = validation_result["selected_candidate"]

        response_metadata = model_output.get("metadata")
        if not isinstance(response_metadata, dict):
            response_metadata = {}

        candidate_rows = validation_result["candidates"]
        invalid_ranks = [
            candidate["model_rank"]
            for candidate in validation_result["invalid_candidates"]
        ]
        duplicate_ranks = [
            candidate["model_rank"]
            for candidate in candidate_rows
            if candidate.get("is_duplicate")
        ]
        selected_smiles = selected["smiles"] if selected else None
        selected_canonical = (
            selected["canonical_smiles"] if selected else None
        )

        metadata = {
            "model": model_output.get("model") or self.model_name,
            "version": self.model_version,
            "timestamp": datetime.now().isoformat(),
            "used_external_context": bool(
                self.request.get("retrieved_context")
            ),
            "conditions_provided": bool(self.request.get("conditions")),
            "model_reactants": (
                self.model_reactants
                or self.request.get("original_smiles")
                or self.request.get("canonical_smiles")
            ),
            "resolved_reagents": self.resolved_reagents,
            "task": model_output.get("task"),
            "candidates": candidate_rows,
            "candidate_count": response_metadata.get(
                "candidate_count", len(normalized)
            ),
            "selected_model_rank": (
                selected["model_rank"] if selected else None
            ),
            "selected_model_score": (
                selected["model_score"] if selected else None
            ),
            "selected_smiles": selected_smiles,
            "selected_canonical_smiles": selected_canonical,
            "candidates_validated": len(
                validation_result["valid_candidates"]
            ),
            "candidates_invalid": len(
                validation_result["invalid_candidates"]
            ),
            "candidates_duplicate": len(duplicate_ranks),
            "candidate_validation": {
                "no_valid_candidate": validation_result[
                    "no_valid_candidate"
                ],
                "total_candidates": len(candidate_rows),
                "valid_candidate_count": len(
                    validation_result["valid_candidates"]
                ),
                "invalid_candidate_count": len(
                    validation_result["invalid_candidates"]
                ),
                "duplicate_candidate_count": len(duplicate_ranks),
                "selected_model_rank": (
                    selected["model_rank"] if selected else None
                ),
                "selected_model_score": (
                    selected["model_score"] if selected else None
                ),
                "selected_smiles": selected_smiles,
                "selected_canonical_smiles": selected_canonical,
                "invalid_candidate_ranks": invalid_ranks,
                "duplicate_candidate_ranks": duplicate_ranks,
                "duplicate_groups": validation_result["duplicate_groups"],
            },
        }

        if selected is None:
            # Preserve the full candidate audit metadata on the controlled
            # failure so callers can inspect rejected candidates; no candidate
            # may become the final prediction when none is chemically valid.
            raise PredictionAPIError(
                "No chemically valid candidate was returned by the model.",
                details={"prediction_metadata": metadata},
            )

        return {
            "success": True,
            "prediction": selected["smiles"],
            "confidence": None,
            "mechanism": self.request.get("mechanism"),
            "error": None,
            "candidates": candidate_rows,
            "prediction_metadata": metadata,
        }

    def postprocess(
        self,
        model_output: Dict[str, Any]
    ) -> Dict[str, Any]:

        if isinstance(model_output, dict) and (
            "candidates" in model_output
            or model_output.get("success") is False
        ):
            return self._postprocess_t5v2(model_output)

        return {

            "success": True,

            "prediction": model_output.get("prediction"),

            "confidence": self._parse_confidence(
                model_output.get("confidence")
            ),

            "mechanism":
                self.request.get("mechanism"),

            "error": None,

            "prediction_metadata": {

                "model":
                    self.model_name,

                "version":
                    self.model_version,

                "timestamp":
                    datetime.now().isoformat(),

                "used_external_context":
                    bool(
                        self.request.get(
                            "retrieved_context"
                        )
                    ),

                "conditions_provided":
                    bool(
                        self.request.get(
                            "conditions"
                        )
                    ),

                "model_reactants":
                    self.model_reactants
                    or self.request.get("original_smiles")
                    or self.request.get("canonical_smiles"),

                "resolved_reagents":
                    self.resolved_reagents,
            }
        }

    # --------------------------------------------------
    # Main Prediction Pipeline
    # --------------------------------------------------

    def predict(self) -> Dict[str, Any]:

        payload = self.build_model_input()

        model_output = self.call_model(
            payload
        )

        return self.postprocess(
            model_output
        )

    @staticmethod
    def _parse_confidence(value: Any) -> Optional[float]:
        """Return a valid confidence score, or None when it is unavailable."""
        try:
            confidence = float(value)
        except (TypeError, ValueError):
            return None

        if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            return None

        return confidence

    # --------------------------------------------------
    # Cleanup
    # --------------------------------------------------

    def close(self):

        if self.adapter is not None:
            self._sync_t5v2_transport()
            self.adapter.close()
            if self.session is not self.adapter.session:
                close = getattr(self.session, "close", None)
                if callable(close):
                    close()
            if self.health_session is not self.adapter.health_session:
                close = getattr(self.health_session, "close", None)
                if callable(close):
                    close()
            return

        self.session.close()
        self.health_session.close()
