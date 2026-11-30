from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field


class DatabaseSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    url: str = "sqlite:///data/fast_parser.db"


class HttpSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
    accept: str = "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8"
    accept_language: str = "ru-RU,ru;q=0.9,en;q=0.5"
    timeout_seconds: float = 20.0
    fulltext_timeout_seconds: float = 12.0
    connect_timeout_seconds: float = 10.0
    read_timeout_seconds: float = 20.0
    fulltext_read_timeout_seconds: float = 15.0
    pool_timeout_seconds: float = 5.0
    max_concurrency: int = 8
    fulltext_concurrency: int = 10
    per_host_concurrency: int = 2
    max_connections: int = 16
    retries: int = 1
    fulltext_retries: int = 1
    backoff_seconds: float = 0.5
    backoff_multiplier: float = 2.0
    http2: bool = True
    trust_env: bool = True


class CollectorSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    fetch_fulltext: bool = True
    fulltext_min_chars: int = 500
    fulltext_batch: int = 80
    # Empty means the global per-host limit. Large outlets can take more.
    host_concurrency: dict[str, int] = Field(default_factory=dict)
    # Progressive backoff: 15m → 1h → 6h → 24h; then status=failed.
    fulltext_max_attempts: int = 5
    fulltext_retry_seconds: float = 900.0
    fulltext_retry_cap_seconds: float = 24 * 60 * 60
    fulltext_retry_schedule: list[float] = Field(
        default_factory=lambda: [15 * 60, 60 * 60, 6 * 60 * 60, 24 * 60 * 60, 24 * 60 * 60]
    )
    breaker_failures: int = 3
    breaker_pause_seconds: float = 300.0
    breaker_pause_cap_seconds: float = 60 * 60
    max_feed_bytes: int = 5_000_000
    max_article_bytes: int = 2_000_000
    skip_feed_urls: list[str] = Field(default_factory=list)
    skip_source_ids: list[str] = Field(default_factory=list)
    # First-run floor (YYYY-MM-DD). Empty DB without --since / this value refuses to load.
    since: str | None = None


class DateSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    naive_timezone: str = "Europe/Moscow"


class LlmSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "qwen3:8b"
    api_key: str = ""
    timeout_seconds: float = 60.0


class CategoryModelSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str = "cointegrated/rubert-tiny2"
    use_embeddings: bool = True
    use_head: bool = True


class SentimentModelSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str = "seara/rubert-tiny2-russian-sentiment"
    use_head: bool = True


class RiskSettings(BaseModel):
    """Local risk marks. Nothing is deleted — soft «возможно фейк» / «требует проверки»."""

    model_config = ConfigDict(extra="ignore")

    threshold: float = 0.45
    threshold_review: float = 0.22
    clickbait_hard: float = 0.5
    clickbait_title: float = 0.45
    clickbait_body: float = 0.2
    denial: float = 0.5
    rumor: float = 0.3
    contradict: float = 0.28
    anonymous_cluster: float = 0.35
    emotion: float = 0.12
    caps: float = 0.18
    exclaims: float = 0.12
    single_untrusted: float = 0.08
    telegram_non_media: float = 0.1
    multi_source: float = -0.15
    multi_source_trusted: float = -0.2
    official: float = -0.15
    authority: float = -0.15
    use_llm: bool = False


class ClusterModelSettings(BaseModel):
    """Event clustering by vector proximity (rubert-tiny2 or lexical fallback)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    window_hours: int = 48
    # Cosine threshold. Higher → fewer merges (prefer not gluing distinct events).
    threshold: float = 0.78
    threshold_lexical: float = 0.50
    model: str = "cointegrated/rubert-tiny2"
    use_embeddings: bool = True
    text_chars: int = 420
    hash_dims: int = 2048


class PipelineSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    processors: list[str] = Field(
        default_factory=lambda: ["category", "sentiment", "fake_score"]
    )
    batch_size: int = 16
    min_confidence: float = 0.45
    categories_file: str = "categories.yaml"
    # Local HF/torch cache under the project (e.g. data/hf_cache). Avoids bad HF_HOME disks.
    ml_cache: str | None = None
    llm: LlmSettings = Field(default_factory=LlmSettings)
    category: CategoryModelSettings = Field(default_factory=CategoryModelSettings)
    sentiment: SentimentModelSettings = Field(default_factory=SentimentModelSettings)
    risk: RiskSettings = Field(default_factory=RiskSettings)
    cluster: ClusterModelSettings = Field(default_factory=ClusterModelSettings)


class TelegramSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    pause_seconds: float = 3.0
    first_run_limit: int = 25
    catchup_limit: int = 60
    session_file: str = "data/telegram.session"


class VkSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    # Public HTML by default. Official wall.get only when use_api=true and a token is set.
    use_api: bool = False
    pause_seconds: float = 2.0
    first_run_limit: int = 25
    catchup_limit: int = 50
    # Optional service key file (VK_SERVICE_TOKEN / .env). Never commit. Unused unless use_api.
    token_file: str = "data/vk_service_token.txt"


class LoopSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    interval_seconds: int = 900


class ScheduleSettings(BaseModel):
    """User-owned interval. Runtime on/off and last/next live in the DB."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    every: str = "2h"
    export_rag: bool = False
    export_rag_path: str = "data/rag/chunks.jsonl"
    lock_file: str = "data/collect.lock"
    digest_enabled: bool = False
    digest_at: str = "07:00"
    digest_format: str = "md"
    digest_dir: str = "data/digests"


class WebSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8080


class LoggingSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    level: str = "INFO"


class AppSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sources_file: str = "sources.yaml"
    regional_sources_file: str | None = None
    vk_sources_file: str | None = None
    tg_public_sources_file: str | None = None
    extra_sources_file: str | None = "sources_extra.yaml"
    user_sources_file: str | None = "sources_user.yaml"
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    http: HttpSettings = Field(default_factory=HttpSettings)
    collector: CollectorSettings = Field(default_factory=CollectorSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    vk: VkSettings = Field(default_factory=VkSettings)
    dates: DateSettings = Field(default_factory=DateSettings)
    pipeline: PipelineSettings = Field(default_factory=PipelineSettings)
    loop: LoopSettings = Field(default_factory=LoopSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    web: WebSettings = Field(default_factory=WebSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    sources_path: Path = Path("config/sources.yaml")
    regional_sources_path: Path | None = None
    vk_sources_path: Path | None = None
    tg_public_sources_path: Path | None = None
    extra_sources_path: Path | None = None
    user_sources_path: Path | None = None
    categories_path: Path = Path("config/categories.yaml")
    config_path: Path = Path("config/settings.yaml")


def project_config_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    env = os.environ.get("FAST_PARSER_CONFIG")
    if env:
        return Path(env)
    cwd = Path.cwd() / "config" / "settings.yaml"
    if cwd.exists():
        return cwd
    packaged = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"
    return packaged


def load_settings(path: Path | None = None) -> AppSettings:
    from fast_parser.telegram.credentials import load_dotenv

    load_dotenv()
    config_path = project_config_path(path)
    raw: dict = {}
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if loaded:
            if not isinstance(loaded, dict):
                raise ValueError(f"Конфиг должен быть словарём YAML: {config_path}")
            raw = loaded
    settings = AppSettings.model_validate(raw)
    settings.config_path = config_path

    sources_override = os.environ.get("FAST_PARSER_SOURCES")
    if sources_override:
        settings.sources_path = Path(sources_override)
    else:
        sources = Path(settings.sources_file)
        if not sources.is_absolute():
            base = config_path.parent if config_path.exists() else Path.cwd()
            sources = base / sources
        settings.sources_path = sources

    regional_override = os.environ.get("FAST_PARSER_REGIONAL_SOURCES")
    if regional_override:
        settings.regional_sources_path = Path(regional_override)
    elif settings.regional_sources_file:
        regional = Path(settings.regional_sources_file)
        if not regional.is_absolute():
            base = config_path.parent if config_path.exists() else Path.cwd()
            regional = base / regional
        settings.regional_sources_path = regional
    else:
        settings.regional_sources_path = None

    vk_override = os.environ.get("FAST_PARSER_VK_SOURCES")
    if vk_override:
        settings.vk_sources_path = Path(vk_override)
    elif settings.vk_sources_file:
        vk_path = Path(settings.vk_sources_file)
        if not vk_path.is_absolute():
            base = config_path.parent if config_path.exists() else Path.cwd()
            vk_path = base / vk_path
        settings.vk_sources_path = vk_path
    else:
        settings.vk_sources_path = None

    tg_pub_override = os.environ.get("FAST_PARSER_TG_PUBLIC_SOURCES")
    if tg_pub_override:
        settings.tg_public_sources_path = Path(tg_pub_override)
    elif settings.tg_public_sources_file:
        tg_path = Path(settings.tg_public_sources_file)
        if not tg_path.is_absolute():
            base = config_path.parent if config_path.exists() else Path.cwd()
            tg_path = base / tg_path
        settings.tg_public_sources_path = tg_path
    else:
        settings.tg_public_sources_path = None

    def _resolve_optional(file_value: str | None, env_name: str) -> Path | None:
        env = os.environ.get(env_name)
        if env:
            return Path(env)
        if not file_value:
            return None
        path = Path(file_value)
        if not path.is_absolute():
            base = config_path.parent if config_path.exists() else Path.cwd()
            path = base / path
        return path if path.exists() or file_value.endswith("_user.yaml") else (path if path.exists() else path)

    settings.extra_sources_path = _resolve_optional(settings.extra_sources_file, "FAST_PARSER_EXTRA_SOURCES")
    if settings.extra_sources_path is not None and not settings.extra_sources_path.exists():
        settings.extra_sources_path = None
    settings.user_sources_path = _resolve_optional(settings.user_sources_file, "FAST_PARSER_USER_SOURCES")
    # Always keep a concrete path for appends even if the file does not exist yet.
    if settings.user_sources_path is None and settings.user_sources_file:
        user_path = Path(settings.user_sources_file)
        if not user_path.is_absolute():
            base = config_path.parent if config_path.exists() else Path.cwd()
            user_path = base / user_path
        settings.user_sources_path = user_path

    if url := os.environ.get("DATABASE_URL"):
        settings.database.url = url
    if level := os.environ.get("LOG_LEVEL"):
        settings.logging.level = level
    if interval := os.environ.get("FAST_PARSER_INTERVAL"):
        settings.loop.interval_seconds = int(interval)
    if fulltext := os.environ.get("FAST_PARSER_FETCH_FULLTEXT"):
        settings.collector.fetch_fulltext = _as_bool(fulltext)
    if flag := os.environ.get("FAST_PARSER_PIPELINE"):
        settings.pipeline.enabled = _as_bool(flag)
    if flag := os.environ.get("FAST_PARSER_LLM_ENABLED"):
        settings.pipeline.llm.enabled = _as_bool(flag)
    if value := os.environ.get("FAST_PARSER_LLM_BASE_URL"):
        settings.pipeline.llm.base_url = value
    if value := os.environ.get("FAST_PARSER_LLM_MODEL"):
        settings.pipeline.llm.model = value
    if value := os.environ.get("FAST_PARSER_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY"):
        settings.pipeline.llm.api_key = value
    if value := os.environ.get("FAST_PARSER_SENTIMENT_MODEL"):
        settings.pipeline.sentiment.model = value
    if value := os.environ.get("FAST_PARSER_CATEGORY_MODEL"):
        settings.pipeline.category.model = value

    categories = Path(settings.pipeline.categories_file)
    if not categories.is_absolute():
        base = config_path.parent if config_path.exists() else Path.cwd()
        categories = base / categories
    settings.categories_path = categories
    return settings


def _as_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}
