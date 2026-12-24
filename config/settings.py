import os
import sys
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIVE_DATABASE_PATH = PROJECT_ROOT / "data/ndr_rescue.db"
VOICE_SCRIPT = {
    "hi-IN": {
        "menu": (
            "नमस्ते। यह डिलीवरी की तरफ़ से कॉल है। आपका {brand} ऑर्डर डिलीवर नहीं हो पाया।"
            "{reference} {day}, सुबह दस से दोपहर दो बजे के बीच, दोबारा डिलीवरी के लिए एक दबाएँ। "
            "ऑर्डर रद्द करके लौटाने के लिए दो दबाएँ। एजेंट से बात करने के लिए तीन दबाएँ।"
        ),
        "reference": " ऑर्डर के आखिरी चार अंक {last_four} हैं।",
        "today": "आज",
        "weekdays": ("सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"),
        "reattempt": "{day}, सुबह दस से दोपहर दो बजे के बीच, फिर से डिलीवरी तय हो गई है। धन्यवाद।",
        "rto": "आपका ऑर्डर भेजने वाले को वापस किया जाएगा। धन्यवाद।",
        "agent": "आपकी बात डिलीवरी डेस्क तक पहुँचा दी गई है। धन्यवाद।",
    },
    "en-IN": {
        "menu": (
            "Hello. This is Dellivery. We couldn't deliver your {brand} order.{reference} "
            "Press one or say reschedule for {day}, from ten in the morning to two in the afternoon. "
            "Press two or say cancel to return the order. Press three for the delivery desk."
        ),
        "reference": " The order ends in {last_four}.",
        "today": "today",
        "weekdays": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
        "reattempt": "Your delivery is rescheduled for {day}, from ten in the morning to two in the afternoon. Thank you.",
        "rto": "Your order will be returned to the sender. Thank you.",
        "agent": "We've passed your request to the delivery desk. Thank you.",
    },
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: str = ""
    gemini_api_key: str = ""
    groq_api_key: str = ""
    database_path: Path = Field(
        default=LIVE_DATABASE_PATH, validation_alias=AliasChoices("database_path", "db_path"),
    )
    demo_seed_db_path: Path = PROJECT_ROOT / "data/demo_seed.db"
    auto_seed_demo_on_empty: bool | None = None
    eval_results_path: Path = PROJECT_ROOT / "data/eval_results.jsonl"
    enable_eval_api: bool = True
    tms_rate_limit_per_min: int = Field(default=30, ge=1, le=30)
    google_oauth_client_id: str = ""
    google_sheets_spreadsheet_id: str = ""
    google_sheets_webhook_url: str = ""
    google_sheets_webhook_token: str = ""
    voice_enabled: bool = True
    voice_provider: Literal["twilio", "simulator"] = "simulator"
    public_base_url: str = ""
    twilio_base_url: str = "https://api.twilio.com"
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    voice_demo_to_number: str = ""
    voice_validate_twilio_signature: bool = False
    voice_send_status_callback: bool = False
    voice_tts_hi: str = "Polly.Kajal-Neural"
    voice_tts_en: str = "Polly.Kajal-Neural"
    voice_cost_per_minute_inr: float = Field(default=1.2, ge=0, allow_inf_nan=False)

    def demo_seed_enabled(self) -> bool:
        if self.auto_seed_demo_on_empty is not None:
            return self.auto_seed_demo_on_empty
        running_tests = "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ
        return not running_tests and self.database_path.resolve() == LIVE_DATABASE_PATH.resolve()


settings = Settings()
