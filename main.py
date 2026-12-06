import time
from pathlib import Path
from typing import Literal, override

# NOTE: JsonValue is imported from pydantic (not typing) for Python 3.10+
# compatibility — typing.JsonValue only exists since 3.13.
from pydantic import JsonValue, ValidationError

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.message import TextPart
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.provider import Provider
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .interaction_event import VRMAvatarInteractionEvent
from .messages import (
    SetIdleMessage,
    build_performance_message,
    build_update_animations_message,
    build_update_background_message,
    build_update_character_message,
)
from .performance import Performance, match_allowed_name, parse_tagged_text
from .prompts import (
    INTERACTION_PREFIX,
    build_director_prompt,
    build_director_user_prompt,
    build_idle_prompt,
    build_interaction_identity_prompt,
)
from .stage_timing import (
    StageTimer,
    activate_stage_timer,
    deactivate_stage_timer,
    mark_stage,
)
from .websocket_server import WebSocketServer
from .wire_types import PART_LABELS, InteractionMessage, InteractionRejectedMessage

PLUGIN_NAME = "astrbot_plugin_vrm_avatar"

# Event-extras key holding the idle switch buffered by the ``set_idle``
# tool until the reply's performance is ready to be pushed (see
# ``VRMAvatarPlugin.on_decorating_result``).
_PENDING_IDLE_KEY = "vrm_avatar_pending_idle"

# Event-extras key carrying the pipeline run's StageTimer. The run starts
# either at interaction arrival (WebSocket receive loop) or at the LLM
# request stage (chat replies), and the timer is finished — summary
# logged, contextvar activated for deep stage marks — in
# ``on_decorating_result``.
_TIMING_KEY = "vrm_avatar_stage_timing"

# An accepted interaction locks ALL further interactions until the reply's
# ``performance`` broadcast clears the lock, mirroring the client-side rule.
# If no reply ever lands (pipeline error, no performable dialogue), the lock
# times out after this many seconds so the avatar never becomes permanently
# unresponsive; a WebSocket reconnect also resets it.
_INTERACTION_LOCK_TIMEOUT = 60.0

# Code-side last-resort wording per gesture, used only when the
# ``interaction.texts`` config table has no row for a (part, gesture)
# cell — a user-edited config that deleted a row, or a part newly added
# to ``InteractionPart`` before the saved config grew the matching key.
# ``{part}`` is substituted from ``PART_LABELS``. Keeping this here (not
# in the config schema) means every cell in the schema is a complete,
# literal sentence, yet a missing cell can never silently drop an
# interaction.
_DEFAULT_INTERACTION_TEXT: dict[str, str] = {
    "tap": "用户轻轻碰了碰你的{part}",
    "stroke": "用户抚摸了你的{part}",
    "pull": "用户拽了拽你的{part}",
}


def _parse_bound_session(raw: object) -> MessageSession:
    """Parse the configured interaction session into a MessageSession.

    Only a full UMO (``platform:MessageType:session_id``) is accepted.
    Empty or malformed values (including legacy bare session ids such as
    ``vrm_avatar`` or ``webchat!astrbot!<uuid>``) fall back to a fixed
    default webchat friend session used solely as the
    conversation-history anchor; its reply-text forward lands in that
    session's persisted history, which no page reads.

    Args:
        raw: The ``interaction.session`` config value.

    Returns:
        The parsed bound session.
    """
    text = str(raw or "").strip()
    if text:
        try:
            return MessageSession.from_str(text)
        except (ValueError, TypeError):
            pass
    return MessageSession("webchat", MessageType.FRIEND_MESSAGE, "vrm_avatar")


def _derive_idle_names(animations: list[object]) -> list[str]:
    """Collect the configured idle-layer animation names.

    Idle names feed the ``set_idle`` tool whitelist. Non-idle entries are
    no longer triggered during performances (the ``action`` field was
    removed) but their config is kept for future use. Names are collected
    in config order and de-duplicated, since a name is the animation's
    unique identifier on the client.
    """
    idle_names: list[str] = []
    seen: set[str] = set()
    for raw in animations or []:
        if not isinstance(raw, dict) or raw.get("layer") != "idle":
            continue
        name = raw.get("name")
        if not isinstance(name, str):
            continue
        name = name.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        idle_names.append(name)
    return idle_names


@register(
    "astrbot_plugin_vrm_avatar",
    "Dadaburger",
    "为AstrBot提供一个VRM虚拟形象的插件",
    "v1.0.1",
)
class VRMAvatarPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.ws_server = WebSocketServer(
            host=config.get("ws_host", "0.0.0.0"),
            port=config.get("ws_port", 8765),
            on_connect=self._on_client_connected,
            # Serve plugin data files (VRM / background / VRMA) over plain
            # HTTP on a configurable port so the client fetches them by URL
            # with browser caching, instead of pushing base64 over the socket.
            file_root=Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME,
            http_port=config.get("http_port", 8766),
            on_message=self._on_client_message,
        )
        # Monotonic timestamp of the interaction that currently holds the
        # global lock (None = unlocked). While locked, every incoming
        # interaction is dropped until the reply's performance broadcast,
        # the timeout, or a client reconnect releases it — mirroring the
        # client-side rule of one in-flight interaction at a time.
        self._interaction_locked_at: float | None = None

    @override
    async def initialize(self):
        """Start the WebSocket server on plugin initialization."""
        await self.ws_server.start()
        # Expose the configured WS / HTTP ports to the embedded WebUI client
        # through the dashboard plugin API bridge: the sandboxed iframe page
        # cannot read localStorage, so it asks the backend for its ports
        # instead of guessing the defaults.
        self.context.register_web_api(
            "astrbot_plugin_vrm_avatar/client_info",
            self._handle_client_info,
            ["GET"],
            "VRM avatar client connection info",
        )

    async def _handle_client_info(self) -> dict:
        """Return the live WebSocket and HTTP file server ports."""
        return {"ws_port": self.ws_server.port, "http_port": self.ws_server.http_port}

    @override
    async def terminate(self):
        """Shut down the WebSocket server on plugin destruction."""
        await self.ws_server.stop()

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        # The main LLM now generates natural replies; only the standby-pose
        # tool usage is still taught via the system prompt. The system
        # prompt is rebuilt from the persona on every request, so appending
        # here will not duplicate across turns.
        timer = event.get_extra(_TIMING_KEY)
        if not isinstance(timer, StageTimer):
            timer = StageTimer("chat")
            event.set_extra(_TIMING_KEY, timer)
        # Reaching here means the event was dequeued and the request is
        # being built: for interactions this measures the event-queue wait
        # plus persona/history assembly, before the main LLM call itself.
        timer.mark("llm_request")
        idle_names = _derive_idle_names(self.config.get("vrma_animations", []))
        if idle_names:
            req.system_prompt += "\n\n" + build_idle_prompt(idle_names)
        # Identity declaration for interaction events (see SPEC FR-27a):
        # platforms like QQ official never supply real nicknames, so the
        # plugin tells the model directly that [互动] messages come from
        # the master. It goes into the CURRENT TURN's user-side content —
        # the system prompt stays byte-identical across all requests so
        # provider prompt prefix caching is preserved. Chat requests are
        # untouched.
        if isinstance(event, VRMAvatarInteractionEvent):
            req.extra_user_content_parts.append(
                TextPart(text=build_interaction_identity_prompt()).mark_as_temp()
            )

    @filter.llm_tool(name="set_idle")
    async def set_idle(self, event: AstrMessageEvent, idle_name: str):
        """切换虚拟形象的待机姿态（Base 层待机动画变体）。待机姿态是持续状态，只在角色的情绪或状态发生持久变化、希望形象静止时以不同姿态待机时调用；不要频繁调用，同一姿态会保持到下一次切换。

        Args:
            idle_name(string): 待机动画变体名，必须逐字使用当前可用的待机动画名
        """
        idle_names = _derive_idle_names(self.config.get("vrma_animations", []))
        if not idle_names:
            return "当前没有配置任何待机动画，无法切换。"
        name = match_allowed_name(idle_name.strip(), idle_names)
        if name is None:
            return f"无效的待机动画名：{idle_name}。可用值：{'、'.join(idle_names)}"
        # Buffer the switch on the event instead of sending immediately:
        # the tool fires mid-generation, while the reply's performance
        # pipeline (director + TTS + alignment) is still seconds away.
        # The switch is flushed in on_decorating_result right before the
        # performance message so the pose change lands together with the
        # speech instead of leaving the avatar posing in silence.
        event.set_extra(_PENDING_IDLE_KEY, name)
        return f"已切换待机动画：{name}。"

    @filter.on_decorating_result(priority=-100)
    async def on_decorating_result(self, event: AstrMessageEvent):
        # The raw reply is decoupled from performance control: the chat
        # result chain is left untouched, and only the avatar client
        # receives the extracted performances. The idle switch buffered
        # by the set_idle tool is flushed here as well, right before the
        # performance message, so the pose change lands together with
        # the speech; a no-text turn still switches the pose alone.
        pending_idle = event.get_extra(_PENDING_IDLE_KEY)
        event.set_extra(_PENDING_IDLE_KEY, None)

        result = event.get_result()
        text = ""
        if result is not None and result.chain:
            for comp in result.chain:
                if isinstance(comp, Plain):
                    text += comp.text
        text = text.strip()

        # Stage timing: the run's timer was started either at interaction
        # arrival or at the LLM request stage; reaching here means the main
        # LLM reply is complete. The timer is activated as the task's
        # current timer for the performance build so deep helpers (TTS,
        # alignment) can mark milestones, and its summary is logged whether
        # the build completes, degrades, or aborts early.
        timer = event.get_extra(_TIMING_KEY)
        if not isinstance(timer, StageTimer):
            timer = StageTimer("reply")
            event.set_extra(_TIMING_KEY, timer)
        timer.mark("reply_ready")
        token = activate_stage_timer(timer)
        try:
            # Interaction events are synthetic: their platform ``send`` is a
            # no-op, so without this forward the reply text would only reach
            # the avatar client. Forward the raw reply to the session bound
            # in ``interaction.session`` so users chatting there also see
            # what the avatar said. Normal chat replies are skipped: their
            # platform already delivers the result chain itself. Whether the
            # forward is real-time depends on the platform (persistent
            # connections: yes; webchat: only during an active stream,
            # otherwise persisted to message history).
            if text and isinstance(event, VRMAvatarInteractionEvent):
                try:
                    await self.context.send_message(
                        str(event.session), MessageChain(chain=[Plain(text)])
                    )
                except Exception as e:
                    logger.warning(
                        f"[Interaction] failed to forward reply to bound session: {e}"
                    )

            if not text and not pending_idle:
                return
            if self.ws_server.client_count == 0:
                if pending_idle:
                    logger.info(
                        f"[Performance] idle {pending_idle} dropped: no avatar client online"
                    )
                return

            if pending_idle:
                try:
                    await self.ws_server.send_message(SetIdleMessage(name=pending_idle))
                except Exception as e:
                    logger.warning(f"[Failed to send idle switch]: {e}")
                else:
                    logger.info(f"[Performance] idle: {pending_idle}")

            if text:
                await self._perform_and_send(event.message_str or "", text)
        finally:
            deactivate_stage_timer(token)
            timer.log_summary()

    async def _perform_and_send(self, user_message: str, text: str) -> None:
        """Direct a raw reply into performances and push them to clients.

        Shared by the chat-reply path (``on_decorating_result``) and the
        interaction path (``_on_client_message`` dispatches a pipeline
        event whose reply lands back in ``on_decorating_result``): the
        text goes
        through the director model for emotion tagging, then through the
        TTS + alignment pipeline, and the resulting performance message is
        broadcast to every connected avatar client.

        Args:
            user_message: The triggering user-side text, used only as
                scene context for the director; may be empty.
            text: The raw reply text to perform.
        """
        performances = await self._direct_performances(user_message, text)
        if not performances:
            return
        message_data = await build_performance_message(
            self.context,
            self.config.get("tts_provider_id", ""),
            performances,
            self.config.get("forced_alignment", {}),
            self.config.get("tts_insert_emotion_tags", False),
        )
        try:
            await self.ws_server.send_message(message_data)
        except Exception as e:
            logger.warning(f"[Failed to send performance data]: {e}")
            return
        mark_stage("broadcast_done")
        # The reply landed: any in-flight interaction can be considered
        # answered, so release the interaction lock (the client resumes
        # sending interactions on receiving this same broadcast).
        self._interaction_locked_at = None

    async def _direct_performances(
        self,
        user_message: str,
        text: str,
    ) -> list[Performance]:
        """Insert emotion tags into a raw reply via the configured director
        model, falling back to the whole reply as a single dialogue beat.

        The director model (configured by ``director_provider_id``)
        receives the triggering user message (for scene context) plus the
        raw reply and returns the same text with inline ``[emotion]`` tags;
        the parser splits that into segments at tag boundaries and
        validates each tag against the fixed 24-word vocabulary (intensity
        is no longer generated, it stays at the fixed default). When no
        director is configured, or its call/parse fails, the reply is
        forwarded whole with the default neutral emotion, so the avatar
        still speaks the entire reply.

        Args:
            user_message: The triggering user-side text, used only as
                scene context; may be empty.
            text: The raw reply text to orchestrate.

        Returns:
            The ordered list of performances, or an empty list when the
            reply contains no performable dialogue.
        """
        provider_id = self.config.get("director_provider_id", "")
        provider = self.context.get_provider_by_id(provider_id) if provider_id else None
        # Only chat providers expose text_chat; other provider types (TTS/STT,
        # etc.) are not usable as the director, so fall back to the whole text.
        if not isinstance(provider, Provider):
            logger.info(
                "[Performance] no valid director configured, using whole text as one beat"
            )
        else:
            try:
                resp = await provider.text_chat(
                    prompt=build_director_user_prompt(user_message, text),
                    system_prompt=build_director_prompt(),
                )
            except Exception as e:
                logger.warning(f"[Director request failed]: {e}")
            else:
                performances = parse_tagged_text((resp.completion_text or "").strip())
                if performances:
                    mark_stage("director_done")
                    return performances
                logger.warning(
                    "[Performance] director output unparsable, using whole text as one beat"
                )
        mark_stage("director_fallback")
        # Fallback: the whole reply becomes a single dialogue beat.
        return [Performance(text=text.strip())]

    async def _on_client_message(self, payload: dict[str, JsonValue]) -> None:
        """Handle messages sent by avatar clients over the WebSocket.

        Currently only ``interaction`` events (the user interacted with
        the avatar's body) are understood; other types are logged at
        debug level and ignored so future client-to-server messages do
        not spam the log. The client sends only the (gesture, part)
        tuple; the description text is composed from the
        ``interaction.texts`` config table, and the LLM reaction runs in
        the pipeline without blocking this receive loop. At most one
        interaction is in flight at a time: further events are dropped
        until the reply's performance broadcast (or timeout/reconnect)
        releases the lock. Refusals that happen before the lock is
        taken (switch off, invalid payload, empty composed text) are
        answered with an ``interaction_rejected`` broadcast so the
        client releases its waiting state immediately instead of
        sitting out the fallback timeout.

        Args:
            payload: The parsed JSON object received from a client.
        """
        if payload.get("type") != "interaction":
            logger.debug(
                f"[Interaction] ignored client message: {payload.get('type')!r}"
            )
            return
        client_id = payload.get("client_id")
        client_id = client_id if isinstance(client_id, str) else None
        try:
            message = InteractionMessage.model_validate(payload)
        except ValidationError as e:
            logger.warning(f"[Interaction] invalid payload: {e}")
            await self._reject_interaction("invalid", client_id)
            return
        if not self.config.get("interaction", {}).get("enabled", True):
            await self._reject_interaction("disabled", client_id)
            return

        # The client reports only the (gesture, part) tuple; the
        # human-readable description is composed here from the
        # ``interaction.texts`` config table (part → gesture → complete
        # literal sentence; a missing cell falls back to the hardcoded
        # per-gesture template with ``{part}`` substituted), so
        # interaction wording is backend-configurable and a reword never
        # needs a frontend rebuild.
        part = message.part
        rows = self.config.get("interaction", {}).get("texts", {}).get(part, {})
        text = (
            (rows.get(message.gesture) or _DEFAULT_INTERACTION_TEXT[message.gesture])
            .replace("{part}", PART_LABELS[part])
            .strip()
        )
        if not text:
            logger.warning(
                f"[Interaction] rejected composed text (empty after strip): "
                f"{message.gesture}/{part}"
            )
            await self._reject_interaction("invalid", client_id)
            return

        # One in-flight interaction at a time, mirroring the client: while
        # an interaction awaits its performance reply, any further
        # interaction from any part is dropped. The lock is released by
        # the performance broadcast (in ``_perform_and_send``), by the
        # timeout below when no reply ever lands, or on reconnect.
        now = time.monotonic()
        if (
            self._interaction_locked_at is not None
            and now - self._interaction_locked_at < _INTERACTION_LOCK_TIMEOUT
        ):
            logger.debug("[Interaction] throttled: awaiting performance reply")
            return
        self._interaction_locked_at = now

        logger.info(f"[Interaction] gesture={message.gesture} part={part} text={text}")
        # Stage timing starts here: the timer rides the synthetic event
        # through the pipeline and is finished in on_decorating_result,
        # so the log line at the end of the run covers everything from
        # this WebSocket receive to the performance broadcast.
        timer = StageTimer(f"interaction/{message.gesture}/{part}")
        timer.mark("received")
        # The interaction becomes a regular pipeline event: full persona,
        # conversation history, tools, and other plugins' LLM injections
        # apply, and the reply's performance is pushed by the plugin's own
        # on_decorating_result hook — exactly like a chat reply. The
        # fixed "[互动]" modality prefix is appended here (not by the
        # client) so it survives as an invariant even if frontend phrasing
        # drifts, and leaves room for a symmetric "[聊天]" marker when a
        # client text-input feature arrives.
        event = VRMAvatarInteractionEvent(
            text=f"{INTERACTION_PREFIX} {text}",
            session=_parse_bound_session(
                self.config.get("interaction", {}).get("session", "")
            ),
        )
        event.set_extra(_TIMING_KEY, timer)
        self.context.get_event_queue().put_nowait(event)
        timer.mark("enqueued")

    async def _reject_interaction(
        self, reason: Literal["disabled", "invalid"], client_id: str | None
    ) -> None:
        """Answer a refused interaction with an ``interaction_rejected`` broadcast.

        Without this reply the client would keep its in-flight waiting
        state until the ~60s fallback timeout, making the avatar look
        dead to interactions. A send failure is only logged: the client
        still has the timeout as a fallback, so the chain is not broken.

        Args:
            reason: Why the interaction was refused.
            client_id: The refused interaction's optional client id, echoed
                when the payload carried one.
        """
        try:
            await self.ws_server.send_message(
                InteractionRejectedMessage(reason=reason, client_id=client_id)
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[Interaction] failed to send rejection: {e}")

    async def _on_client_connected(self) -> None:
        """Push the VRM model, background, and animations on client connect.

        A (re)connection also releases the interaction lock: the client
        resets its in-flight interaction state on reconnect, so the server
        mirrors that to stay in step.
        """
        self._interaction_locked_at = None
        character_message = await build_update_character_message(
            self.config.get("vrm_file", []), PLUGIN_NAME
        )
        if character_message is not None:
            try:
                await self.ws_server.send_message(character_message)
                logger.info(f"[Pushed VRM model]: {character_message.vrm.filename}")
            except Exception as e:
                logger.warning(f"[Failed to push VRM model]: {e}")

        background_message = await build_update_background_message(
            self.config.get("background_file", []), PLUGIN_NAME
        )
        if background_message is not None:
            try:
                await self.ws_server.send_message(background_message)
                logger.info(
                    f"[Pushed background]: {background_message.background.filename}"
                )
            except Exception as e:
                logger.warning(f"[Failed to push background]: {e}")

        animations_message = await build_update_animations_message(
            self.config.get("vrma_animations", []), PLUGIN_NAME
        )
        if animations_message is not None:
            try:
                await self.ws_server.send_message(animations_message)
                logger.info(
                    f"[Pushed VRMA animations]: {len(animations_message.animations)}"
                )
            except Exception as e:
                logger.warning(f"[Failed to push VRMA animations]: {e}")
