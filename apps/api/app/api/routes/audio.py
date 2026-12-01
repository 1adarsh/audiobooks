import subprocess
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.services.analysis_feedback import get_feedback, save_feedback
from app.services.audio_rendering import (
    AudioGenerationCancelled,
    get_audio_path,
    render_audio,
    split_sentences,
)
from app.services.chaptering import split_story_into_chapters
from app.services.character_casting import analyze_story
from app.services.script_generation import VOICE_PROFILES, build_narration_script
from app.services.story_import import MAX_DOCUMENT_SIZE, extract_story_text

router = APIRouter(tags=["audio"])
_active_audio_generations: dict[UUID, Event] = {}
_pending_audio_cancellations: dict[UUID, float] = {}
_active_audio_generations_lock = Lock()


def _prune_pending_audio_cancellations() -> None:
    now = monotonic()
    expired_ids = [
        request_id
        for request_id, expires_at in _pending_audio_cancellations.items()
        if expires_at <= now
    ]
    for request_id in expired_ids:
        _pending_audio_cancellations.pop(request_id, None)


class NarrationScriptLine(BaseModel):
    number: int
    speaker: str
    delivery: str
    text: str = Field(min_length=1, max_length=120_000)
    is_dialogue: bool
    voice_profile: Literal[
        "gentle_female",
        "bright_female",
        "warm_male",
        "deep_male",
    ]


class AudioGenerationRequest(BaseModel):
    text: str = Field(min_length=1, max_length=120_000)
    title: str = Field(default="storybook-audio", min_length=1, max_length=120)
    chapter_count: int = Field(default=1, ge=1, le=12)
    voice_style: Literal["gentle", "expressive"] = "gentle"
    script_lines: list[NarrationScriptLine] | None = Field(default=None, max_length=250)
    chapter_texts: list[str] | None = Field(default=None, max_length=12)
    request_id: UUID | None = None


class AudioSentenceTiming(BaseModel):
    text: str
    start: float
    end: float
    word_starts: list[float]


class AudioGenerationResponse(BaseModel):
    audio_id: str
    title: str
    chapters: int
    audio_url: str
    download_url: str
    timings: list[AudioSentenceTiming]


class AudioGenerationCancellationResponse(BaseModel):
    status: Literal["cancelling"]


class StoryImportResponse(BaseModel):
    filename: str
    text: str


class StoryAnalysisRequest(BaseModel):
    text: str = Field(min_length=1, max_length=120_000)
    book_id: str = Field(default="default", min_length=1, max_length=120)


class DetectedCharacter(BaseModel):
    name: str
    mentions: int


class AnalyzedSegment(BaseModel):
    text: str
    speaker: str
    emotion: str
    emotion_confidence: float
    is_dialogue: bool


class MusicRecommendation(BaseModel):
    mood: str
    style: str
    intensity: str


class StoryAnalysisResponse(BaseModel):
    characters: list[DetectedCharacter]
    narrator_detected: bool
    segments: list[AnalyzedSegment]
    music: MusicRecommendation
    segments_analyzed: int
    total_segments: int
    truncated: bool


class StoryChapterPlanRequest(BaseModel):
    text: str = Field(min_length=1, max_length=120_000)
    chapter_count: int = Field(default=1, ge=1, le=12)


class StoryChapterPlanResponse(BaseModel):
    chapters: list[str]
    chapter_count: int


class NarrationScriptResponse(BaseModel):
    lines: list[NarrationScriptLine]
    total_lines: int
    truncated: bool


class AnalysisFeedbackRequest(BaseModel):
    book_id: str = Field(min_length=1, max_length=120)
    category: Literal["speaker", "emotion", "music_mood", "voice_profile"]
    target_text: str = Field(default="", max_length=1_000)
    corrected_value: str = Field(min_length=1, max_length=120)


class AnalysisFeedbackResponse(BaseModel):
    status: str


@router.post("/audio/import", response_model=StoryImportResponse)
async def import_story(file: UploadFile = File(...)) -> StoryImportResponse:
    filename = file.filename or ""
    content = await file.read(MAX_DOCUMENT_SIZE + 1)
    try:
        text = extract_story_text(filename, content)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    return StoryImportResponse(filename=filename, text=text)


@router.post("/audio/generate", response_model=AudioGenerationResponse)
def generate_audio(request: AudioGenerationRequest) -> AudioGenerationResponse:
    render_text = request.text
    sentence_voice_profiles = None
    chapter_sentence_counts = None
    if request.script_lines is not None:
        script_texts = [line.text for line in request.script_lines]
        if split_sentences(request.text)[: len(script_texts)] != script_texts:
            raise HTTPException(
                status_code=422,
                detail="Script lines must match the beginning of the submitted story text.",
            )
        sentence_voice_profiles = [
            line.voice_profile for line in request.script_lines
        ]
    if request.chapter_texts is not None:
        chapter_sentences = [
            split_sentences(chapter) for chapter in request.chapter_texts
        ]
        planned_text = " ".join(" ".join(request.chapter_texts).split())
        submitted_text = " ".join(request.text.split())
        if (
            len(request.chapter_texts) != request.chapter_count
            or any(not sentences for sentences in chapter_sentences)
            or [sentence for group in chapter_sentences for sentence in group]
            != split_sentences(request.text)
            or planned_text != submitted_text
        ):
            raise HTTPException(
                status_code=422,
                detail="Chapter plan must preserve the story text and requested chapter count.",
            )
        chapter_sentence_counts = [len(sentences) for sentences in chapter_sentences]

    cancellation_event: Event | None = None
    if request.request_id is not None:
        cancellation_event = Event()
        with _active_audio_generations_lock:
            _prune_pending_audio_cancellations()
            if request.request_id in _active_audio_generations:
                raise HTTPException(
                    status_code=409,
                    detail="An audio generation request with this ID is already active.",
                )
            if request.request_id in _pending_audio_cancellations:
                cancellation_event.set()
                _pending_audio_cancellations.pop(request.request_id, None)
            _active_audio_generations[request.request_id] = cancellation_event

    try:
        audio_id, chapter_total, timings = render_audio(
            render_text,
            request.chapter_count,
            request.voice_style,
            sentence_voice_profiles,
            chapter_sentence_counts,
            cancellation_event,
        )
    except AudioGenerationCancelled as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except subprocess.TimeoutExpired as error:
        raise HTTPException(status_code=504, detail="Audio generation timed out.") from error
    except subprocess.CalledProcessError as error:
        raise HTTPException(
            status_code=500,
            detail="Local speech synthesis failed. Check the configured speech engine and voice models.",
        ) from error
    finally:
        if request.request_id is not None:
            with _active_audio_generations_lock:
                _active_audio_generations.pop(request.request_id, None)

    return AudioGenerationResponse(
        audio_id=audio_id,
        title=request.title.strip() or "storybook-audio",
        chapters=chapter_total,
        audio_url=f"/api/audio/{audio_id}",
        download_url=f"/api/audio/{audio_id}/download",
        timings=[
            AudioSentenceTiming(
                text=timing.text,
                start=timing.start,
                end=timing.end,
                word_starts=timing.word_starts,
            )
            for timing in timings
        ],
    )


@router.post(
    "/audio/generate/{request_id}/cancel",
    response_model=AudioGenerationCancellationResponse,
)
def cancel_audio_generation(request_id: UUID) -> AudioGenerationCancellationResponse:
    with _active_audio_generations_lock:
        _prune_pending_audio_cancellations()
        cancellation_event = _active_audio_generations.get(request_id)
        if cancellation_event is None:
            _pending_audio_cancellations[request_id] = monotonic() + 60
        else:
            cancellation_event.set()
    return AudioGenerationCancellationResponse(status="cancelling")


@router.post("/audio/analyze", response_model=StoryAnalysisResponse)
def analyze_audio_story(request: StoryAnalysisRequest) -> StoryAnalysisResponse:
    if not request.text.strip():
        raise HTTPException(status_code=422, detail="Story text cannot be empty.")

    try:
        analysis = analyze_story(request.text, get_feedback(request.book_id))
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return StoryAnalysisResponse(**analysis)


@router.post("/audio/chapters", response_model=StoryChapterPlanResponse)
def suggest_story_chapters(
    request: StoryChapterPlanRequest,
) -> StoryChapterPlanResponse:
    if not request.text.strip():
        raise HTTPException(status_code=422, detail="Story text cannot be empty.")

    try:
        chapters = split_story_into_chapters(request.text, request.chapter_count)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return StoryChapterPlanResponse(chapters=chapters, chapter_count=len(chapters))


@router.post("/audio/script", response_model=NarrationScriptResponse)
def generate_narration_script(
    request: StoryAnalysisRequest,
) -> NarrationScriptResponse:
    if not request.text.strip():
        raise HTTPException(status_code=422, detail="Story text cannot be empty.")

    try:
        feedback = get_feedback(request.book_id)
        analysis = analyze_story(request.text, feedback)
        script = build_narration_script(
            analysis,
            request.book_id,
            feedback.get("voice_profile", {}),
        )
        assigned_profiles = {
            line["speaker"]: line["voice_profile"] for line in script["lines"]
        }
        saved_profiles = feedback.get("voice_profile", {})
        for speaker, voice_profile in assigned_profiles.items():
            if speaker not in saved_profiles:
                save_feedback(request.book_id, "voice_profile", speaker, voice_profile)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return NarrationScriptResponse(**script)


@router.post("/audio/feedback", response_model=AnalysisFeedbackResponse)
def record_analysis_feedback(
    request: AnalysisFeedbackRequest,
) -> AnalysisFeedbackResponse:
    valid_emotions = {
        "neutral",
        "happy",
        "sad",
        "angry",
        "afraid",
        "curious",
        "excited",
        "warm",
    }
    valid_music_moods = {"calm", "wonder", "tense", "reflective", "mysterious", "joyful"}
    valid_voice_profiles = set(VOICE_PROFILES)
    if request.category == "emotion" and request.corrected_value not in valid_emotions:
        raise HTTPException(status_code=422, detail="Unsupported emotion correction.")
    if request.category == "music_mood" and request.corrected_value not in valid_music_moods:
        raise HTTPException(status_code=422, detail="Unsupported music mood correction.")
    if request.category == "voice_profile" and request.corrected_value not in valid_voice_profiles:
        raise HTTPException(status_code=422, detail="Unsupported voice profile.")
    if request.category == "music_mood" and request.target_text:
        raise HTTPException(status_code=422, detail="Music mood feedback must not target text.")
    if request.category == "voice_profile" and not request.target_text.strip():
        raise HTTPException(status_code=422, detail="Voice profile feedback requires a speaker.")
    if request.category != "music_mood" and not request.target_text.strip():
        raise HTTPException(status_code=422, detail="Speaker and emotion feedback require target text.")

    try:
        save_feedback(
            request.book_id,
            request.category,
            request.target_text,
            request.corrected_value,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return AnalysisFeedbackResponse(status="saved")


def _audio_response(audio_id: str, download: bool) -> FileResponse:
    try:
        path: Path = get_audio_path(audio_id)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error

    return FileResponse(
        path,
        media_type="audio/wav",
        filename=f"{audio_id}.wav" if download else None,
    )


@router.get("/audio/{audio_id}")
def stream_audio(audio_id: str) -> FileResponse:
    return _audio_response(audio_id, download=False)


@router.get("/audio/{audio_id}/download")
def download_audio(audio_id: str) -> FileResponse:
    return _audio_response(audio_id, download=True)
