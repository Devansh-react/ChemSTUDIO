import math
import os
from datetime import datetime
from typing import Any, Dict

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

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

        self.base_url = os.getenv("MODEL_ENDPOINT", "").rstrip("/")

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

    def check_health(self) -> bool:
        """Return whether an optional `/health` endpoint is available."""

        health_url = f"{self.base_url}/health"

        try:
            response = self.session.get(
                health_url,
                timeout=10
            )
            return response.ok

        except requests.RequestException:
            return False
 
    # --------------------------------------------------
    # Build Payload
    # --------------------------------------------------

    def build_model_input(self) -> Dict[str, Any]:

        conditions = self.request.get("conditions", {})
        base_reactants = self.request.get(
            "original_smiles", self.request["canonical_smiles"]
        )

        # The deployed endpoint only accepts `reactants` and `mechanism`.
        # Fold resolvable reagents into the reactants string so oxidants,
        # reductants and catalysts actually reach the model.
        self.model_reactants = build_model_reactants(base_reactants, conditions)
        self.resolved_reagents = collect_reagent_smiles(conditions)

        payload = {
            "reactants": self.model_reactants,
            "mechanism": self.request["mechanism"],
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

            if not data.get("success", False):

                raise PredictionAPIError(

                    data.get(
                        "error",
                        "Prediction failed."
                    )
                )

            return data

        except requests.Timeout:

            raise PredictionTimeoutError(
                "Prediction API timed out."
            )

        except requests.RequestException as e:

            raise PredictionConnectionError(
                f"Prediction API request failed.\n{e}"
            )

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
    def _parse_confidence(value: Any) -> float:
        """Return a finite confidence score in the API's expected range."""
        try:
            confidence = float(value)
        except (TypeError, ValueError):
            return 0.0

        if not math.isfinite(confidence):
            return 0.0

        return min(max(confidence, 0.0), 1.0)

    # --------------------------------------------------
    # Cleanup
    # --------------------------------------------------

    def close(self):

        self.session.close()
