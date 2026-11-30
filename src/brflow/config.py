from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .errors import ConfigError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BRFLOW_", env_ignore_empty=True)

    data_root: Path = Path("./data")
    db_url: str | None = None
    assets_dir: Path | None = None
    exports_dir: Path | None = None
    log_dir: Path | None = None
    identities_file: Path | None = None
    # 浏览器工作台（W4）：受控操作者（无身份下拉框）、回环监听、上传上限
    web_actor: str = "alice"
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    upload_max_mb: int = 20
    # 仅允许已获准的真实 DOCX 在本机规则链路测试；默认保持虚构资料门禁。
    allow_real_local_test: bool = False
    model_mode: Literal["rules", "qwen"] = "rules"
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_text_model: str = "qwen3.8-max-0902"
    qwen_vision_model: str = "qwen3.8-max-0902"
    qwen_api_key: SecretStr | None = None
    qwen_timeout_seconds: float = Field(default=120, gt=0, le=600)
    qwen_max_retries: int = Field(default=2, ge=0, le=3)
    # 应用侧上限，非模型上下文/输出能力声明；超限明确拒绝，不静默截断。
    qwen_max_input_chars: int = Field(default=100000, gt=0)
    qwen_max_image_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    qwen_max_output_tokens: int = Field(default=8192, gt=0)
    # 长文批次预算（M 接线）：target ≤ hard 由 LongtextBudget 校验；
    # 阈值判定/预算构建见 pipeline/runner.py（OBS-A-010 / M.md §13.4）。
    longtext_target_chars: int = Field(default=6000, gt=0)
    longtext_overlap_blocks: int = Field(default=1, ge=0)
    longtext_max_batches: int = Field(default=512, gt=0)
    longtext_max_depth: int = Field(default=3, gt=0)

    @model_validator(mode="after")
    def _resolve(self) -> "Settings":
        if self.allow_real_local_test and self.web_host != "127.0.0.1":
            raise ConfigError("真实资料测试仅允许监听 127.0.0.1。")
        root = self.data_root
        self.db_url = self.db_url or f"sqlite:///{(root / 'brflow.sqlite3').as_posix()}"
        self.assets_dir = self.assets_dir or root / "assets"
        self.exports_dir = self.exports_dir or root / "exports"
        self.log_dir = self.log_dir or root / "logs"
        self.identities_file = self.identities_file or root / "config" / "identities.json"
        return self

    def check_db_url_supported(self) -> None:
        if not self.db_url.startswith("sqlite:///"):
            raise ConfigError("P0 仅支持 SQLite；MySQL 属 P2+ 依赖（未安装驱动、未声明兼容）。当前 BRFLOW_DB_URL: " + self.db_url)


def load_settings() -> Settings:
    return Settings()
