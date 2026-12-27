from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    database_url: str = "sqlite:///./krikbuzz.db"
    jwt_secret: str = "development-only-change-me"
    jwt_exp_minutes: int = 1440
    demo_interval_seconds: float = 3.0
    event_poll_interval_seconds: float = 0.1
    websocket_queue_size: int = 256
    demo_max_overs: int = 20
    enable_simulator: bool = True
    cors_origins: str = "http://localhost:5173"
    ai_provider: str = "groq,gemini"
    ai_daily_total_budget: int = 100
    ai_daily_background_budget: int = 70
    groq_api_key: str = ""
    groq_model: str = "auto"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.1-flash-lite"
    moderation_model_cache_dir: str = ".cache/moderation"
    enable_perf_trace: bool = False
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
