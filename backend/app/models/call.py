"""
Call Sessions, Turns, Events, Intent Logs, and Errors ORM Models for CityLinc.
Preserves strict caller privacy:
- Real phone numbers are hashed (SHA-256) and masked (e.g., +91 98*** **321).
- Browser sessions do NOT possess a phone number or caller_hash (kept cleanly separate).
- Never generates synthetic phone numbers.
"""
from typing import List, Optional, Any
from sqlalchemy import (
    Integer,
    String,
    Float,
    Boolean,
    Text,
    JSON,
    ForeignKey,
    UniqueConstraint,
    Index,
    DateTime,
    CheckConstraint,
    func,
)
from sqlalchemy.orm import relationship, Mapped, mapped_column
from backend.app.database.base import Base


class DailyCallCounter(Base):
    """
    Atomic daily call counter for telephony caller rate-limiting (3 connected calls/day in IST).
    Guarantees concurrency-safe rate enforcement at the database constraint level.
    """
    __tablename__ = "daily_call_counters"
    __table_args__ = (
        CheckConstraint(
            "connected_count >= 0 AND connected_count <= 3",
            name="chk_connected_count_max_limit"
        ),
    )

    caller_hash: Mapped[str] = mapped_column(String(64), primary_key=True)  # SHA-256 of normalized phone
    ist_date: Mapped[str] = mapped_column(String(10), primary_key=True)  # YYYY-MM-DD
    connected_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<DailyCallCounter(caller={self.caller_hash[:8]}..., date='{self.ist_date}', count={self.connected_count})>"


class CallSession(Base):
    """
    Durable call session record for both Telephony and Web Browser channels.
    Browser sessions use channel='browser' with caller_hash=None and caller_masked=None.
    Telephony sessions use provider_call_id and hashed/masked caller identity.
    """
    __tablename__ = "call_sessions"
    __table_args__ = (
        Index("idx_call_sessions_lookup", "caller_hash", "ist_date", "status"),
        Index("idx_call_sessions_channel_date", "channel", "ist_date"),
    )

    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    channel: Mapped[str] = mapped_column(
        String(32), nullable=False, default="browser", index=True
    )  # 'browser', 'telephony', 'voicelink'
    provider_call_id: Mapped[Optional[str]] = mapped_column(
        String(128), unique=True, nullable=True, index=True
    )  # Exotel / VoiceLink Call SID
    caller_hash: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )  # NULL for browser sessions
    caller_masked: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True
    )  # e.g. +91 98*** **321, NULL for browser
    ist_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)  # YYYY-MM-DD
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="initiated", index=True
    )  # 'initiated', 'connected', 'completed', 'failed', 'rejected_limit'
    current_language: Mapped[str] = mapped_column(String(10), nullable=False, default="mr-IN")
    has_explicit_language_preference: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    connected_at: Mapped[Optional[DateTime]] = mapped_column(DateTime(timezone=True), nullable=True)
    disconnected_at: Mapped[Optional[DateTime]] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_at: Mapped[Optional[DateTime]] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    termination_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # Relationships
    turns: Mapped[List["CallTurn"]] = relationship(
        "CallTurn", back_populates="session", cascade="all, delete-orphan", order_by="CallTurn.turn_number"
    )
    events: Mapped[List["CallEvent"]] = relationship(
        "CallEvent", back_populates="session", cascade="all, delete-orphan", order_by="CallEvent.created_at"
    )
    intent_logs: Mapped[List["IntentLog"]] = relationship(
        "IntentLog", back_populates="session", cascade="all, delete-orphan", order_by="IntentLog.created_at"
    )
    system_errors: Mapped[List["SystemError"]] = relationship(
        "SystemError", back_populates="session", cascade="all, delete-orphan", order_by="SystemError.created_at"
    )

    def __repr__(self) -> str:
        return f"<CallSession(id='{self.session_id}', ch='{self.channel}', status='{self.status}', dur={self.duration_seconds}s)>"


class CallTurn(Base):
    """
    Individual conversational turn within a call session.
    Records user utterance, assistant reply, recognized intent, and turn metrics.
    """
    __tablename__ = "call_turns"
    __table_args__ = (
        UniqueConstraint("session_id", "turn_number", name="uq_call_turns_session_turn"),
        Index("idx_call_turns_session_number", "session_id", "turn_number"),
    )

    turn_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("call_sessions.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    turn_number: Mapped[int] = mapped_column(Integer, nullable=False)
    user_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    user_audio_duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    assistant_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    intent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    language: Mapped[str] = mapped_column(String(10), nullable=False, default="mr-IN")
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    is_interrupted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    session: Mapped["CallSession"] = relationship("CallSession", back_populates="turns")

    def __repr__(self) -> str:
        return f"<CallTurn(turn_id={self.turn_id}, session='{self.session_id}', num={self.turn_number}, intent='{self.intent}')>"


class CallEvent(Base):
    """
    Granular lifecycle and operational event logs for calls (e.g. barge_in, stt_final, timeout_warning).
    """
    __tablename__ = "call_events"
    __table_args__ = (
        Index("idx_call_events_session_type", "session_id", "event_type"),
    )

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("call_sessions.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    event_payload: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    session: Mapped["CallSession"] = relationship("CallSession", back_populates="events")

    def __repr__(self) -> str:
        return f"<CallEvent(id={self.event_id}, session='{self.session_id}', type='{self.event_type}')>"


class IntentLog(Base):
    """
    Detailed NLU and intent classification audit log per utterance.
    Tracks raw user text, detected intent, extracted entities, and confidence.
    """
    __tablename__ = "intent_logs"
    __table_args__ = (
        Index("idx_intent_logs_intent_lang", "detected_intent", "language"),
    )

    log_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("call_sessions.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    turn_number: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_utterance: Mapped[str] = mapped_column(Text, nullable=False)
    detected_intent: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    extracted_entities: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)  # origin, destination, hospital
    language: Mapped[str] = mapped_column(String(10), nullable=False)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    session: Mapped["CallSession"] = relationship("CallSession", back_populates="intent_logs")

    def __repr__(self) -> str:
        return f"<IntentLog(id={self.log_id}, intent='{self.detected_intent}', lang='{self.language}')>"


class SystemError(Base):
    """
    Audited system, integration, or audio pipeline error.
    Used for telemetry, monitoring, and error rate tracking.
    """
    __tablename__ = "system_errors"
    __table_args__ = (
        Index("idx_system_errors_component_type", "component", "error_type"),
    )

    error_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[Optional[str]] = mapped_column(
        String(128), ForeignKey("call_sessions.session_id", ondelete="SET NULL"), nullable=True, index=True
    )
    component: Mapped[str] = mapped_column(
        String(64), nullable=False, index=True
    )  # 'stt', 'tts', 'route_engine', 'websocket', 'telephony'
    error_type: Mapped[str] = mapped_column(String(128), nullable=False)
    error_message: Mapped[str] = mapped_column(Text, nullable=False)
    stack_trace: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    session: Mapped[Optional["CallSession"]] = relationship("CallSession", back_populates="system_errors")

    def __repr__(self) -> str:
        return f"<SystemError(id={self.error_id}, comp='{self.component}', type='{self.error_type}')>"

