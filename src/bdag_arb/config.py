"""Config loader — reads YAML files and .env, produces typed objects."""
from __future__ import annotations
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


@dataclass
class VenueConfig:
    name: str
    ccxt_id: str
    symbol: str
    enabled: bool
    priority: int
    max_position_usd: float
    execute: bool
    api_key: str = ""
    api_secret: str = ""
    api_password: str = ""  # memo / passphrase / uid (Bitmart, OKX, KuCoin, Coinbase)
    connector_type: str = "ccxt"  # "ccxt" (default) or "rest" (pionex, coinstore)

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)


@dataclass
class SignalThresholds:
    min_net_edge_bps: float
    min_gross_edge_bps: float
    max_quote_age_ms: int
    min_depth_bps: float


@dataclass
class ExecutionThresholds:
    max_trade_usd: float
    max_vol_fraction: float
    max_depth_fraction: float
    min_trade_usd: float
    fill_timeout_seconds: float


@dataclass
class SafetyConfig:
    daily_loss_circuit_usd: float
    consecutive_loss_limit: int
    divergence_circuit_bps: float
    min_venues_online: int
    venue_blackout_seconds: int


@dataclass
class PaperGateConfig:
    min_hours_running: int
    min_signals_accepted: int
    max_pnl_loss_usd: float
    max_execution_errors: int


@dataclass
class Config:
    venues: dict[str, VenueConfig]
    fees: dict[str, Any]
    signal: SignalThresholds
    execution: ExecutionThresholds
    safety: SafetyConfig
    paper_gate: PaperGateConfig
    assets: dict[str, Any]
    # runtime switches (from .env)
    enabled: bool
    paper_mode: bool
    killswitch_file: str
    database_url: str
    log_dir: str
    log_level: str
    dashboard_host: str
    dashboard_port: int
    poll_interval_seconds: float
    smtp: dict[str, str] = field(default_factory=dict)


def _yaml(path: Path) -> dict:
    with path.open() as f:
        return yaml.safe_load(f) or {}


def load_config(root: Path | str = ".") -> Config:
    root = Path(root)
    venues_yaml = _yaml(root / "config" / "venues.yaml")
    fees_yaml = _yaml(root / "config" / "fees.yaml")
    thresholds_yaml = _yaml(root / "config" / "thresholds.yaml")
    assets_yaml = _yaml(root / "config" / "assets.yaml")

    venues = {}
    for name, v in (venues_yaml.get("venues") or {}).items():
        api_key = os.getenv(v.get("api_key_env", ""), "")
        api_secret = os.getenv(v.get("api_secret_env", ""), "")
        api_password = os.getenv(v.get("api_memo_env", ""), "") or os.getenv(
            v.get("api_password_env", ""), ""
        )
        venues[name] = VenueConfig(
            name=name,
            ccxt_id=v["ccxt_id"],
            symbol=v["symbol"],
            enabled=bool(v.get("enabled", False)),
            priority=int(v.get("priority", 99)),
            max_position_usd=float(v.get("max_position_usd", 0)),
            execute=bool(v.get("execute", False)),
            api_key=api_key,
            api_secret=api_secret,
            api_password=api_password,
            connector_type=v.get("connector_type", "ccxt"),
        )

    signal = SignalThresholds(**thresholds_yaml.get("signal", {}))
    execution = ExecutionThresholds(**thresholds_yaml.get("execution", {}))
    safety = SafetyConfig(**thresholds_yaml.get("safety", {}))
    paper_gate = PaperGateConfig(**thresholds_yaml.get("paper_gate", {}))

    return Config(
        venues=venues,
        fees=fees_yaml,
        signal=signal,
        execution=execution,
        safety=safety,
        paper_gate=paper_gate,
        assets=assets_yaml,
        enabled=os.getenv("ENABLED", "false").lower() == "true",
        paper_mode=os.getenv("PAPER_MODE", "true").lower() == "true",
        killswitch_file=os.getenv("KILLSWITCH_FILE", "./KILLSWITCH"),
        database_url=os.getenv("DATABASE_URL", "sqlite:///./data/bdag_arb.db"),
        log_dir=os.getenv("LOG_DIR", "./logs"),
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        dashboard_host=os.getenv("DASHBOARD_HOST", "127.0.0.1"),
        dashboard_port=int(os.getenv("DASHBOARD_PORT", "8080")),
        poll_interval_seconds=float(os.getenv("POLL_INTERVAL_SECONDS", "2")),
        smtp={
            "host": os.getenv("SMTP_HOST", ""),
            "port": os.getenv("SMTP_PORT", "587"),
            "user": os.getenv("SMTP_USER", ""),
            "password": os.getenv("SMTP_PASSWORD", ""),
            "from": os.getenv("SMTP_FROM", ""),
            "to": os.getenv("ALERT_TO", ""),
        },
    )


def check_killswitch(cfg: Config) -> bool:
    """Return True if the killswitch file exists — caller must halt."""
    return Path(cfg.killswitch_file).exists()


def enabled_venues(cfg: Config) -> list[VenueConfig]:
    return [v for v in cfg.venues.values() if v.enabled]
