# "reply delivered" was the bot's own radio talking to it.
#
# The bot logged "Delivery ACK: reply delivered" for every ROUTING_APP packet
# without an error. Measured on a live bot over 7 days: 219 such lines, 216 of
# them sent by the bot's OWN node. That is the firmware's implicit ack, "I
# heard a neighbour repeat this", and says nothing about a person.
#
# mesh_bot.py and modules/system.py open the radio at import, so their
# functions are loaded one at a time via load_function.

import ast
import asyncio

import pytest

from conftest import load_function, parsed_source
from modules.delivery import DeliveryTracker

ME, THEM, OTHER = 0x0DAEE001, 0x11112222, 0x33334444


class _Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def t():
    clock = _Clock()
    tracker = DeliveryTracker(clock=clock)
    tracker.tick = lambda s: setattr(clock, "now", clock.now + s)
    return tracker


def _ack(req, sender, error="NONE"):
    return {"from": sender, "decoded": {
        "portnum": "ROUTING_APP", "requestId": req,
        "routing": {"errorReason": error}}}


def _state(result):
    return None if result is None else result.state


# ------------------------------------------------------------- one message

def test_our_own_radio_hearing_a_repeat_is_relayed_never_delivered(t):
    t.sent(1, 0)
    t.sent(2, THEM)
    assert _state(t.heard(_ack(1, ME))) == "relayed"
    assert _state(t.heard(_ack(2, ME))) == "relayed"


def test_only_the_persons_own_node_makes_a_dm_delivered(t):
    t.sent(1, THEM)
    assert _state(t.heard(_ack(1, OTHER))) == "relayed"
    assert _state(t.heard(_ack(1, THEM))) == "delivered"


def test_a_channel_message_is_never_delivered_whoever_answers(t):
    t.sent(1, 0)
    assert _state(t.heard(_ack(1, THEM))) == "relayed"


def test_a_refusal_is_failed_with_its_reason(t):
    t.sent(1, THEM)
    r = t.heard(_ack(1, THEM, "PKI_UNKNOWN_PUBKEY"))
    assert r.state == "failed" and "PKI_UNKNOWN_PUBKEY" in r.why


def test_running_out_of_retries_is_unconfirmed_not_failed(t):
    """The answer can be lost as easily as the message."""
    t.sent(1, THEM)
    assert _state(t.heard(_ack(1, ME, "MAX_RETRANSMIT"))) == "unconfirmed"


def test_silence_becomes_unconfirmed_once(t):
    t.sent(1, THEM)
    t.sent(2, 0)
    t.tick(60)
    assert t.overdue() == []
    t.tick(90)
    assert [r.state for r in t.overdue()] == ["unconfirmed"] * 2
    assert t.overdue() == []


def test_a_relayed_dm_with_no_answer_ends_unconfirmed(t):
    t.sent(1, THEM)
    t.heard(_ack(1, ME))
    t.tick(150)
    [r] = t.overdue()
    assert r.state == "unconfirmed" and "relayed" in r.why


def test_a_relayed_channel_message_is_finished(t):
    t.sent(1, 0)
    t.heard(_ack(1, ME))
    t.tick(150)
    assert t.overdue() == []


def test_a_late_answer_still_counts(t):
    """Acks queue behind a slow reply for up to a minute."""
    t.sent(1, THEM)
    t.tick(150)
    t.overdue()
    assert _state(t.heard(_ack(1, THEM))) == "delivered"


@pytest.mark.parametrize("later", [
    _ack(1, ME), _ack(1, THEM), _ack(1, ME, "MAX_RETRANSMIT")])
def test_nothing_takes_delivered_back_or_repeats_it(t, later):
    t.sent(1, THEM)
    t.heard(_ack(1, THEM))
    assert t.heard(later) is None


def test_an_answer_that_beats_the_bookkeeping_is_not_lost(t):
    """The radio thread can hear a refusal before the sender has noted the id."""
    assert t.heard(_ack(1, ME, "TOO_LARGE")) is None
    assert _state(t.sent(1, THEM)) == "failed"


def test_an_answer_to_something_else_is_not_ours(t):
    assert t.heard(_ack(99, OTHER)) is None
    t.tick(60)
    assert t.sent(99, THEM) is None            # an old one is not kept for us


@pytest.mark.parametrize("packet", [
    {}, {"decoded": {}}, {"decoded": {"requestId": 1}},
    {"from": ME, "decoded": {"requestId": 1, "routing": "junk"}},
    {"from": ME, "decoded": {"requestId": 1, "routing": {"routeReply": {}}}},
])
def test_a_packet_that_is_not_an_ack_says_nothing(t, packet):
    t.sent(1, THEM)
    assert t.heard(packet) is None
    t.tick(150)
    assert len(t.overdue()) == 1


def test_an_ack_without_a_reason_field_is_an_ack(t):
    """The library reads it that way too (mesh_interface.py isAck)."""
    t.sent(1, THEM)
    p = _ack(1, THEM)
    p["decoded"]["routing"] = {}
    assert _state(t.heard(p)) == "delivered"


@pytest.mark.parametrize("dest, delivered", [
    ("!11112222", True), (THEM, True), ("^all", False), (0xFFFFFFFF, False),
    (None, False), (0, False)])
def test_every_way_the_bot_writes_a_destination(t, dest, delivered):
    t.sent(1, dest)
    assert (_state(t.heard(_ack(1, THEM))) == "delivered") is delivered


@pytest.mark.parametrize("pid", [None, 0])
def test_a_message_without_an_id_is_not_followed(t, pid):
    assert t.sent(pid, THEM) is None
    t.tick(150)
    assert t.overdue() == []


def test_memory_is_bounded(t):
    for i in range(1, 3000):
        t.sent(i, THEM)
        t.heard(_ack(i + 100000, OTHER))
    assert len(t._sent) <= t.MAX and len(t._early) <= t.MAX
    t.tick(3600)
    t.overdue()
    assert not t._sent and not t._early


# ---------------------------------------------------------- the bot's wiring

class _Log:
    def __init__(self):
        self.lines = []

    def _add(self, msg, *_a, **_k):
        self.lines.append(msg)
    info = debug = warning = error = _add


class _Radio:
    def __init__(self):
        self.n = 0

    def sendText(self, **_k):
        self.n += 1
        return type("P", (), {"id": self.n})()

    def sendData(self, *_a, **_k):
        return self.sendText()


def _bot(chunks=("hi",), want_ack=True):
    ns = {
        "interface1": _Radio(), "logger": _Log(), "maxBuffer": 10_000,
        "CustomFormatter": type("F", (), {"red": "", "white": "", "purple": ""}),
        "responseDelay": 0, "splitDelay": 0, "wantAck": want_ack,
        "messageChunker": lambda m: list(chunks) if len(chunks) > 1 else m,
        "get_name_from_number": lambda *a, **k: "someone",
        "time": type("T", (), {"sleep": staticmethod(lambda s: None)}),

    }
    # The real module-level lines, so a missing tracker is a failing test.
    tree, _ = parsed_source("modules/system.py")
    exec(compile(ast.Module(type_ignores=[], body=[
        n for n in tree.body
        if (isinstance(n, ast.ImportFrom) and n.module == "modules.delivery")
        or (isinstance(n, ast.Assign) and n.targets[0].id == "deliveries")
    ]), "system.py", "exec"), ns)
    for name in ("log_delivery", "track_delivery", "hear_delivery",
                 "log_overdue_deliveries", "send_message",
                 "send_raw_bytes"):
        load_function("modules/system.py", name, ns)
    return ns


def _said(ns):
    return [line for line in ns["logger"].lines if line.startswith("Delivery ")]


@pytest.mark.parametrize("reply_id", [None, 77])
@pytest.mark.parametrize("chunks", [("hi",), ("one", "two", "three")])
def test_every_part_of_a_reply_is_followed(chunks, reply_id):
    ns = _bot(chunks)
    assert ns["send_message"]("x", 0, nodeid=THEM, reply_id=reply_id) is True
    for i in range(1, len(chunks) + 1):
        ns["hear_delivery"](_ack(i, THEM))
    assert len(_said(ns)) == len(chunks)
    assert all("DELIVERED" in line for line in _said(ns))


def test_a_channel_reply_heard_repeated_never_says_delivered():
    ns = _bot()
    ns["send_message"]("x", 0)
    ns["hear_delivery"](_ack(1, ME))
    [line] = _said(ns)
    assert "RELAYED" in line and "delivered" not in line.lower()


def test_raw_bytes_are_followed_too():
    ns = _bot()
    assert ns["send_raw_bytes"](THEM, b"x") is True
    assert ns["deliveries"].heard(_ack(1, THEM)).state == "delivered"


def test_without_want_ack_nothing_is_claimed():
    ns = _bot(want_ack=False)
    ns["send_message"]("x", 0, nodeid=THEM)
    assert not ns["deliveries"]._sent


def test_broken_bookkeeping_never_costs_a_reply_its_next_part():
    ns = _bot(("one", "two", "three"))

    class _Broken:
        def sent(self, *_a):
            raise RuntimeError("boom")
    ns["deliveries"] = _Broken()
    assert ns["send_message"]("x", 0, nodeid=THEM) is True
    assert ns["interface1"].n == 3
    assert any("boom" in line for line in ns["logger"].lines)


def test_a_late_repeat_does_not_reopen_an_unconfirmed_dm(t):
    t.sent(1, THEM)
    t.tick(150)
    t.overdue()
    assert t.heard(_ack(1, ME)) is None
    assert t.overdue() == []


def test_a_late_repeat_does_correct_an_unconfirmed_channel_message(t):
    t.sent(1, 0)
    t.tick(150)
    t.overdue()
    assert _state(t.heard(_ack(1, ME))) == "relayed"


# ------------------------------------------------- review 1, 2026-12-24

def _echo(req):
    """Our own uplink coming back from the MQTT server (firmware MQTT.cpp)."""
    return dict(_ack(req, ME), transportMechanism="TRANSPORT_MQTT")


def test_the_mqtt_servers_echo_is_not_a_neighbour_repeating_it(t):
    t.sent(1, 0)
    assert t.heard(_echo(1)) is None
    t.tick(150)
    [r] = t.overdue()
    assert r.state == "unconfirmed" and "MQTT" in r.why


def test_a_dm_answered_over_mqtt_is_still_their_answer(t):
    t.sent(1, THEM)
    p = dict(_ack(1, THEM), transportMechanism="TRANSPORT_MQTT")
    assert _state(t.heard(p)) == "delivered"


@pytest.mark.parametrize("dest", [0, THEM])
def test_retries_running_out_takes_relayed_back(t, dest):
    """A repeat on the air stops the retries, so this one was not on the air."""
    t.sent(1, dest)
    t.heard(_ack(1, ME))
    assert _state(t.heard(_ack(1, ME, "MAX_RETRANSMIT"))) == "unconfirmed"


@pytest.mark.parametrize("order", [(THEM, ME), (ME, THEM)])
def test_two_early_answers_keep_the_stronger(t, order):
    for sender in order:
        t.heard(_ack(1, sender))
    assert _state(t.sent(1, THEM)) == "delivered"
    t.tick(150)
    assert t.overdue() == []


@pytest.mark.parametrize("nodeid", [0, THEM])
def test_every_part_is_followed_on_a_channel_and_in_a_dm(nodeid):
    ns = _bot(("one", "two", "three"))
    ns["send_message"]("x", 0, nodeid=nodeid)
    assert len(ns["deliveries"]._sent) == 3


@pytest.mark.parametrize("reply_id", [None, 77])
def test_raw_bytes_are_followed_with_and_without_a_reply_id(reply_id):
    ns = _bot()
    ns["send_raw_bytes"](THEM, b"x", reply_id=reply_id)
    assert len(ns["deliveries"]._sent) == 1


def test_a_refusal_is_a_warning_and_a_delivery_is_not():
    ns, warned = _bot(), []
    ns["logger"].warning = warned.append
    ns["send_message"]("x", 0, nodeid=THEM)
    ns["send_message"]("x", 0, nodeid=THEM)
    ns["hear_delivery"](_ack(1, THEM))
    assert warned == []
    ns["hear_delivery"](_ack(2, THEM, "NO_CHANNEL"))
    assert len(warned) == 1 and "FAILED" in warned[0]


def test_only_routing_packets_are_judged_and_a_fault_is_said():
    ns = _bot()
    ns["send_message"]("x", 0, nodeid=THEM)
    other = _ack(1, THEM)
    other["decoded"]["portnum"] = "TEXT_MESSAGE_APP"
    for p in (other, {}, {"decoded": None}, {"decoded": "junk"}):
        ns["hear_delivery"](p)
    assert _said(ns) == []
    ns["deliveries"] = None
    ns["hear_delivery"](_ack(1, THEM))
    ns["log_overdue_deliveries"]()
    assert len(_said(ns)) == 2 and all("error" in line for line in _said(ns))


def test_overdue_messages_are_logged():
    ns = _bot()
    ns["send_message"]("x", 0, nodeid=THEM)
    ns["deliveries"].WAIT = -1
    ns["log_overdue_deliveries"]()
    [line] = _said(ns)
    assert "UNCONFIRMED" in line


class _Reached(BaseException):
    """Stops a bot function at the line under test."""


@pytest.mark.parametrize("bot", ["mesh_bot.py", "pong_bot.py"])
def test_both_bots_listen_for_the_answer(bot):
    """pong_bot shares the sending code; if it never listened, every message
    would be reported as unanswered."""
    got = []

    def hear(packet):
        got.append(packet)
        raise _Reached
    on_receive = load_function(bot, "onReceive", {
        "hear_delivery": hear, "logger": _Log(), "DEBUGpacket": False})
    packet = _ack(1, ME)
    with pytest.raises(_Reached):
        on_receive(packet, object())
    assert got == [packet]


def test_the_periodic_loop_reports_what_was_never_answered():
    def reached():
        raise _Reached

    async def no_wait(_s):
        return None
    from datetime import datetime
    loop = load_function("modules/system.py", "watchdog", {
        "logger": _Log(), "datetime": datetime,
        "asyncio": type("A", (), {"sleep": staticmethod(no_wait)}),
        "log_overdue_deliveries": reached})
    with pytest.raises(_Reached):
        asyncio.run(loop())


def test_a_repeat_claimed_after_the_radio_gave_up_is_not_believed(t):
    t.sent(1, 0)
    t.heard(_ack(1, ME, "MAX_RETRANSMIT"))
    assert t.heard(_ack(1, ME)) is None


@pytest.mark.parametrize("later", [_ack(1, ME), _ack(1, ME, "MAX_RETRANSMIT")])
def test_a_refusal_stands_until_the_person_answers(t, later):
    t.sent(1, THEM)
    t.heard(_ack(1, THEM, "NO_CHANNEL"))
    assert t.heard(later) is None
    assert _state(t.heard(_ack(1, THEM))) == "delivered"


def test_the_parts_of_a_channel_message_have_no_recipient():
    ns = _bot(("one", "two", "three"))
    ns["send_message"]("x", 0)
    assert [m.dest for m in ns["deliveries"]._sent.values()] == [None] * 3
