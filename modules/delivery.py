# What the bot can honestly say about a message it sent.
#
# A ROUTING_APP packet without an error means something different depending on
# who sent it (Meshtastic firmware, ReliableRouter.cpp):
#   * our own node: it heard a neighbour repeat the message. RELAYED.
#   * the node a DM was addressed to: it has the message. DELIVERED.
# A channel message has no single recipient, so it is never more than relayed.
# A refusal is FAILED. No answer, or a radio that ran out of retries, is
# UNCONFIRMED: the answer can be lost as easily as the message.
#
# Two traps, both from the firmware source:
#   * With MQTT on, the server echoes our own message back and our radio acks
#     it like a repeat. That one is tagged TRANSPORT_MQTT; nobody on the air
#     has to have heard anything.
#   * A repeat heard on the air stops the radio's retries. So retries running
#     out after a "repeat" means it was not on the air: relayed is taken back.
#
# No radio and no config here, so this can be tested on its own.

import threading
import time
from collections import OrderedDict, namedtuple

RELAYED, DELIVERED = "relayed", "delivered"
FAILED, UNCONFIRMED = "failed", "unconfirmed"

Result = namedtuple("Result", "state packet_id dest why")

_BROADCAST = 0xFFFFFFFF


def node_number(node):
    """A node as its number; None for a channel message."""
    if isinstance(node, str):
        try:
            node = int(node.lstrip("!"), 16)
        except ValueError:  # "^all"
            return None
    return None if node in (None, 0, _BROADCAST) else node


class _Message:
    __slots__ = ("when", "dest", "state", "echoed", "gave_up")

    def __init__(self, when, dest):
        self.when, self.dest, self.state = when, dest, None
        self.echoed = self.gave_up = False


class DeliveryTracker:
    WAIT = 120    # seconds; the radio's own retries are over well before this
    KEEP = 900    # how long a late answer is still matched to its message
    EARLY = 30    # how long an answer waits for the sender to note the id
    MAX = 1000

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()   # sender and radio are two threads
        self._sent = OrderedDict()      # packet id -> _Message
        self._early = OrderedDict()     # packet id -> (when, [answers])

    def sent(self, packet_id, dest):
        """Follow a message. Returns a Result if its answer is already here."""
        if not packet_id:
            return None
        now, result = self._clock(), None
        with self._lock:
            self._sent[packet_id] = _Message(now, node_number(dest))
            while len(self._sent) > self.MAX:
                self._sent.popitem(last=False)
            when, answers = self._early.pop(packet_id, (now, []))
            if now - when <= self.EARLY:
                for answer in answers:
                    result = self._judge(packet_id, *answer) or result
        return result

    def heard(self, packet):
        """Judge a ROUTING_APP packet. None = not ours, or nothing new."""
        decoded = packet.get("decoded") or {}
        routing = decoded.get("routing")
        packet_id = decoded.get("requestId")
        if not packet_id or not isinstance(routing, dict):
            return None
        if "routeRequest" in routing or "routeReply" in routing:
            return None
        answer = (packet.get("from"), routing.get("errorReason") or "NONE",
                  packet.get("transportMechanism") == "TRANSPORT_MQTT")
        with self._lock:
            if packet_id in self._sent:
                return self._judge(packet_id, *answer)
            _, answers = self._early.setdefault(
                packet_id, (self._clock(), []))
            if len(answers) < 4:
                answers.append(answer)
            while len(self._early) > self.MAX:
                self._early.popitem(last=False)
        return None

    def _judge(self, packet_id, sender, error, by_mqtt):
        msg = self._sent[packet_id]
        before = msg.state
        if error == "NONE" and msg.dest is not None and sender == msg.dest:
            state, why = DELIVERED, "their node confirmed it"
        elif error == "NONE" and by_mqtt:
            msg.echoed = True
            return None
        elif error == "NONE":
            state, why = RELAYED, "another node repeated it"
        elif error == "MAX_RETRANSMIT":
            msg.gave_up = True
            state, why = UNCONFIRMED, "no answer after the radio's retries"
        else:
            state, why = FAILED, f"refused: {error}"
        if before in (DELIVERED, state):
            return None
        if state == UNCONFIRMED and before == FAILED:
            return None
        if state == RELAYED and (before == FAILED or msg.gave_up or (
                before == UNCONFIRMED and msg.dest is not None)):
            return None                 # says less than what was already said
        msg.state = state
        return Result(state, packet_id, msg.dest, why)

    def overdue(self):
        """Messages whose answer never came, each reported once."""
        now, out = self._clock(), []
        with self._lock:
            for packet_id, msg in list(self._sent.items()):
                waiting = msg.state is None or (
                    msg.state == RELAYED and msg.dest is not None)
                if waiting and now - msg.when > self.WAIT:
                    if msg.state == RELAYED:
                        why = "relayed, but their node never answered"
                    elif msg.echoed:
                        why = "only the MQTT server echoed it"
                    elif msg.dest is None:
                        why = "nobody was heard repeating it"
                    else:
                        why = "no answer"
                    msg.state = UNCONFIRMED
                    out.append(Result(UNCONFIRMED, packet_id, msg.dest, why))
                if now - msg.when > self.KEEP:
                    del self._sent[packet_id]
            for packet_id, (when, _) in list(self._early.items()):
                if now - when > self.EARLY:
                    del self._early[packet_id]
        return out
