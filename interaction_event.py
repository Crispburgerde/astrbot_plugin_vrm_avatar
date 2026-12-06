"""Synthetic pipeline event for avatar-client body-part interactions."""

from __future__ import annotations

from typing import final

from astrbot.core.message.components import Plain
from astrbot.core.platform import (
    AstrBotMessage,
    MessageMember,
    PlatformMetadata,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_session import MessageSession

from .prompts import INTERACTION_SENDER_NICKNAME


@final
class VRMAvatarInteractionEvent(AstrMessageEvent):
    """A body-part interaction injected into the normal message pipeline.

    Instead of calling the LLM directly, the plugin wraps the interaction
    as a regular ``AstrMessageEvent`` and puts it on the core event queue,
    so it flows through the exact same stages as a chat reply: waking
    check, agent request (persona, full conversation history, tools, and
    every other plugin's ``on_llm_request`` injections), and the plugin's
    own ``on_decorating_result`` hook, which pushes the performance to the
    avatar client. The reply text is also forwarded to the bound session's
    platform via ``Context.send_message`` in the plugin, since this
    event's own ``send`` stays the base no-op.

    Args:
        text: The interaction description, e.g.
            ``"（用户在虚拟形象客户端上轻轻点了一下你的头。）"``.
        session: The full bound session (platform, message type, session
            id). Conversation history joins this session, and the reply
            text is delivered to this session's platform.
    """

    def __init__(self, text: str, session: MessageSession) -> None:
        message = AstrBotMessage()
        message.type = session.message_type
        message.self_id = session.platform_id
        # The nickname is a fixed master identity (see SPEC FR-27a): QQ
        # official and other anonymous platforms never supply a real
        # nickname, so the plugin declares the sender itself. The user_id
        # stays the bound session's id, matching the master's real
        # messages in the same session, so the core identifier injection
        # can associate both.
        message.sender = MessageMember(
            user_id=session.session_id, nickname=INTERACTION_SENDER_NICKNAME
        )
        message.session_id = session.session_id
        message.message_id = f"vrm_interaction_{id(message)}"
        message.message = [Plain(text)]
        message.message_str = text
        message.raw_message = None
        super().__init__(
            message_str=text,
            message_obj=message,
            platform_meta=PlatformMetadata(
                name=session.platform_id,
                description="VRM avatar client interactions",
                id=session.platform_id,
            ),
            session_id=session.session_id,
        )
