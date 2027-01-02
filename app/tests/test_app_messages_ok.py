"""Messages that a connected app may search (#295): taking that away while apps search, and your OK for each answer. All names and messages are
made up. Needs DATABASE_URL (see conftest.py)."""
import contextvars
import os
import re
import threading
import time

import psycopg
import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL (Postgres)")

from test_app_messages import LEVELS, apps, change, client, flat, once, page, reach, said, secrets, true_to_now, waiting  # noqa: E402, F401 - fixtures too
from test_app_searches import Model  # noqa: E402

from tealeaves import app_messages as am, config as cfg, db, search, worker  # noqa: E402
from tealeaves.api.pages.requests import _decide  # noqa: E402
from tealeaves.mcp_server import server, tokens  # noqa: E402
from tealeaves.privacy import forget, level, outbound  # noqa: E402


def told(apps, query, **kw) -> str:
    """The words of the refusal."""
    with pytest.raises(server.Refused) as e:
        apps.ask(query, **kw)
    return str(e.value)


def decide(apps, action="approve", at=0) -> str:
    rid, = apps.conn.execute("SELECT id FROM outbound_pending WHERE status = 'pending' ORDER BY id OFFSET %s LIMIT 1", (at,)).fetchone()
    apps.conn.commit()
    return _decide(rid, action)


def as_app(apps, do):
    """do() as a call of the app, with connections of its own."""
    marks = tokens.CURRENT.set(tokens.Caller(apps.token, "app", (), "outside")), server._FROM_HOME.set(True)
    try:
        return do()
    finally:
        tokens.CURRENT.reset(marks[0])
        server._FROM_HOME.reset(marks[1])


# ---------------------------------------------------------------- taking it away while apps search

TAKEN = {"revoke": "/apps/tokens/{}/revoke", "off": "/apps/tokens/{}/messages", "careful": "/settings/privacy-level/apps/careful", "forget": None}


def take_away(apps, page, how):
    """As the page does, and what it answers."""
    if how == "forget":
        with db.tx() as own:
            forget.forget(own, apps.ada)
        return
    r = page.post(TAKEN[how].format(apps.token), data={"message_search": "off"}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]


def is_taken(apps, how) -> bool:
    apps.conn.commit()
    choice, revoked = apps.conn.execute("SELECT message_search, revoked_at IS NOT NULL FROM mcp_tokens WHERE id = %s", (apps.token,)).fetchone()
    return {"revoke": revoked, "off": choice == "off", "careful": level.now(apps.conn, "apps") == level.CAREFUL,
            "forget": not [t for t in apps.texts() if "Ada" in t]}[how]


@pytest.mark.parametrize("how", TAKEN)
def test_taking_it_away_works_while_searches_run(apps, page, monkeypatch, how):
    """Three searches, each in the middle of its tables, over and over."""
    apps.level("as_written")
    apps.talk(apps.with_ben, "Ada Example had soup")
    apps.ready()
    apps.never_ask()
    real, inside, stop, odd = search._terms, threading.Event(), threading.Event(), []

    def slow(*a, **kw):
        out = real(*a, **kw)
        inside.set()
        time.sleep(0.15)
        return out
    monkeypatch.setattr(search, "_terms", slow)

    def app():
        while not stop.is_set():
            try:
                as_app(apps, lambda: server.search_messages("soup"))
            except server.Refused:
                pass
            except Exception as e:
                odd.append(repr(e))
    threads = [threading.Thread(target=app) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        assert inside.wait(10)
        take_away(apps, page, how)
        assert is_taken(apps, how)
    finally:
        stop.set()
        for t in threads:
            t.join(20)
    assert not odd


@pytest.mark.parametrize("how", TAKEN)
def test_taking_it_away_works_while_somebody_reads_the_tables_for_long(apps, page, how):
    """As the nightly backup does. The job empties them after it."""
    apps.level("as_written")
    apps.talk(apps.with_ben, "Ada Example had soup")
    apps.ready()
    apps.never_ask()
    with db.connect() as backup:
        for table in reversed(am.TABLES):
            backup.execute(f"LOCK TABLE {table} IN ACCESS SHARE MODE")
        take_away(apps, page, how)
        assert is_taken(apps, how)
        if how == "forget":
            assert not am.anything(apps.conn)
        else:
            assert am.anything(apps.conn)
            assert apps.conn.execute("SELECT count(*) FROM jobs WHERE type = 'app_messages' AND status = 'pending'").fetchone()[0] == 1
            assert "prepared" in told(apps, "soup") if how == "careful" else True
        apps.conn.commit()
        backup.rollback()
    apps.ready()
    assert not any("Ada" in t for t in apps.texts())
    if how in ("revoke", "off"):
        assert not am.anything(apps.conn)


def test_who_learns_a_name_and_who_turns_it_off_dont_wait_in_a_circle(apps, page, monkeypatch):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    apps.conn.execute("INSERT INTO persons (display_name) VALUES ('Zorblat Quux')")
    apps.conn.commit()
    real, there, out = cfg.set_state, threading.Event(), []

    def set_state(conn, key, v):
        if key == am.STATE and isinstance(v, dict) and v.get("digest") and threading.current_thread().name == "job":
            there.set()
            time.sleep(0.7)
        return real(conn, key, v)
    monkeypatch.setattr(am.cfg, "set_state", set_state)

    def job():
        with db.connect() as own:
            am.work(own, cfg.Config.load(own), Model())
            own.commit()
            out.append("ended")
    t = threading.Thread(target=job, name="job")
    t.start()
    assert there.wait(10)
    take_away(apps, page, "revoke")
    t.join(20)
    assert is_taken(apps, "revoke") and out == ["ended"]
    apps.ready()
    assert not am.anything(apps.conn)


def test_a_forget_and_a_revoke_with_an_answer_waiting(apps, page):
    """Both want that answer gone, and the revoke is there first."""
    apps.level("as_written")
    apps.talk(apps.with_ben, "Ada Example had soup")
    apps.ready()
    assert "waits" in told(apps, "soup")
    with db.connect() as own:
        tokens.revoke(own, apps.token)
        t = threading.Thread(target=take_away, args=(apps, page, "forget"))
        t.start()
        time.sleep(0.5)
        own.commit()
        t.join(20)
    assert not t.is_alive() and is_taken(apps, "forget") and not waiting(apps)


def test_a_search_has_all_its_tables_from_the_start_in_the_order_of_who_empties_them(apps, monkeypatch):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    real, seen = search.find, []

    def find(of, conn, *a, **kw):
        seen.extend(r[0] for r in conn.execute("SELECT relation::regclass::text FROM pg_locks WHERE pid = pg_backend_pid() AND mode = 'AccessShareLock' AND relation::regclass::text = ANY(%s)", (list(am.TABLES),)))
        return real(of, conn, *a, **kw)
    monkeypatch.setattr(search, "find", find)
    apps.never_ask()
    apps.ask("soup")
    assert set(seen) == set(am.TABLES)


def test_a_circle_that_postgres_ends_only_leaves_it_to_the_job(apps):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    out = []
    with db.connect() as one, db.connect() as two:
        one.execute("LOCK TABLE app_names IN ACCESS SHARE MODE")
        t = threading.Thread(target=lambda: out.append(am._empty(two, 30)))
        t.start()
        time.sleep(0.4)
        one.execute("SET LOCAL deadlock_timeout = '20s'")
        one.execute("SELECT count(*) FROM app_texts")
        t.join(20)
        two.rollback()
    assert out == [False] and am.anything(apps.conn)


def test_what_cannot_be_emptied_changes_nothing_for_the_page(apps, page, monkeypatch):
    def fails(*a, **kw):
        raise psycopg.errors.InternalError("no")
    apps.ready()
    monkeypatch.setattr(am, "tidy", fails)
    take_away(apps, page, "revoke")
    assert is_taken(apps, "revoke")


# ---------------------------------------------------------------- nothing is learned without an OK

def test_found_or_not_an_app_is_told_the_same_before_anything_is_searched(apps, monkeypatch):
    apps.talk(apps.with_ben, "the door code is 4821")
    apps.ready()
    later = []
    monkeypatch.setattr(server, "_later", lambda do: later.append((contextvars.copy_context(), do)))
    with pytest.MonkeyPatch.context() as m:
        m.setattr(search, "find", lambda *a, **kw: pytest.fail("searched during the call"))
        assert {told(apps, q) for q in ("4821", "9377", '"code is 4821"', '"code is 4822"', "code", "zeppelin") for _ in range(2)} == {server.WAITS}
    for context, do in later:
        context.run(do)
    assert len(later) == 6
    assert sorted(b["total"] for _, b in waiting(apps)) == [0, 0, 1, 1, 1, 1]
    assert {told(apps, q) for q in ("4821", "9377")} == {server.WAITS}   # still, now that both wait on the page
    assert not apps.conn.execute("SELECT count(*) FROM outbound_log").fetchone()[0] and "zeppelin" not in str(apps.conn.execute("SELECT payload FROM outbound_pending").fetchall())


def test_a_cursor_says_nothing(apps):
    for n in range(7):
        apps.talk(apps.with_ben, f"soup number {n}")
    apps.ready()
    odd = ("5", "10", "99", "0", "-1", "x", "5.", "5." + "0" * 24, "\u0665.x")
    assert {told(apps, q, cursor=x) for q in ("soup", "zeppelin") for x in odd} == {server.NOT_A_CURSOR} and not waiting(apps)
    apps.never_ask()
    assert {told(apps, q, cursor=x) for q in ("soup", "zeppelin") for x in odd} == {server.NOT_A_CURSOR}
    cursor = apps.ask("soup")["next_cursor"]
    assert len(apps.ask("soup", cursor=cursor)["conversations"]) == 2
    assert told(apps, "number", cursor=cursor) == told(apps, "soup", cursor=cursor + "0") == server.NOT_A_CURSOR   # of another search
    apps.conn.execute("DELETE FROM messages WHERE body LIKE 'soup%%' AND body > 'soup number 3'")
    apps.conn.commit()
    assert told(apps, "soup", cursor=cursor) == server.NOT_A_CURSOR   # past the end by now
    cfg.set_ui_setting(apps.conn, "analysis.outside.require_preview", "per_job_type")
    apps.conn.commit()
    assert told(apps, "soup", cursor=cursor) == server.WAITS   # which an app is told only with your OK
    decide(apps)
    out = apps.ask("soup", cursor=cursor)
    assert out["conversations"] == [] and out["notes"] == server.NOT_A_CURSOR


def test_nothing_found_waits_too_and_says_so_on_requests(apps, page):
    apps.ready()
    assert "waits" in told(apps, "zeppelin")
    text = flat(page.get("/requests").text)
    assert "Nothing found, for a model outside" in text and "zeppelin" not in text
    rid, = apps.conn.execute("SELECT id FROM outbound_pending").fetchone()
    apps.conn.commit()
    assert "It tells the app that its search found nothing." in flat(page.get(f"/requests/waiting/{rid}").text)
    decide(apps)
    out = apps.ask("zeppelin")
    assert out["conversations"] == [] and out["total"] == 0 and out["searched"]["conversations"] == 5
    assert "waits" in told(apps, "zeppelin")


def test_a_search_that_takes_too_long_waits_for_your_ok_like_any_other(apps, monkeypatch):
    apps.talk(apps.with_ben, "soup")
    apps.ready()

    def fails(*a, **kw):
        raise search.TooLong
    monkeypatch.setattr(search, "find", fails)
    assert told(apps, "soup") == server.WAITS
    decide(apps)
    assert apps.ask("soup")["notes"] == server.TOO_LONG


def test_an_answer_for_your_ok_is_made_again_when_other_work_was_in_its_way(apps, monkeypatch):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    real, tries = search.find, []

    def find(*a, **kw):
        tries.append(1)
        if len(tries) < 3:
            raise search.Busy
        return real(*a, **kw)
    monkeypatch.setattr(search, "find", find)
    assert told(apps, "soup") == server.WAITS
    assert len(waiting(apps)) == 1 and len(tries) == 3
    monkeypatch.setattr(search, "find", lambda *a, **kw: 1 / 0)
    assert told(apps, "stew") == server.WAITS and len(waiting(apps)) == 1 and not any(server._making.values())


def test_it_is_made_after_the_call(apps, monkeypatch):
    """With the thread that does so on a server."""
    monkeypatch.undo()
    from tealeaves.privacy import gate
    monkeypatch.setattr(server, "_gate", lambda *a, **kw: level.CAREFUL)
    monkeypatch.setattr(gate, "presidio_url", lambda *a: None, raising=False)
    done = threading.Event()

    def made(asked, first, keep):
        assert (asked.typed, first, keep) == ("soup", True, True)
        done.set()
        raise server.Refused(server.WAITS)
    monkeypatch.setattr(server, "_search_messages", made)
    monkeypatch.setattr(am, "ready", lambda *a: "x")
    monkeypatch.setattr(server, "MAKE_AGAIN_S", 0)
    monkeypatch.setattr(server, "MAKE_WITHIN_S", 1)
    assert told(apps, "soup") == server.WAITS
    assert done.wait(30)
    until = time.monotonic() + 30
    while any(server._making.values()) and time.monotonic() < until:  # the thread is done with it before the next test counts
        time.sleep(0.01)
    assert not any(server._making.values())


def test_ten_questions_of_each_token_wait_whatever_was_found(apps, monkeypatch):
    monkeypatch.setattr(outbound, "MOST_WAITING", 3)
    apps.talk(apps.with_ben, "soup and stew")
    apps.ready()
    first = apps.token
    for q in ("soup", "zeppelin", "stew", "soup", "zeppelin"):
        assert told(apps, q) == server.WAITS
    assert {told(apps, q) for q in ("and", "nothing")} == {"3 answers wait for approval on the Requests page in tealeaves already. Ask again after that."}
    apps.make("own")
    assert told(apps, "and") == server.WAITS   # another app has its own
    decide(apps, "reject")
    assert told(apps, "soup", token=first) == server.DECLINED
    assert told(apps, "nothing", token=first) == server.WAITS


def test_the_limit_holds_for_calls_at_the_same_moment(apps, monkeypatch):
    monkeypatch.setattr(outbound, "MOST_WAITING", 4)
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    at, out = threading.Barrier(12), []

    def app(n):
        at.wait()
        try:
            as_app(apps, lambda: server.search_messages(f"word{n}"))
        except server.Refused as e:
            out.append(str(e))
    threads = [threading.Thread(target=app, args=(n,)) for n in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(waiting(apps)) == 4 and out.count(server.WAITS) == 4 and len(out) == 12


def test_the_limit_holds_where_it_is_stored(apps, monkeypatch):
    """As another server would that doesn't know what this one is making."""
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    assert told(apps, "soup") == server.WAITS
    monkeypatch.setattr(outbound, "MOST_WAITING", 1)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(outbound, "questions_waiting", lambda conn, token, real=outbound.questions_waiting, calls=[]: (calls.append(1), set() if len(calls) == 1 else real(conn, token))[1])
        assert told(apps, "stew") == server.WAITS
    assert len(waiting(apps)) == 1


# ---------------------------------------------------------------- what an OK stands for

def test_an_ok_for_one_answer_is_used_up_by_it(apps):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    assert "waits" in told(apps, "soup")
    assert decide(apps) == "Approved. The app gets it once, when it asks the same again."
    assert said(apps.ask("soup")) == ["soup"]
    assert not waiting(apps, "approved")
    assert "waits" in told(apps, "soup") and len(waiting(apps)) == 1


def test_an_ok_for_one_answer_goes_once_to_two_calls_at_once(apps, monkeypatch):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    assert "waits" in told(apps, "soup")
    decide(apps)
    both, out = threading.Barrier(2), []
    real = outbound.hold_answer
    monkeypatch.setattr(outbound, "hold_answer", lambda *a, **kw: (both.wait(10), real(*a, **kw))[1])

    def app():
        try:
            out.append(len(as_app(apps, lambda: server.search_messages("soup"))["conversations"]))
        except server.Refused as e:
            out.append(str(e))
    threads = [threading.Thread(target=app) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sorted(out, key=str) == [1, server.WAITS]


def test_an_ok_is_for_the_answer_you_saw(apps):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    assert "waits" in told(apps, "soup")
    decide(apps)
    apps.talk(apps.with_ben, "more soup")
    apps.ready()
    assert "waits" in told(apps, "soup")
    (_, body), = waiting(apps)
    assert body["total"] == 2 and not waiting(apps, "approved")


def test_stop_takes_back_all_that_it_let_through(apps, page, monkeypatch):
    apps.talk(apps.with_ben, "soup and stew")
    apps.ready()
    for q in ("soup", "stew", "and"):
        assert told(apps, q) == server.WAITS
    assert "Answers to every app outside go without asking for 30 days." in decide(apps, "approve_type")
    assert said(apps.ask("stew")) and said(apps.ask("zeppelin soup")) is not None
    page.post("/requests/approved/messages_outside/stop", data={"on": str(level.CAREFUL)})
    assert {told(apps, q) for q in ("soup", "stew", "and")} == {server.WAITS}
    # And it counts no longer than that kind is approved, without a Stop
    decide(apps, "approve_type")
    cfg.set_state(apps.conn, "outside_approved_job_types", {"messages_outside": "2020-01-01T00:00:00+00:00"})
    apps.conn.commit()
    monkeypatch.setattr(search, "find", lambda *a, **kw: pytest.fail("searched"))
    monkeypatch.setattr(server, "_later", lambda do: None)
    assert told(apps, "stew") == server.WAITS


def test_every_page_says_which_apps_an_ok_for_the_kind_is_for(apps, page):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    outside = apps.token
    assert told(apps, "soup") == server.WAITS
    assert "let that kind go without asking for 30 days, for every app outside" in flat(page.get("/requests").text)
    apps.make("own")
    assert told(apps, "soup") == server.WAITS
    text = flat(page.get("/requests").text)
    assert "For messages that is for every app outside or every app on your network" in text
    opened = lambda: flat(page.post(f"/apps/tokens/{apps.token}/messages", data={"message_search": "outside"}).text)  # noqa: E731
    assert "Each answer waits for your OK on Requests , also one that found nothing" in opened() and "every app outside go without asking for 30 days" in opened()
    rid, = apps.conn.execute("SELECT id FROM outbound_pending WHERE token_id = %s", (outside,)).fetchone()
    apps.conn.commit()
    assert "for every app outside" in flat(page.get(f"/requests/waiting/{rid}").text)
    _decide(rid, "approve_type")
    text = opened()
    assert re.search(r"Answers go without asking you until \d+ \w+, as you approved that for every app outside", text) and "Each answer waits" not in text
    assert "to every app outside, until" in flat(page.get("/requests").text)
    cfg.set_ui_setting(apps.conn, "analysis.outside.require_preview", "always")
    apps.conn.commit()
    assert "Each answer waits for your OK" in opened() and "30 days" not in opened()


# ---------------------------------------------------------------- how long an answer is kept

@pytest.mark.parametrize("status", ("pending", "approved", "rejected"))
@pytest.mark.parametrize("act", ("edit", "gone_message", "keep_out", "chat_out", "delete", "forget", "name", "regroup", "off", "revoke", "as_written"))
def test_an_answer_goes_with_what_is_in_it(apps, act, status):
    apps.talk(apps.with_ada, "the kayak of boaty")
    apps.talk(apps.with_ben, "a soup")
    apps.ready()
    assert told(apps, "kayak") == told(apps, "soup") == server.WAITS
    apps.conn.execute("UPDATE outbound_pending SET status = %s, decided_at = now()", (status,))
    apps.conn.commit()
    if act == "name":
        apps.conn.execute("UPDATE persons SET nicknames = ARRAY['boaty'] WHERE id = %s", (apps.ben,))
        apps.ready()
    elif act == "regroup":
        apps.conn.execute("DELETE FROM sessions WHERE chat_id = %s", (apps.with_ada,))
        apps.conn.commit()
    else:
        change(apps, act)
    left = waiting(apps, status)
    assert [m["text"] for _, b in left for x in b["conversations"] for m in x["messages"]] == ([] if act in ("off", "revoke", "as_written") else ["a soup"])


def test_an_answer_goes_a_week_after_you_decided_and_with_its_token(apps, monkeypatch):
    apps.talk(apps.with_ben, "soup and stew")
    apps.ready()
    for q in ("soup", "stew", "and"):
        told(apps, q)
    decide(apps, "reject")
    decide(apps)
    apps.conn.execute("UPDATE outbound_pending SET decided_at = now() - interval '6 days 23 hours' WHERE decided_at IS NOT NULL")
    assert outbound.drop_old_answers(apps.conn) == 0
    apps.conn.execute("UPDATE outbound_pending SET decided_at = now() - interval '7 days 1 minute' WHERE decided_at IS NOT NULL")
    assert outbound.drop_old_answers(apps.conn) == 2 and len(waiting(apps)) == 1
    apps.conn.execute("UPDATE mcp_tokens SET expires_at = now() - interval '1 second'")
    apps.conn.commit()
    worker._pass("cpu", apps.conn, True, False, {"budget_checked": 0, "embedding_checked": time.time(), "started": time.time()})
    assert not waiting(apps)


def test_what_somebody_else_has_is_not_waited_for(apps):
    apps.talk(apps.with_ben, "soup")
    apps.ready()
    told(apps, "soup")
    with db.connect() as other:
        other.execute("SELECT 1 FROM outbound_pending FOR UPDATE")
        began = time.monotonic()
        tokens.revoke(apps.conn, apps.token)
        apps.conn.commit()
        assert time.monotonic() - began < 2 and len(waiting(apps)) == 1
        other.rollback()
    assert outbound.drop_old_answers(apps.conn) == 1


# ---------------------------------------------------------------- the rest

def test_a_forget_takes_all_when_nobody_knows_what_it_was_made_with(apps):
    apps.level("as_written")
    apps.talk(apps.with_ben, "Ada Example had soup")
    apps.ready()
    cfg.set_state(apps.conn, am.STATE, None)
    apps.conn.commit()
    forget.forget(apps.conn, apps.ada)
    assert not am.anything(apps.conn)


def test_a_forget_takes_their_names_in_the_same_step(apps):
    apps.talk(apps.with_ben, "Ada Example had soup")
    apps.ready()
    ada = apps.name(apps.ada)
    count = lambda: apps.conn.execute("SELECT count(*) FROM app_names WHERE stand_in = %s", (ada,)).fetchone()[0]  # noqa: E731
    assert count()
    forget.forget(apps.conn, apps.ada)
    assert not count()
    apps.conn.commit()
    apps.ready()
    true_to_now(apps)


def test_somebody_forgotten_right_after_the_search_stops_the_answer(apps, monkeypatch):
    apps.talk(apps.group, (apps.ada, "kayak"), (apps.ben, "a boat"))
    apps.ready()
    apps.never_ask()
    once(monkeypatch, am, "progress", lambda: monkeypatch.setattr(server.Anonymiser, "_person_tokens", lambda self, ids: {}), after=True)
    assert told(apps, "kayak") == server.CHANGED


def test_outside_sent_again_after_another_admins_no_asks_again(apps, page):
    url, yes = f"/apps/tokens/{apps.token}/messages", {"message_search": "outside"}
    page.post(url, data={"message_search": "off"})
    form = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', page.post(url, data=yes).text))
    page.post(url, data=form)
    assert reach(apps.conn, "app outside") == "outside"
    page.post(url, data={"message_search": "off"})
    assert "Let it search from outside" in page.post(url, data=form).text and reach(apps.conn, "app outside") == "off"


def test_the_choice_is_read_when_nobody_else_changes_it(apps, page):
    url = f"/apps/tokens/{apps.token}/messages"
    with db.connect() as other:
        tokens.set_message_search(other, apps.token, "off")
        out = []
        t = threading.Thread(target=lambda: out.append(page.post(url, data={"message_search": "outside"}).text))
        t.start()
        t.join(0.7)
        assert t.is_alive()
        other.commit()
        t.join(20)
    assert "Let it search from outside" in out[0] and reach(apps.conn, "app outside") == "off"


@pytest.mark.parametrize("name", ("x_original_forwarded_for", "x_envoy_external_address", "x_cluster_client_ip", "fastly_client_ip", "x_azure_clientip"))
def test_more_headers_that_say_an_address(name):
    from test_app_messages import from_home
    assert from_home("172.18.0.1", **{name: "192.168.1.9"}) and not from_home("172.18.0.1", **{name: "8.8.8.8"})
    assert not from_home("172.18.0.1", x_forwarded="for=8.8.8.8") and from_home("172.18.0.1", x_forwarded="for=192.168.1.9")
