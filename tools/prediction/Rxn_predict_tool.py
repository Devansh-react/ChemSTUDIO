import math
import os
from datetime import datetime
from typing import Any, Dict, Optional

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from Config.settings import get_settings
from tools.chemistry.reagent_resolver import (
    build_model_reactants,
    collect_reagent_smiles,
)

load_dotenv()


class PredictionAPIError(Exception):
    """Base Prediction API Exception."""
    pass


class PredictionTimeoutError(PredictionAPIError):
    """Prediction API Timeout."""
    pass


class PredictionConnectionError(PredictionAPIError):
    """Prediction API Connection Error."""
    pass


class ReactionPredictor:
    """
    ChemStudio Reaction Prediction Tool

    Responsibilities
    ----------------
    ✓ Build prediction payload
    ✓ Call deployed model API
    ✓ Parse API response
    ✓ Return standardized prediction object

    Does NOT
    --------
    ✗ Validate SMILES
    ✗ Canonicalize molecules
    ✗ Verify chemistry
    ✗ Explain mechanisms
    ✗ Retrieve literature
    """

    def __init__(self, request: Dict[str, Any]):

        self.request = request

        self.base_url = (
            os.getenv("MODEL_ENDPOINT")
            or get_settings().model_endpoint
            or ""
        ).rstrip("/")

        if not self.base_url:
            raise ValueError("MODEL_ENDPOINT not found.")

        self.model_name = os.getenv(
            "MODEL_NAME",
            "ChemStudio Reaction Predictor"
        )

        self.model_version = os.getenv(
            "MODEL_VERSION",
            "1.0"
        )

        self.timeout = int(
            os.getenv("MODEL_TIMEOUT", "60")
        )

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

        # The deployed service exposes inference at /predict. A health route
        # is optional and must not prevent valid prediction requests.
        self.predict_endpoint = f"{self.base_url}/predict"

        # Filled by build_model_input(); surfaced in prediction metadata so
        # the verifier can apply the same atom budget the model saw.
        self.model_reactants: str | None = None
        self.resolved_reagents: list[str] = []

    # --------------------------------------------------
    # Health Check
    # --------------------------------------------------

    def check_health(self, timeout: float = 10) -> bool:
        """Return whether an optional `/health` endpoint is available."""

        health_url = f"{self.base_url}/health"

        try:
            response = self.health_session.get(
                health_url,
                timeout=timeout
            )
            return response.ok

        except requests.RequestException:
            return False
 
    # --------------------------------------------------
    # Build Payload
    # --------------------------------------------------

    def build_model_input(self) -> Dict[str, Any]:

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

        mechanism = self.request.get("mechanism")
        if not isinstance(mechanism, str) or not mechanism.strip():
            raise ValueError(
                "Prediction requires a non-empty reaction mechanism."
            )

        conditions = self.request.get("conditions") or {}
        if not isinstance(conditions, dict):
            raise ValueError(
                "Reaction conditions must be a mapping."
            )

        # The deployed endpoint only accepts `reactants` and `mechanism`.
        # Fold resolvable reagents into the reactants string so oxidants,
        # reductants and catalysts actually reach the model.
        self.model_reactants = build_model_reactants(base_reactants, conditions)
        self.resolved_reagents = collect_reagent_smiles(conditions)

        payload = {
            "reactants": self.model_reactants,
            "mechanism": mechanism,
        }

        optional_fields = [

            "temperature",
            "pressure",
            "solvent",
            "catalyst",
            "time",
            "reagent",
            "reagents",
            "oxidant",
            "reducing_agent",
            "metadata"
        ]

        for field in optional_fields:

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

        try:

            response = self.session.post(

                self.predict_endpoint,

                json=payload,

                timeout=self.timeout
            )

            response.raise_for_status()

            try:
                data = response.json()
            except ValueError as error:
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

    def postprocess(
        self,
        model_output: Dict[str, Any]
    ) -> Dict[str, Any]:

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

        self.session.close()
        self.health_session.close()
