"""
Config loader and validator.

Loads all YAML configs at startup, validates them with Pydantic.
If any config is malformed, the app refuses to start. This is intentional:
silent fallback to defaults would be a form of verification hardcoding.

Camera configs use a capabilities-based structure: each camera declares
which analytics modules are calibrated for it. The pipeline runtime gates
its behavior on these capabilities — uncalibrated modules are skipped
with explicit data_quality flags instead of producing wrong numbers.

Every event the system emits carries these config versions for replay & audit.
"""
from pathlib import Path
from typing import List, Literal, Optional, Tuple

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator


# -----------------------------------------------------------------------------
# Camera config — new capabilities-based structure
# -----------------------------------------------------------------------------

class VideoConfig(BaseModel):
    path: str
    source_fps: int = Field(gt=0, le=120)
    process_every_n_frames: int = Field(ge=1, le=30)


class FrameQuality(BaseModel):
    min_brightness: float = Field(ge=0, le=255)
    max_brightness: float = Field(ge=0, le=255)
    blur_threshold: float = Field(ge=0)


class CalibrationMetadata(BaseModel):
    coordinate_space: Literal["original_frame"] = "original_frame"
    image_width: int = Field(gt=0, le=10000)
    image_height: int = Field(gt=0, le=10000)


class DetectionCapability(BaseModel):
    enabled: bool = True


class TrackingCapability(BaseModel):
    enabled: bool = True


class EntryCountingCapability(BaseModel):
    enabled: bool
    line_id: Optional[str] = None
    points: Optional[List[Tuple[float, float]]] = None
    direction: Optional[Literal[
        "positive_x", "negative_x", "positive_y", "negative_y"
    ]] = None
    reason: Optional[str] = None

    @model_validator(mode="after")
    def validate_when_enabled(self):
        if self.enabled:
            if self.line_id is None or not self.line_id.strip():
                raise ValueError(
                    "entry_counting.enabled=true requires a non-empty line_id"
                )
            if not self.points or len(self.points) != 2:
                raise ValueError(
                    "entry_counting.enabled=true requires exactly 2 line points"
                )
            if self.direction is None:
                raise ValueError(
                    "entry_counting.enabled=true requires a direction"
                )
        return self


class Zone(BaseModel):
    zone_id: str
    type: Literal["transit", "browse", "brand", "checkout", "staff", "ignore"]
    polygon: List[Tuple[float, float]]

    @field_validator("polygon")
    @classmethod
    def min_three_vertices(cls, v):
        if len(v) < 3:
            raise ValueError("zone.polygon must have at least 3 vertices")
        return v


class ZoneTrackingCapability(BaseModel):
    enabled: bool
    zones: List[Zone] = []
    reason: Optional[str] = None

    @model_validator(mode="after")
    def validate_when_enabled(self):
        if self.enabled and len(self.zones) == 0:
            raise ValueError(
                "zone_tracking.enabled=true requires at least one zone"
            )
        return self

    @field_validator("zones")
    @classmethod
    def unique_zone_ids(cls, v):
        ids = [z.zone_id for z in v]
        if len(ids) != len(set(ids)):
            raise ValueError("zone_ids must be unique within a camera config")
        return v


class TransactionCorrelationCapability(BaseModel):
    enabled: bool
    reason: Optional[str] = None


class Capabilities(BaseModel):
    detection: DetectionCapability
    tracking: TrackingCapability
    entry_counting: EntryCountingCapability
    zone_tracking: ZoneTrackingCapability
    transaction_correlation: TransactionCorrelationCapability


class CameraConfig(BaseModel):
    schema_version: str
    config_version: str
    camera_id: str
    store_id: str
    camera_role: str = ""
    description: str = ""
    calibration: CalibrationMetadata
    video: VideoConfig
    frame_quality: FrameQuality
    capabilities: Capabilities
    privacy_masks: List = []

    @model_validator(mode="after")
    def validate_geometry_bounds(self):
        """Verify that all calibrated coordinates fall within image bounds."""
        w = self.calibration.image_width
        h = self.calibration.image_height

        # Entry line bounds check
        if self.capabilities.entry_counting.enabled:
            pts = self.capabilities.entry_counting.points or []
            for i, (x, y) in enumerate(pts):
                if not (0 <= x <= w) or not (0 <= y <= h):
                    raise ValueError(
                        f"entry_counting line point {i} ({x},{y}) "
                        f"is outside image bounds {w}x{h}"
                    )

        # Zone polygon bounds check
        if self.capabilities.zone_tracking.enabled:
            for z in self.capabilities.zone_tracking.zones:
                for i, (x, y) in enumerate(z.polygon):
                    if not (0 <= x <= w) or not (0 <= y <= h):
                        raise ValueError(
                            f"zone '{z.zone_id}' polygon vertex {i} ({x},{y}) "
                            f"is outside image bounds {w}x{h}"
                        )

        return self


# -----------------------------------------------------------------------------
# Thresholds config (unchanged from before)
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
# Models config (unchanged)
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
# Store profile config (unchanged)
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
    processing_order: Optional[List[str]] = None


# -----------------------------------------------------------------------------
# Top-level bundle
# -----------------------------------------------------------------------------

class SystemConfig(BaseModel):
    cameras: dict
    thresholds: ThresholdsConfig
    models: ModelsConfig
    store_profile: StoreProfileConfig

    def version_stamp(self) -> dict:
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

    def capability_summary(self) -> dict:
        """Returns a per-camera capabilities summary for /config/capabilities endpoint."""
        out = {}
        for cid, cam in self.cameras.items():
            caps = cam.capabilities
            out[cid] = {
                "camera_role": cam.camera_role,
                "detection": caps.detection.enabled,
                "tracking": caps.tracking.enabled,
                "entry_counting": {
                    "enabled": caps.entry_counting.enabled,
                    "line_id": caps.entry_counting.line_id,
                    "reason": caps.entry_counting.reason,
                },
                "zone_tracking": {
                    "enabled": caps.zone_tracking.enabled,
                    "zone_count": len(caps.zone_tracking.zones) if caps.zone_tracking.enabled else 0,
                    "reason": caps.zone_tracking.reason,
                },
                "transaction_correlation": {
                    "enabled": caps.transaction_correlation.enabled,
                    "reason": caps.transaction_correlation.reason,
                },
            }
        return out


# -----------------------------------------------------------------------------
# Loader
# -----------------------------------------------------------------------------

class ConfigLoadError(Exception):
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
    base = Path(configs_dir)

    try:
        thresholds = ThresholdsConfig(**_load_yaml(base / "thresholds.yaml"))
    except ValidationError as e:
        raise ConfigLoadError(f"thresholds.yaml validation failed:\n{e}")

    try:
        models = ModelsConfig(**_load_yaml(base / "models.yaml"))
    except ValidationError as e:
        raise ConfigLoadError(f"models.yaml validation failed:\n{e}")

    try:
        store_profile = StoreProfileConfig(**_load_yaml(base / "store_profile.yaml"))
    except ValidationError as e:
        raise ConfigLoadError(f"store_profile.yaml validation failed:\n{e}")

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