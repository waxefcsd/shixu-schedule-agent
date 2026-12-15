import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field


ROOT = Path(__file__).resolve().parents[2]


class LLMConfig(BaseModel):
    endpoint: str = "https://api.openai.com/v1/chat/completions"
    model: str = ""
    api_key: str = ""
    timeout_seconds: float = Field(default=15, gt=0, le=60)


class AgentConfig(BaseModel):
    max_model_calls: int = Field(default=8, ge=1, le=20)
    max_tool_calls: int = Field(default=16, ge=1, le=40)
    turn_timeout_seconds: float = Field(default=45, gt=0, le=120)
    max_context_chars: int = Field(default=60000, ge=4000, le=200000)
    max_writes: int = Field(default=4, ge=1, le=20)


class Settings(BaseModel):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    timezone: str = "Asia/Shanghai"
    database_path: str = "./data/schedule.db"

    @property
    def ready(self):
        return bool(self.llm.api_key and self.llm.model)


def load_settings():
    path = Path(os.environ.get("SCHEDULE_CONFIG", ROOT / "config.json"))
    raw = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    llm = raw.setdefault("llm", {})
    for key, env in [("api_key", "LLM_API_KEY"), ("model", "LLM_MODEL"), ("endpoint", "LLM_ENDPOINT")]:
        value = os.environ.get(env, llm.get(key, ""))
        if value.startswith("${") and value.endswith("}"):
            value = os.environ.get(value[2:-1], "")
        if value:
            llm[key] = value
        elif key == "api_key":
            llm[key] = ""
    settings = Settings.model_validate(raw)
    ZoneInfo(settings.timezone)
    db_path = Path(settings.database_path)
    if not db_path.is_absolute():
        settings.database_path = str(ROOT / db_path)
    return settings
