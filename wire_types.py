"""Shared wire-protocol types used across the plugin."""

from typing import Literal

from pydantic import BaseModel

# Canonical body parts of an interaction event. The client resolves its
# raycast hit on the avatar's SkinnedMesh via per-triangle bone attribution
# (skinning weights → nearest standard humanoid bone → part; spring-bone
# chains rooted at the head map to ``hair``). The face is not subdivided:
# every vertex bound to the head bone that is not hair is ``face``. This
# is control-plane only: reserved for future per-part features — the
# human-readable description of what happened travels in ``text`` and
# throttling is a global in-flight lock, not per-part.
InteractionPart = Literal[
    # head: hair springs vs. everything else on the head bone
    "hair",
    "face",
    # torso
    "neck",
    "chest",
    "belly",
    "hips",
    # limbs
    "arm_l",
    "arm_r",
    "hand_l",
    "hand_r",
    "leg_l",
    "leg_r",
    "foot_l",
    "foot_r",
    # fallback
    "body",
]

# Canonical gesture kinds classified by the client from pointer motion
# (tap / stroke / pull). Together with ``InteractionPart`` this is the
# full control-plane vocabulary of an interaction event: the client sends
# only the (gesture, part) tuple and the human-readable description is
# composed server-side from the ``interaction.texts`` config table.
InteractionGesture = Literal["tap", "stroke", "pull"]

# Chinese part names substituted for the ``{part}`` placeholder in the
# code-side default interaction templates (see ``_DEFAULT_INTERACTION_TEXT``
# in main.py). Keys mirror ``InteractionPart``.
PART_LABELS: dict[str, str] = {
    "hair": "头发",
    "face": "脸",
    "neck": "脖颈",
    "chest": "胸口",
    "belly": "肚子",
    "hips": "骨盆",
    "arm_l": "左臂",
    "arm_r": "右臂",
    "hand_l": "左手",
    "hand_r": "右手",
    "leg_l": "左腿",
    "leg_r": "右腿",
    "foot_l": "左脚",
    "foot_r": "右脚",
    "body": "身体",
}


class InteractionMessage(BaseModel):
    """Client-to-server event: the user interacted with the avatar's body.

    Sent by the client over the WebSocket as JSON with a fixed envelope:
    the (``gesture``, ``part``) tuple. The backend composes the
    human-readable description (e.g. ``"用户摸了摸你的头"``) from the
    ``interaction.texts`` config table, so rewording interactions is a
    backend config change, not a frontend rebuild. The normal reply is
    the regular ``performance`` broadcast; a refusal is answered by an
    ``InteractionRejectedMessage`` so the client does not wait out its
    timeout. The client
    itself refrains from sending a new interaction until that broadcast
    (or a timeout/reconnect), so at most one interaction is in flight at
    a time.

    Args:
        gesture: The classified pointer gesture (tap / stroke / pull).
            Unknown values are rejected — the whole message is dropped.
        part: Canonical body part that was hit. Required: the client
            aborts any gesture whose raycast hit no classified part, so
            an interaction always carries one. Unknown values are
            rejected as well.
        client_id: Optional stable client-generated id, reserved for
            future targeted replies (the reaction is broadcast for now).
    """

    type: Literal["interaction"] = "interaction"
    gesture: InteractionGesture
    part: InteractionPart
    client_id: str | None = None


class InteractionRejectedMessage(BaseModel):
    """Server-to-client notice that an upstream interaction was refused.

    Every server-side refusal that would otherwise leave the client
    waiting for a performance broadcast that never comes (the
    interaction switch off, invalid gesture/part, empty composed text)
    sends this immediately, so the client can release its in-flight
    interaction state without waiting for the ~60s fallback timeout.
    The in-flight throttle itself never rejects: a client that is
    already waiting knows it is waiting. Broadcast (not targeted) to
    match how the ``performance`` reply travels.

    Args:
        reason: Why the interaction was refused. ``disabled`` = the
            backend ``interaction.enabled`` switch is off;
            ``invalid`` = gesture/part failed enum validation or the
            composed description came out empty.
        client_id: Echo of the refused interaction's optional client
            id, when the payload carried one.
    """

    type: Literal["interaction_rejected"] = "interaction_rejected"
    reason: Literal["disabled", "invalid"]
    client_id: str | None = None


class FilePayload(BaseModel):
    """A file reference on the wire.

    Large assets (VRM model, background, VRMA animations) are referenced by
    ``url`` — a path served by the plugin's own HTTP file server on its
    configurable port (``http_port``, default 8766) — so the client fetches
    and caches them natively instead of pushing megabytes of base64 through
    a JSON WebSocket message. Small
    payloads (TTS audio) still use the ``data`` base64 field. Exactly one
    of ``url`` / ``data`` is set; ``exclude_none`` on serialisation keeps
    the absent one out of the message.
    """

    filename: str
    url: str | None = None
    data: str | None = None
