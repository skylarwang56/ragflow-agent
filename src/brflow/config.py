from pathlib import Path

from pydantic import model_validator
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

    @model_validator(mode="after")
    def _resolve(self) -> "Settings":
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
