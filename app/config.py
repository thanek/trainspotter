from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(f"TS_{name}", default)


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _default_frontend_dir() -> str:
    return str(Path(__file__).resolve().parent.parent / "frontend")


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "data")))
    frontend_dir: Path = field(default_factory=lambda: Path(_env("FRONTEND_DIR", _default_frontend_dir())))
    app_variant: str = field(default_factory=lambda: _env("APP_VARIANT", "prod"))

    gtfs_url: str = field(default_factory=lambda: _env("GTFS_URL", "https://mkuran.pl/gtfs/polish_trains.zip"))
    wkd_gtfs_url: str = field(default_factory=lambda: _env("WKD_GTFS_URL", "https://mkuran.pl/gtfs/wkd.zip"))
    static_max_age_s: float = field(default_factory=lambda: _env_float("STATIC_MAX_AGE_S", 24 * 3600))

    live_feed_url: str = field(
        default_factory=lambda: _env("LIVE_FEED_URL", "https://mkuran.pl/gtfs/polish_trains/updates.json")
    )
    wkd_live_feed_url: str = field(
        default_factory=lambda: _env("WKD_LIVE_FEED_URL", "https://mkuran.pl/gtfs/wkd.pb")
    )
    wkd_live_feed_timeout_s: float = field(default_factory=lambda: _env_float("WKD_LIVE_FEED_TIMEOUT_S", 5))
    live_feed_cache_ttl_s: float = field(default_factory=lambda: _env_float("LIVE_FEED_CACHE_TTL_S", 30))
    live_feed_idle_refresh_s: float = field(default_factory=lambda: _env_float("LIVE_FEED_IDLE_REFRESH_S", 300))
    live_feed_max_age_s: float = field(default_factory=lambda: _env_float("LIVE_FEED_MAX_AGE_S", 900))

    gps_fix_max_age_s: float = field(default_factory=lambda: _env_float("GPS_FIX_MAX_AGE_S", 180))
    gps_cache_ttl_s: float = field(default_factory=lambda: _env_float("GPS_CACHE_TTL_S", 15))
    gps_timeout_s: float = field(default_factory=lambda: _env_float("GPS_TIMEOUT_S", 5))
    gps_wait_s: float = field(default_factory=lambda: _env_float("GPS_WAIT_S", 0.3))

    kd_positions_url: str = field(
        default_factory=lambda: _env("KD_POSITIONS_URL", "https://api.odt.org.pl/feed/rt/4/trip_update/")
    )
    # Public sample login, published at kolejedolnoslaskie.pl/rozklady-gtfs
    kd_timetable_url: str = field(
        default_factory=lambda: _env(
            "KD_TIMETABLE_URL",
            "https://kd_sample:Hm5mEuPC%3F1h7@kd.kiedyprzyjedzie.pl/gtfs/kd_sample/google_transit.zip",
        )
    )
    lka_positions_url: str = field(
        default_factory=lambda: _env("LKA_POSITIONS_URL", "https://api.odt.org.pl/feed/rt/3/vehicle_position/")
    )
    lka_timetable_url: str = field(
        default_factory=lambda: _env(
            "LKA_TIMETABLE_URL", "https://kolej-lka.pl/pliki/pn0e6eg45qcl4hd5/gtfs-2025-2026/zip/"
        )
    )
    kml_positions_url: str = field(
        default_factory=lambda: _env("KML_POSITIONS_URL", "https://api.odt.org.pl/feed/rt/2/trip_update/")
    )
    kml_timetable_url: str = field(
        default_factory=lambda: _env(
            "KML_TIMETABLE_URL",
            "https://gtfs.kolejemalopolskie.com.pl/?download=L2hvbWUva21sL3JvemtsYWR5X2phemR5L2tvbGVqL2d0ZnMuemlw",
        )
    )

    overview_mode_min_diag_km: float = field(default_factory=lambda: _env_float("OVERVIEW_MODE_MIN_DIAG_KM", 150))
    max_features: int = field(default_factory=lambda: int(_env("MAX_FEATURES", "3000")))
    max_assumed_delay_s: int = field(default_factory=lambda: int(_env("MAX_ASSUMED_DELAY_S", str(4 * 3600))))

    timezone: str = "Europe/Warsaw"
    user_agent: str = "trainspotter/0.1"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "gtfs.sqlite"


settings = Settings()
