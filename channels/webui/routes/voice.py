"""Voice routes: speech-to-text transcription and text-to-speech streaming.

Copied from channels/webui/channel.py during the WebUI backend split. All of
these handlers are fork-specific additions and are marked "fork:".
"""

import base64

import fastapi
import core

import channels.webui.utils as utils


def register(app, channel):
    # fork: the browser records in memory and sends the audio as base64 JSON
    @app.post("/api/voice/transcribe")
    async def voice_transcribe(request: fastapi.Request):
        """Transcribes recorded audio (16kHz mono WAV, in memory) and returns the text."""
        body = await request.json()
        audio_b64 = body.get("audio_data", "")
        audio_format = body.get("format", "wav")

        if not audio_b64:
            return utils.api_result("No audio data provided", success=False)

        # fork: per-user voice language and vocabulary hint
        language = core.config.get("api", "voice_language", default="en") or "auto"
        hotwords = core.config.get("api", "voice_hotwords", default="") or ""

        try:
            text = await core.stt.transcribe(
                base64.b64decode(audio_b64),
                language=language,
                prompt=hotwords or None,
                audio_format=audio_format
            )
        except core.stt.STTError as e:
            return utils.api_result(str(e), success=False)
        except Exception as e:
            return utils.api_result(f"Transcription failed: {core.detail_error(e)}", success=False)

        return utils.api_result({"text": text}, success=True)

    # fork: plan first, then stream each piece so playback can start early
    @app.post("/api/voice/speech_plan")
    async def voice_speech_plan(request: fastapi.Request):
        """Splits reply text into speakable pieces, cleaned for reading aloud."""
        if not core.tts.server_url():
            return utils.api_result("Reading aloud is not configured (tts_server_url)", success=False)
        body = await request.json()
        text = str(body.get("text") or "")[:100_000]
        try:
            pieces = core.tts.plan(text)
        except Exception as e:
            return utils.api_result(
                f"Could not prepare the text for speech: {core.detail_error(e)}", success=False)
        return utils.api_result({"pieces": pieces}, success=True)

    @app.post("/api/voice/speak")
    async def voice_speak(request: fastapi.Request):
        """Streams one planned piece as raw PCM from the TTS server."""
        body = await request.json()
        text = str(body.get("text") or "").strip()[:core.tts.MAX_PIECE_CHARS + 100]
        if not text:
            return utils.api_result("No text to speak", success=False)
        try:
            sample_rate, chunks = await core.tts.open_speech(text, str(body.get("language") or ""))
        except core.tts.TTSError as e:
            return utils.api_result(str(e), success=False)
        except Exception as e:
            return utils.api_result(f"Speech failed: {core.detail_error(e)}", success=False)
        return fastapi.responses.StreamingResponse(
            chunks, media_type="audio/pcm",
            headers={"X-Sample-Rate": str(sample_rate), "Cache-Control": "no-store"}
        )
