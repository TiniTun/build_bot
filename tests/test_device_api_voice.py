"""Tests for ``POST /device/v1/voice``."""

import asyncio
import io
import threading
import unittest
import wave

from tests.device_api_helpers import DESK, DeviceApiTestBase

RATE = 16000


def wav(seconds: float) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"\x00\x00" * int(RATE * seconds))
    return buf.getvalue()


class FakeTranscriber:
    def __init__(self):
        self.calls: list[tuple[int, str, str | None]] = []
        self.result = "купить молоко"
        self.error: Exception | None = None
        self.delay = 0.0

    async def transcribe(self, audio: bytes, *, filename: str, content_type: str | None = None) -> str:
        self.calls.append((len(audio), filename, content_type))
        await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


class VoiceTestBase(DeviceApiTestBase):
    voice = {"enabled": True, "max_duration_seconds": 2, "max_file_size_mb": 1}

    def setUp(self):
        self.transcriber = FakeTranscriber()
        super().setUp()
        self.start_channel()

    def post(self, body: bytes, msg_id: str | None = None, headers: dict | None = None):
        h = {**DESK, "Content-Type": "audio/wav"}
        if msg_id is not None:
            h["X-Client-Msg-Id"] = msg_id
        h.update(headers or {})
        return self.client.post("/device/v1/voice", content=body, headers=h)


class DeviceVoiceTests(VoiceTestBase, unittest.TestCase):
    def test_voice_ok(self):
        r = self.post(wav(seconds=1), msg_id="abc12345")
        self.assertEqual(
            (r.status_code, r.json()),
            (202, {"accepted": True, "transcript": "купить молоко", "cursor": 0}),
        )
        self.assertEqual(self.seen, [("купить молоко", "platform-device:desk")])
        self.assertEqual(self.transcriber.calls[0][1:], ("voice.wav", "audio/wav"))

    def test_voice_requires_token(self):
        r = self.client.post("/device/v1/voice", content=wav(seconds=1))
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.transcriber.calls, [])

    def test_retry_with_same_id_does_not_run_agent_twice(self):
        first = self.post(wav(seconds=1), msg_id="abc12345")
        again = self.post(wav(seconds=1), msg_id="abc12345")
        self.assertEqual((again.status_code, again.json()), (first.status_code, first.json()))
        self.assertEqual((len(self.transcriber.calls), len(self.seen)), (1, 1))

    def test_concurrent_retry_with_same_id_runs_agent_once(self):
        self.transcriber.delay = 0.3
        results = []

        def send():
            r = self.post(wav(seconds=1), msg_id="abc12345")
            results.append((r.status_code, r.json()))

        threads = [threading.Thread(target=send) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][0], 202)
        self.assertEqual((len(self.transcriber.calls), len(self.seen)), (1, 1))

    def test_concurrent_failure_is_shared_and_retryable(self):
        self.transcriber.delay = 0.3
        self.transcriber.error = RuntimeError("boom")
        codes = []

        def send():
            codes.append(self.post(wav(seconds=1), msg_id="abc12345").status_code)

        threads = [threading.Thread(target=send) for _ in range(2)]
        with self.assertLogs("server.device_api", level="ERROR"):
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
        self.assertEqual((codes, len(self.transcriber.calls)), ([502, 502], 1))
        self.transcriber.error = None
        self.transcriber.delay = 0.0
        self.assertEqual(self.post(wav(seconds=1), msg_id="abc12345").status_code, 202)

    def test_duplicate_does_not_hang_when_first_attempt_crashes(self):
        self.transcriber.delay = 0.3
        original = self.outbox.last_id

        def crash(device_id):
            raise OSError("disk gone")

        self.outbox.last_id = crash
        codes = []

        def send():
            try:
                codes.append(self.post(wav(seconds=1), msg_id="abc12345").status_code)
            except OSError:
                codes.append("crash")

        threads = [threading.Thread(target=send) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.outbox.last_id = original
        self.assertEqual(sorted(map(str, codes)), ["503", "crash"])

    def test_dropped_submit_is_503_and_not_remembered(self):
        async def failing(text, source):
            raise RuntimeError("session store down")

        self.client.portal.call(self.channel.stop)
        self.client.portal.start_task_soon(self.channel.run, failing)
        self.client.portal.call(asyncio.sleep, 0)
        with self.assertLogs("server.device_api", level="WARNING"):
            r = self.post(wav(seconds=1), msg_id="abc12345")
        self.assertEqual((r.status_code, r.json()), (503, {"error": "not_ready"}))
        self.assertIsNone(self.outbox.recall("desk", "abc12345"))

    def test_same_id_from_other_device_is_independent(self):
        from tests.device_api_helpers import HALL

        self.post(wav(seconds=1), msg_id="abc12345")
        self.post(wav(seconds=1), msg_id="abc12345", headers=HALL)
        self.assertEqual(len(self.seen), 2)

    def test_garbage_truncated_and_empty_wav_are_400_without_transcribing(self):
        for body in (b"not a wav", wav(seconds=1)[:20], wav(seconds=0)):
            r = self.post(body)
            self.assertEqual((r.status_code, r.json()), (400, {"error": "bad_audio"}))
        self.assertEqual(self.transcriber.calls, [])

    def test_too_long_and_too_large(self):
        self.assertEqual(self.post(wav(seconds=3)).json(), {"error": "too_long"})
        r = self.post(b"x" * (1024 * 1024 + 1))
        self.assertEqual((r.status_code, r.json()), (413, {"error": "too_large"}))
        self.assertEqual(self.transcriber.calls, [])

    def test_missing_content_length_is_411(self):
        def chunks():
            yield wav(seconds=1)

        r = self.client.post(
            "/device/v1/voice", content=chunks(), headers={**DESK, "Content-Type": "audio/wav"}
        )
        self.assertEqual((r.status_code, r.json()), (411, {"error": "length_required"}))

    def test_empty_transcript_is_not_submitted(self):
        self.transcriber.result = "  "
        r = self.post(wav(seconds=1), msg_id="abc12345")
        self.assertEqual((r.status_code, r.json()["accepted"], self.seen), (200, False, []))
        self.assertEqual(r.json(), {"accepted": False, "transcript": "", "cursor": 0})
        again = self.post(wav(seconds=1), msg_id="abc12345")
        self.assertEqual((again.status_code, len(self.transcriber.calls)), (200, 1))

    def test_transcriber_failure_is_502_and_retryable(self):
        self.transcriber.error = RuntimeError("boom")
        with self.assertLogs("server.device_api", level="ERROR"):
            r = self.post(wav(seconds=1), msg_id="abc12345")
        self.assertEqual((r.status_code, r.json()), (502, {"error": "transcription_failed"}))
        self.transcriber.error = None
        self.assertEqual(self.post(wav(seconds=1), msg_id="abc12345").status_code, 202)

    def test_bad_client_msg_id_is_400(self):
        for bad in ("short", "has space 123", "x" * 65, "abc_1234"):
            r = self.post(wav(seconds=1), msg_id=bad)
            self.assertEqual((r.status_code, r.json()), (400, {"error": "bad_request"}), bad)
        self.assertEqual(self.transcriber.calls, [])

    def test_channel_not_running_is_503_and_not_remembered(self):
        self.client.portal.call(self.channel.stop)
        with self.assertLogs("server.device_api", level="WARNING"):
            r = self.post(wav(seconds=1), msg_id="abc12345")
        self.assertEqual((r.status_code, r.json()), (503, {"error": "not_ready"}))
        self.assertIsNone(self.outbox.recall("desk", "abc12345"))


class DeviceVoiceDisabledTests(VoiceTestBase, unittest.TestCase):
    voice = {"enabled": False}

    def test_voice_disabled_is_503(self):
        r = self.post(wav(seconds=1))
        self.assertEqual((r.status_code, r.json()), (503, {"error": "voice_disabled"}))
        self.assertEqual(self.transcriber.calls, [])


class DeviceVoiceNoTranscriberTests(DeviceApiTestBase, unittest.TestCase):
    voice = {"enabled": True}

    def test_no_transcriber_is_503(self):
        r = self.client.post(
            "/device/v1/voice", content=wav(seconds=1), headers={**DESK, "Content-Type": "audio/wav"}
        )
        self.assertEqual((r.status_code, r.json()), (503, {"error": "voice_disabled"}))


if __name__ == "__main__":
    unittest.main()
