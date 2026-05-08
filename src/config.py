from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Runtime mode
    dry_run: bool = False
    log_level: str = "info"

    # Health server
    health_port: int = 8091

    # Gmail
    gmail_credentials_path: Path = Path("/app/credentials/credentials.json")
    gmail_token_path: Path = Path("/app/data/gmail_token.json")
    gmail_query: str = (
        "(has:attachment filename:pdf OR from:uber.com OR from:ubereats.com)"
        " -label:factures-traitees newer_than:14d"
    )
    gmail_processed_label: str = "factures-traitees"

    # Ollama
    ollama_base_url: str = "http://ollama:11434"
    ollama_model: str = "mistral:7b"
    ollama_timeout: int = 120

    # Business rules
    company_name: str = "Your Company"
    company_siren: str = ""
    company_name_variants: str = "Your Company|YOUR COMPANY"

    # Dougs
    dougs_email: str = ""
    dougs_password: str = ""
    dougs_company_id: str = ""
    dougs_session_path: Path = Path("/app/data/dougs_session.json")
    dougs_fallback_dir: Path = Path("/app/data/to_upload")

    # Healthchecks
    healthchecks_url: str = ""

    # Discord
    discord_webhook_url: str = ""
    discord_alert_webhook_url: str = ""  # Falls back to discord_webhook_url if empty
    report_time: str = "08:00"

    # Scheduler — pipeline runs once daily at this time
    pipeline_hour: int = 3
    pipeline_minute: int = 0

    @property
    def company_variants_list(self) -> list[str]:
        return [v.strip() for v in self.company_name_variants.split("|") if v.strip()]

    @property
    def is_dougs_configured(self) -> bool:
        return bool(self.dougs_email and self.dougs_password)

    @property
    def is_discord_configured(self) -> bool:
        return bool(self.discord_webhook_url)

    @property
    def report_hour(self) -> int:
        return int(self.report_time.split(":")[0])

    @property
    def report_minute(self) -> int:
        return int(self.report_time.split(":")[1])


settings = Settings()
