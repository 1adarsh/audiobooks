import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException

from app.api.routes.audio import (
    AudioGenerationRequest,
    cancel_audio_generation,
    generate_audio,
)
from app.services.audio_rendering import AudioGenerationCancelled


class AudioCancellationTests(unittest.TestCase):
    def test_cancel_endpoint_stops_an_active_generation(self) -> None:
        request_id = uuid4()
        generation_started = Event()

        def wait_for_cancellation(*args):
            cancellation_event = args[-1]
            generation_started.set()
            if not cancellation_event.wait(timeout=2):
                raise TimeoutError("Cancellation request was not received.")
            raise AudioGenerationCancelled("Audio generation was cancelled.")

        request = AudioGenerationRequest(text="A little story.", request_id=request_id)
        with patch("app.api.routes.audio.render_audio", side_effect=wait_for_cancellation):
            with ThreadPoolExecutor(max_workers=1) as executor:
                generation = executor.submit(generate_audio, request)
                self.assertTrue(generation_started.wait(timeout=2))

                cancellation = cancel_audio_generation(request_id)
                self.assertEqual(cancellation.status, "cancelling")

                with self.assertRaises(HTTPException) as raised:
                    generation.result(timeout=2)

        self.assertEqual(raised.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
