"""Platform-independent tests. Viber UI automation and the Matrix server are
replaced with small fakes."""
import asyncio
import threading
import types

import pytest
from nio import RoomSendError, RoomSendResponse

import bridge as bridge_mod
from matrix_client import MatrixClient, MatrixSendError
from viber_client import ViberMessage, messages_after_marker


def msgs(*texts):
    return [ViberMessage(conversation="c", sender="c", text=t, outgoing=False) for t in texts]


def texts(ms):
    return [m.text for m in ms]


# ---- message ordering ------------------------------------------------------

def test_repeated_marker_text_is_not_reposted():
    # Previous read ended "... ok, B, ok"; one new message "C" has arrived.
    tail = ["ok", "B", "ok"]
    assert texts(messages_after_marker(msgs("A", "ok", "B", "ok", "C"), tail)) == ["C"]


def test_new_message_equal_to_marker_is_kept():
    tail = ["X", "Y", "ok"]
    assert texts(messages_after_marker(msgs("X", "Y", "ok", "C", "ok"), tail)) == ["C", "ok"]


def test_marker_partly_scrolled_off():
    tail = ["X", "Y", "ok"]
    assert texts(messages_after_marker(msgs("Y", "ok", "C"), tail)) == ["C"]


def test_nothing_new():
    tail = ["A", "B", "C"]
    assert messages_after_marker(msgs("A", "B", "C"), tail) == []


# ---- Matrix send errors ----------------------------------------------------

def _matrix(resp):
    m = MatrixClient(
        {"control_room_id": "!c:x", "admin_user_id": "@a:x"},
        on_control_command=None, on_room_message=None,
    )

    async def room_send(**kw):
        return resp
    m.client = types.SimpleNamespace(room_send=room_send, user_id="@bot:x")
    return m


def test_send_failure_raises():
    m = _matrix(RoomSendError("rate limited", "M_LIMIT_EXCEEDED"))
    with pytest.raises(MatrixSendError):
        asyncio.run(m.send_text("!r:x", "hi"))


def test_send_success_returns():
    m = _matrix(RoomSendResponse("$e", "!r:x"))
    assert asyncio.run(m.send_text("!r:x", "hi")).event_id == "$e"


def test_callback_errors_do_not_escape():
    m = _matrix(RoomSendResponse("$e", "!r:x"))

    async def boom(*a):
        raise RuntimeError("state db locked")
    m._on_msg = boom
    room = types.SimpleNamespace(room_id="!r:x")
    event = types.SimpleNamespace(sender="@a:x", body="hello",
                                  server_timestamp=m._start_ms + 1, event_id="$1")
    asyncio.run(m._on_event(room, event))  # must not raise


# ---- bridge poll loop ------------------------------------------------------

def _cfg(tmp_path, poll):
    return {
        "matrix": {"control_room_id": "!c:x", "admin_user_id": "@a:x"},
        "viber": {},
        "bridge": {"state_db": str(tmp_path / "s.db"), "poll_enabled": poll},
    }


def _run_loop(br, until):
    async def go():
        br._poll_check_seconds = 0.01
        calls = []

        async def scan():
            calls.append(1)
        br._scan_viber = scan
        task = asyncio.create_task(br._viber_loop())
        await until(br, calls)
        br._stop.set()
        await asyncio.wait_for(task, 1)
        return calls
    return asyncio.run(go())


def test_poll_on_at_runtime_starts_scanning(tmp_path):
    async def until(br, calls):
        await asyncio.sleep(0.05)
        assert calls == []
        br.cfg["bridge"]["poll_enabled"] = True   # what `!poll on` does
        await asyncio.sleep(0.05)
    assert len(_run_loop(bridge_mod.Bridge(_cfg(tmp_path, False)), until)) == 1


def test_poll_off_at_runtime_stops_scanning(tmp_path):
    async def until(br, calls):
        await asyncio.sleep(0.05)
        br.cfg["bridge"]["poll_enabled"] = False
        br.cfg["bridge"]["poll_interval_seconds"] = 0  # clamped to 30 s anyway
        await asyncio.sleep(0.05)
    assert len(_run_loop(bridge_mod.Bridge(_cfg(tmp_path, True)), until)) == 1


def test_scan_reads_off_the_event_loop_and_keeps_failed_posts_unseen(tmp_path):
    br = bridge_mod.Bridge(_cfg(tmp_path, True))
    main = threading.current_thread()
    threads = []

    def read_new_messages(name, limit):
        threads.append(threading.current_thread())
        return msgs("hello")
    br.viber.window = object()
    br.viber.read_new_messages = read_new_messages

    async def failing_send(room_id, body):
        raise MatrixSendError("down")
    br.matrix.send_text = failing_send

    async def go():
        await br.state.init()
        await br.state.set_mapping("c", "!r:x")
        await br._scan_viber()
        return await br.state.seen(bridge_mod.hash_msg("c", "c", "hello"))
    assert asyncio.run(go()) is False
    assert threads and threads[0] is not main


def test_empty_config_is_a_clear_error(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("")
    with pytest.raises(SystemExit):
        bridge_mod.load_config(str(p))
