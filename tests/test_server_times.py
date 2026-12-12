"""Workout start times, and keeping model-written calorie blocks out of replies."""
from datetime import datetime, timedelta

import pytest

import server
import workouts
from constants import WS_WORKOUT_LOGS, WS_WORKOUT_STARTS
from test_server_workouts import chat, chat_streamed, directive, env  # noqa: F401  (env is a fixture)

FAKE_BURN = ("Great work.\n\n🔥 **Workout burn:** ~193 active kcal (est. 154–232) · 97 min · 4 exercises · 10 sets\n\n"
             "By lift: Treadmill High Incline (timed) 135 · Rotary Torso 28\n\n"
             "*Based on your 218 lb weigh-in. Estimate from lift type, load and reps.*")


def now():
    return datetime.now(server.EASTERN).replace(tzinfo=None)


def walk(minutes=20, **extra):
    return directive({"workout_action": "log", "entries": [
        {"exercise": "Treadmill", "raw": "walk", "sets": [{"duration_sec": minutes * 60}], **extra}]})


def recorded_start(sh):
    records = workouts.parse_starts(sh.tabs[WS_WORKOUT_STARTS].get_all_values())
    rows = workouts.parse_rows(sh.tabs[WS_WORKOUT_LOGS].get_all_values())
    return workouts.session_starts(rows, records)[rows[-1]["session"]]


def minutes_ago(ts):
    return (now() - ts).total_seconds() / 60


def test_announcement_sets_start_to_the_message_time(env):
    sh, state, client = env
    chat(client, state, "Workout push day", "Let's go.")
    chat(client, state, "Workout push day", "Still ready.")
    rows = sh.tabs[WS_WORKOUT_STARTS].rows[1:]
    assert len(rows) == 1 and rows[0][1] == "message"


def test_starting_walk_does_not_move_the_start(env):
    sh, state, client = env
    chat(client, state, "starting 20 min walk", "Enjoy." + walk())
    assert minutes_ago(recorded_start(sh)) < 1


@pytest.mark.parametrize("text", ["just completed 20 min walk", "20 min walk", "Workout 20min walk"])
def test_completed_walk_moves_the_start_back_silently(env, text):
    sh, state, client = env
    _, streamed = chat_streamed(client, state, text, "Logged." + walk())
    assert 19 < minutes_ago(recorded_start(sh)) < 22
    assert "start set" not in streamed
    card = client.get("/api/workouts/today").json()["session"]
    assert card["started"] == recorded_start(sh).strftime("%H:%M")


def test_model_flag_also_marks_a_walk_as_starting(env):
    sh, state, client = env
    chat(client, state, "walk, 20 minutes, heading to the treadmill now", "Ok." + walk(starting=True))
    assert minutes_ago(recorded_start(sh)) < 1


def test_finishing_a_starting_walk_updates_it_instead_of_adding(env):
    sh, state, client = env
    chat(client, state, "starting 20 min walk", "Enjoy." + walk(20))
    done = chat(client, state, "walk complete, 22 min", "Nice." + walk(22))
    rows = sh.tabs[WS_WORKOUT_LOGS].rows[1:]
    assert len(rows) == 1 and str(rows[0][7]) == str(22 * 60)
    assert done["workout"]["entries"]
    assert 21 < minutes_ago(recorded_start(sh)) < 24
    chat(client, state, "done with another 10 min walk", "Cooldown." + walk(10))
    assert len(sh.tabs[WS_WORKOUT_LOGS].rows) == 3


def test_user_can_correct_the_start(env):
    sh, state, client = env
    chat(client, state, "Workout core day", "Ready.")
    fix = directive({"workout_action": "set_start", "minutes_ago": 30})
    done, streamed = chat_streamed(client, state, "Update the start timestamp to 30min ago", "Ok." + fix)
    assert done["workout"]["action"] == "set_start" and "Workout start set to" in streamed
    assert "WORKOUT MODE" in state["prompt"]
    chat(client, state, "lat pulldowns 100x8", "Logged." + directive(
        {"workout_action": "log", "entries": [{"exercise": "Lat Pulldown", "raw": "lat pulldowns",
                                               "sets": [{"weight": 100, "reps": 8}]}]}))
    assert 29 < minutes_ago(recorded_start(sh)) < 32


def test_correction_after_end_workout_shows_an_updated_estimate(env):
    sh, state, client = env
    chat(client, state, "starting 20 min walk", "Enjoy." + walk())
    chat(client, state, "End workout", "Done.")
    fix = directive({"workout_action": "set_start", "minutes_ago": 60})
    _, streamed = chat_streamed(client, state, "my workout started 60 min ago", "Ok." + fix)
    assert "Workout start set to" in streamed and "60 min" in streamed and "Workout burn" in streamed


@pytest.mark.parametrize("payload", [{"minutes_ago": 600}, {"time": "nonsense"}, {}])
def test_bad_start_time_is_reported_not_saved(env, payload):
    sh, state, client = env
    _, streamed = chat_streamed(client, state, "fix my start time",
                                "Ok." + directive({"workout_action": "set_start", **payload}))
    assert "Start time not changed" in streamed
    assert WS_WORKOUT_STARTS not in sh.tabs


def test_model_written_burn_is_never_shown_or_stored(env):
    sh, state, client = env
    chat(client, state, "starting 20 min walk", "Enjoy." + walk())
    _, streamed = chat_streamed(client, state, "End workout", FAKE_BURN)
    stored = sh.tabs["Chat_History"].rows[-1][2]
    for text in (streamed, stored):
        assert text.count("Workout burn") == 1
        assert "218 lb" not in text and "193" not in text
    _, streamed = chat_streamed(client, state, "Updated summary?", FAKE_BURN)
    assert streamed.strip() == "Great work."


def test_history_does_not_put_the_app_block_in_the_models_mouth(monkeypatch):
    seen = {}

    class Chats:
        def create(self, model, config, history):
            seen["history"] = history

    monkeypatch.setattr(server, "_get_gemini", lambda: type("C", (), {"chats": Chats()})())
    ts = now().strftime("%Y-%m-%d %H:%M:%S")
    server._make_chat_session("m", "sys", [{"role": "assistant", "content": [FAKE_BURN], "timestamp": ts}])
    model, note = seen["history"]
    assert model.role == "model" and model.parts[0].text == "Great work."
    assert note.role == "user" and "Workout burn: ~193" in note.parts[0].text
