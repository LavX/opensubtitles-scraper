"""Pydantic models for API requests and responses"""

import re
from typing import List, Optional, Dict, Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator
from datetime import datetime

from ..utils.url_validator import ALLOWED_HOSTS

_SUBTITLE_ID_RE = re.compile(r"^[0-9]{1,20}$")


class SearchRequest(BaseModel):
    """Request model for search endpoints"""
    query: str = Field(..., max_length=500, description="Search query (movie/show title)")
    year: Optional[int] = Field(None, description="Release year")
    imdb_id: Optional[str] = Field(None, description="IMDB ID")
    kind: Optional[str] = Field("movie", description="Content type: 'movie' or 'episode'")


class SearchResult(BaseModel):
    """Response model for search results"""
    title: str
    year: Optional[int] = None
    imdb_id: Optional[str] = None
    url: Optional[str] = None
    subtitle_count: int = 0
    kind: str = "movie"


class SearchResponse(BaseModel):
    """Response model for search endpoints"""
    results: List[SearchResult]
    total: int
    query: str


class SubtitleRequest(BaseModel):
    """Request model for subtitle listings"""
    movie_url: str = Field(..., description="Movie/show URL from search results")
    languages: Optional[List[str]] = Field(None, description="Language codes to filter")
    season: Optional[int] = Field(None, description="Season number for TV episodes")
    episode: Optional[int] = Field(None, description="Episode number for TV episodes")

    @field_validator("movie_url")
    @classmethod
    def validate_movie_url(cls, v: str) -> str:
        parsed = urlparse(v)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")
        if parsed.hostname not in ALLOWED_HOSTS:
            raise ValueError(f"URL host not allowed: {parsed.hostname}")
        return v


class SubtitleInfo(BaseModel):
    """Response model for subtitle information"""
    subtitle_id: str
    language: str
    filename: str
    release_name: str
    uploader: str
    download_count: int = 0
    rating: float = 0.0
    hearing_impaired: bool = False
    forced: bool = False
    fps: Optional[float] = None
    download_url: Optional[str] = None
    upload_date: Optional[datetime] = None


class SubtitleResponse(BaseModel):
    """Response model for subtitle listings"""
    subtitles: List[SubtitleInfo]
    total: int
    movie_url: str


class DownloadRequest(BaseModel):
    """Request model for subtitle download"""
    subtitle_id: str = Field(..., description="Subtitle ID to download")
    download_url: str = Field(..., description="Download URL")

    @field_validator("subtitle_id")
    @classmethod
    def validate_subtitle_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not _SUBTITLE_ID_RE.match(cleaned):
            raise ValueError("Invalid subtitle_id: must be numeric")
        return cleaned

    @field_validator("download_url")
    @classmethod
    def validate_download_url(cls, v: str) -> str:
        parsed = urlparse(v)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")
        if parsed.hostname not in ALLOWED_HOSTS:
            raise ValueError(f"URL host not allowed: {parsed.hostname}")
        return v


class DownloadResponse(BaseModel):
    """Response model for subtitle download"""
    filename: str
    content: str
    size: int
    encoding: str = "utf-8"


class HealthResponse(BaseModel):
    """Response model for health check"""
    status: str = "healthy"
    version: str
    uptime: float
    scraper_status: str
    flaresolverr_status: str = "not_configured"


class ErrorResponse(BaseModel):
    """Response model for errors"""
    error: str
    message: str
    details: Optional[Dict[str, Any]] = None
