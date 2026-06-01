"""
Config loader and validator.

Loads all YAML configs at startup, validates them with Pydantic, and exposes
typed objects to the rest of the app.

If any config is malformed, the app refuses to start. This is intentional:
silent fallback to defaults would be a form of verification hardcoding.

Every event the system emits will carry these config versions for replay & audit.
"""
from pathlib import Path
from typing import List, Literal, Tuple

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator


# -----------------------------------------------------------------------------
# Camera config
# -----------------------------------------------------------------------------

class VideoConfig(BaseModel):
    path: str
    source_fps: int = Field(gt=0, le=120)
    process_every_n_frames: int = Field(ge=1, le=30)
    resolution: dict


class FrameQuality(BaseModel):
    min_brightness: float = Field(ge=0, le=255)
    max_brightness: float = Field(ge=0, le=255)
    blur_threshold: float = Field(ge=0)


class CalibrationConfig(BaseModel):
    image_points: List[Tuple[float, float]]
    floor_points: List[Tuple[float, float]]
    reprojection_error_threshold: float = Field(gt=0)

    @field_validator("floor_points")
    @classmethod
    def equal_length(cls, v, info):
        image_points = info.data.get("image_points", [])
        if len(v) != len(image_points):
            raise ValueError(
                f"image_points and floor_points must have equal length "
                f"(got {len(image_points)} and {len(v)})"
            )
        if len(v) < 4:
            raise ValueError("at least 4 calibration point pairs are required")
        return v


class EntryLine(BaseModel):
    line_id: str
    points: List[Tuple[float, float]]
    in_direction: Literal["positive_x", "negative_x", "positive_y", "negative_y"]

    @field_validator("points")
    @classmethod
    def exactly_two_points(cls, v):
        if len(v) != 2:
            raise ValueError("entry_line.points must contain exactly 2 points")
        return v


class Zone(BaseModel):
    zone_id: str
    type: Literal["transit", "browse", "brand", "checkout", "staff"]
    polygon: List[Tuple[float, float]]

    @field_validator("polygon")
    @classmethod
    def min_three_vertices(cls, v):
        if len(v) < 3:
            raise ValueError("zone.polygon must have at least 3 vertices")
        return v


class CameraConfig(BaseModel):
    schema_version: str
    config_version: str
    camera_id: str
    store_id: str
    description: str = ""
    video: VideoConfig
    frame_quality: FrameQuality
    calibration: CalibrationConfig
    entry_line: EntryLine
    zones: List[Zone]
    privacy_masks: List = []

    @field_validator("zones")
    @classmethod
    def unique_zone_ids(cls, v):
        ids = [z.zone_id for z in v]
        if len(ids) != len(set(ids)):
            raise ValueError("zone_ids must be unique within a camera config")
        return v


# -----------------------------------------------------------------------------
# Thresholds config
# -----------------------------------------------------------------------------

class LineCrossingThresholds(BaseModel):
    hysteresis_frames: int = Field(ge=1, le=30)
    min_track_age_frames: int = Field(ge=1, le=60)
    cooldown_seconds: float = Field(ge=0)


class SessionThresholds(BaseModel):
    min_dwell_seconds: float = Field(ge=0)
    session_close_seconds: float = Field(gt=0)
    engagement_dwell_seconds: float = Field(ge=0)
    high_intent_min_zones: int = Field(ge=1)


class StaffScoringThresholds(BaseModel):
    long_duration_seconds: float = Field(gt=0)
    cash_zone_dominance_pct: float = Field(ge=0, le=1)
    staff_zone_dominance_pct: float = Field(ge=0, le=1)
    multi_session_threshold: int = Field(ge=1)
    confidence_threshold: float = Field(ge=0, le=1)


class ReentryThresholds(BaseModel):
    time_window_seconds: float = Field(ge=0)
    histogram_similarity_threshold: float = Field(ge=0, le=1)
    merge_confidence_threshold: float = Field(ge=0, le=1)


class ConversionThresholds(BaseModel):
    sale_match_window_seconds: float = Field(ge=0)
    cash_zone_dwell_min_seconds: float = Field(ge=0)
    purchase_likelihood_threshold: float = Field(ge=0, le=1)


class AnomalyThresholds(BaseModel):
    footfall_zscore_threshold: float = Field(gt=0)
    min_hourly_footfall_for_conversion: int = Field(ge=0)
    conversion_drop_pct: float = Field(ge=0, le=1)
    long_dwell_no_zones_seconds: float = Field(ge=0)


class ThresholdsConfig(BaseModel):
    schema_version: str
    config_version: str
    line_crossing: LineCrossingThresholds
    sessions: SessionThresholds
    staff_scoring: StaffScoringThresholds
    reentry: ReentryThresholds
    conversion: ConversionThresholds
    anomalies: AnomalyThresholds


# -----------------------------------------------------------------------------
# Models config
# -----------------------------------------------------------------------------

class DetectorConfig(BaseModel):
    model_name: str
    model_path: str
    model_version: str
    framework: str
    device: Literal["cuda", "cpu", "auto"]
    confidence_threshold: float = Field(ge=0, le=1)
    nms_iou_threshold: float = Field(ge=0, le=1)
    image_size: int = Field(ge=64, le=2048)
    classes_of_interest: List[int]


class TrackerConfig(BaseModel):
    tracker_name: str
    tracker_version: str
    config_path: str
    track_high_threshold: float = Field(ge=0, le=1)
    track_low_threshold: float = Field(ge=0, le=1)
    new_track_threshold: float = Field(ge=0, le=1)
    track_buffer: int = Field(ge=1)
    match_threshold: float = Field(ge=0, le=1)


class ModelsConfig(BaseModel):
    schema_version: str
    config_version: str
    detector: DetectorConfig
    tracker: TrackerConfig


# -----------------------------------------------------------------------------
# Store profile config
# -----------------------------------------------------------------------------

class StoreInfo(BaseModel):
    store_id: str
    store_name: str
    internal_store_code: str
    city: str
    timezone: str


class OperatingHours(BaseModel):
    open: str
    close: str
    off_hours_action: Literal["skip_detection", "continue", "log_only"]


class SalesConfig(BaseModel):
    csv_path: str
    columns: dict
    date_format: str
    time_format: str


class StoreProfileConfig(BaseModel):
    schema_version: str
    config_version: str
    store: StoreInfo
    operating_hours: OperatingHours
    sales: SalesConfig
    cameras: List[str]


# -----------------------------------------------------------------------------
# Top-level config bundle
# -----------------------------------------------------------------------------

class SystemConfig(BaseModel):
    """All configs bundled together. Exposes version info for event stamping."""
    cameras: dict   # camera_id -> CameraConfig
    thresholds: ThresholdsConfig
    models: ModelsConfig
    store_profile: StoreProfileConfig

    def version_stamp(self) -> dict:
        """Returns a dict of all config versions for event stamping & replay."""
        return {
            "thresholds_version": self.thresholds.config_version,
            "models_version": self.models.config_version,
            "store_profile_version": self.store_profile.config_version,
            "camera_versions": {
                cid: c.config_version for cid, c in self.cameras.items()
            },
            "detector_version": self.models.detector.model_version,
            "tracker_version": self.models.tracker.tracker_version,
        }


# -----------------------------------------------------------------------------
# Loader
# -----------------------------------------------------------------------------

class ConfigLoadError(Exception):
    """Raised when any config is malformed. App should refuse to start."""
    pass


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        raise ConfigLoadError(f"Config file not found: {path}")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigLoadError(f"Invalid YAML in {path}: {e}")


def load_system_config(configs_dir: str = "/app/configs") -> SystemConfig:
    """
    Loads and validates all configs. Raises ConfigLoadError on any failure.
    Call this at app startup; if it raises, the app must NOT start.
    """
    base = Path(configs_dir)

    # Load thresholds
    try:
        thresholds = ThresholdsConfig(**_load_yaml(base / "thresholds.yaml"))
    except ValidationError as e:
        raise ConfigLoadError(f"thresholds.yaml validation failed:\n{e}")

    # Load models
    try:
        models = ModelsConfig(**_load_yaml(base / "models.yaml"))
    except ValidationError as e:
        raise ConfigLoadError(f"models.yaml validation failed:\n{e}")

    # Load store profile
    try:
        store_profile = StoreProfileConfig(**_load_yaml(base / "store_profile.yaml"))
    except ValidationError as e:
        raise ConfigLoadError(f"store_profile.yaml validation failed:\n{e}")

    # Load every camera referenced in the store profile
    cameras: dict = {}
    cameras_dir = base / "cameras"
    for cam_id in store_profile.cameras:
        cam_file = cameras_dir / f"{cam_id}.yaml"
        try:
            cam = CameraConfig(**_load_yaml(cam_file))
        except ValidationError as e:
            raise ConfigLoadError(f"{cam_file.name} validation failed:\n{e}")
        if cam.camera_id != cam_id:
            raise ConfigLoadError(
                f"{cam_file.name}: camera_id '{cam.camera_id}' does not match "
                f"filename-derived id '{cam_id}'"
            )
        cameras[cam_id] = cam

    return SystemConfig(
        cameras=cameras,
        thresholds=thresholds,
        models=models,
        store_profile=store_profile,
    )