from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: str = ""
    gemini_api_key: str = ""
    groq_api_key: str = ""
    database_path: Path = PROJECT_ROOT / "data/ndr_rescue.db"
    eval_results_path: Path = PROJECT_ROOT / "data/eval_results.jsonl"
    enable_eval_api: bool = True
    tms_rate_limit_per_min: int = Field(default=30, ge=1, le=30)
    google_oauth_client_id: str = ""
    google_sheets_spreadsheet_id: str = ""
    google_sheets_webhook_url: str = ""
    google_sheets_webhook_token: str = ""


settings = Settings()
