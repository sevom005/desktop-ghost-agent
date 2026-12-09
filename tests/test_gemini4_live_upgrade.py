"""
Unit Tests for Gemini 4 Live Upgrade
====================================
Verifies:
  1. Unified gemini-4-live model and resolve_thinking_config() for off/minimal/low/medium/high.
  2. LiveBridge._build_live_config() attaches ProactivityConfig (proactive_video) and TurnCoverage.
  3. _receive_loop() reads server_content.interaction_status (IN_PROGRESS vs IDLE).
  4. _handle_function_call() omits FunctionResponse.scheduling in deep thinking mode.
  5. LiveBridge.update_session_context() delegates to session.send_context_update().
  6. ScreenStreamer proactive_mode uses PROACTIVE_HEARTBEAT_SEC.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from google.genai import types

from live.live_bridge import (
    GEMINI_LIVE_MODEL,
    LiveBridge,
    is_proactive_video_enabled,
    resolve_thinking_config,
)
from live.screen_streamer import ScreenStreamer


def test_unified_model_and_thinking_resolution():
    assert GEMINI_LIVE_MODEL == "gemini-4-live"

    cfg_off, _, deep_off = resolve_thinking_config("off")
    assert cfg_off is None
    assert deep_off is False

    cfg_min, _, deep_min = resolve_thinking_config("minimal")
    assert cfg_min is not None
    assert cfg_min.thinking_level == types.ThinkingLevel.MINIMAL
    assert deep_min is False

    for lvl, enum_val in [
        ("low", types.ThinkingLevel.LOW),
        ("medium", types.ThinkingLevel.MEDIUM),
        ("high", types.ThinkingLevel.HIGH),
    ]:
        cfg, _, is_deep = resolve_thinking_config(lvl)
        assert cfg is not None
        assert cfg.thinking_level == enum_val
        assert is_deep is True


def test_proactive_video_env_helper(monkeypatch):
    monkeypatch.setenv("GHOST_PROACTIVE_VIDEO", "true")
    assert is_proactive_video_enabled() is True
    monkeypatch.setenv("GHOST_PROACTIVE_VIDEO", "false")
    assert is_proactive_video_enabled() is False


def test_build_live_config_proactive_video_and_api_version():
    bridge = LiveBridge()
    thinking_cfg, _, _ = resolve_thinking_config("low")

    cfg_on = bridge._build_live_config(
        voice_name="Puck",
        thinking_cfg=thinking_cfg,
        proactive_video=True,
        api_version="v1beta",
        full_instruction="Test instruction",
    )
    assert cfg_on.proactivity.proactive_audio is True
    assert cfg_on.proactivity.proactive_video is True
    assert (
        cfg_on.realtime_input_config.turn_coverage
        == types.TurnCoverage.TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO
    )
    assert cfg_on.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert cfg_on.http_options.api_version == "v1beta"

    cfg_off = bridge._build_live_config(
        voice_name="Puck",
        thinking_cfg=None,
        proactive_video=False,
        api_version="v1beta",
        full_instruction="Test instruction",
    )
    assert cfg_off.proactivity.proactive_audio is True
    assert cfg_off.proactivity.proactive_video is None
    assert cfg_off.thinking_config is None


def test_receive_loop_respects_server_content_interaction_status():
    async def _run():
        bridge = LiveBridge()
        bridge._running = True
        bridge._stop_event = asyncio.Event()
        bridge.audio_io = MagicMock()

        msg_in_progress = SimpleNamespace(
            session_resumption_update=None,
            server_content=SimpleNamespace(
                model_turn=None,
                interrupted=False,
                input_transcription=None,
                output_transcription=None,
                turn_complete=True,
                interaction_status=types.InteractionStatus.IN_PROGRESS,
            ),
            tool_call=None,
            go_away=None,
        )
        msg_idle = SimpleNamespace(
            session_resumption_update=None,
            server_content=SimpleNamespace(
                model_turn=None,
                interrupted=False,
                input_transcription=None,
                output_transcription=None,
                turn_complete=True,
                interaction_status=types.InteractionStatus.IDLE,
            ),
            tool_call=None,
            go_away=SimpleNamespace(time_left="0s"),
        )

        class FakeSession:
            def __init__(self):
                self._calls = 0

            async def receive(self):
                self._calls += 1
                if self._calls == 1:
                    yield msg_in_progress
                    # Assert turn was NOT prematurely marked complete while IN_PROGRESS
                    assert bridge.audio_io.mark_turn_complete.call_count == 0
                    yield msg_idle
                bridge._running = False

        await bridge._receive_loop(FakeSession())
        assert bridge.audio_io.mark_turn_complete.call_count == 1

    asyncio.run(_run())


def test_handle_function_call_omits_scheduling_in_deep_thinking(monkeypatch):
    async def _run():
        loop = asyncio.get_running_loop()
        session = MagicMock()
        session.send_tool_response = AsyncMock()
        monkeypatch.setattr("live.live_bridge.dispatch_tool", lambda name, args: "Remembered.")

        call = SimpleNamespace(
            id="call-1",
            name="remember_fact",
            args={"fact": "likes dark mode", "category": "preference"},
        )

        # Fast mode -> includes scheduling
        bridge_fast = LiveBridge()
        bridge_fast._is_deep_thinking = False
        await bridge_fast._handle_function_call(session, call, loop)
        fast_resp = session.send_tool_response.call_args.kwargs["function_responses"][0]
        assert fast_resp.scheduling == types.FunctionResponseScheduling.SILENT

        # Deep thinking mode -> omits scheduling
        session.send_tool_response.reset_mock()
        bridge_deep = LiveBridge()
        bridge_deep._is_deep_thinking = True
        await bridge_deep._handle_function_call(session, call, loop)
        deep_resp = session.send_tool_response.call_args.kwargs["function_responses"][0]
        assert deep_resp.scheduling is None

    asyncio.run(_run())


def test_update_session_context_calls_send_context_update():
    async def _run():
        bridge = LiveBridge()
        assert await bridge.update_session_context(system_instruction="hi") is False

        mock_session = MagicMock()
        mock_session.send_context_update = AsyncMock()
        bridge._session = mock_session

        ok = await bridge.update_session_context(system_instruction="Updated prompt", tools=[])
        assert ok is True
        mock_session.send_context_update.assert_awaited_once_with(
            system_instruction="Updated prompt",
            tools=[],
        )

    asyncio.run(_run())


def test_screen_streamer_proactive_heartbeat():
    s_default = ScreenStreamer(session=MagicMock(), proactive_mode=False)
    assert s_default._heartbeat_sec == ScreenStreamer.HEARTBEAT_SEC

    s_proactive = ScreenStreamer(session=MagicMock(), proactive_mode=True)
    assert s_proactive._heartbeat_sec == ScreenStreamer.PROACTIVE_HEARTBEAT_SEC
