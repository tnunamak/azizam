"""SQLite rules and executable correspondence with the one-file TLA model."""
import random
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from gateway.library_copies import LibraryCopies

NAME = "a" * 64 + ".flac"


class Clock:
    now = 100_000.0

    def __call__(self):
        return self.now


def fixture(tmp_path):
    clock = Clock()
    return LibraryCopies(tmp_path / "jobs.db", clock=clock), clock


def plan(db, v=1, library="L", name=NAME):
    return db.plan(library, name, str(v), v, modified_ns=v, clean_version=1)


def prove(db, row):
    return db.prove(row.key, sha256=row.sha256, size=row.size)


def test_plan_and_proof(tmp_path):
    db, clock = fixture(tmp_path)
    a = plan(db)
    assert a.state == "sending" and a.clean_version == 1
    assert a.key.startswith("files/") and a.key.endswith(".flac") and len(a.key) == 43
    assert plan(db) is None
    assert not db.prove(a.key, sha256="wrong", size=a.size)
    assert not db.prove(a.key, sha256=a.sha256, size=a.size + 1)
    assert db.stored("L", NAME) is None
    assert prove(db, a)
    assert db.stored("L", NAME).proven_at == clock.now
    assert not prove(db, a) and plan(db) is None
    db.close()


def test_newer_proof_retires_older_and_ties(tmp_path):
    db, clock = fixture(tmp_path)
    a, b = plan(db, 1), plan(db, 2)
    assert prove(db, a)
    assert prove(db, b)
    assert db.stored("L", NAME).key == b.key
    assert db.stored_names("L") == {NAME: db.stored("L", NAME)}
    assert db.due("L", "retiring", limit=10)[0].key == a.key
    assert not prove(db, a)
    clock.now -= 1
    c = plan(db, 3)
    assert prove(db, c) and db.stored("L", NAME).key == c.key
    db.close()


def test_sent_failed_due_counts(tmp_path):
    db, clock = fixture(tmp_path)
    a = plan(db)
    db.sent(a.key)
    db.failed(a.key, "temporary", retry_after=5)
    assert db.due("L", "sending", limit=1) == []
    clock.now += 5
    row = db.due("L", "sending", limit=1)[0]
    assert (row.tries, row.error, row.last_sent_at, row.next_try_at) == (1, "temporary", clock.now - 5, clock.now)
    assert db.due("L", "sending", limit=0) == []
    db.close()


def test_give_up_retire_and_forget(tmp_path):
    db, clock = fixture(tmp_path)
    a, b = plan(db, 1), plan(db, 2)
    db.sent(a.key)
    db.give_up(a.key)
    assert not prove(db, a)
    assert not db.forget(a.key)
    assert db.retire_name(NAME) == 1
    assert db.retire_name(NAME) == 0
    assert db.forget(b.key)
    clock.now += 86400
    assert not db.forget(a.key)
    clock.now += 1
    assert db.forget(a.key) and not db.forget(a.key)
    assert db.library_ids() == set()
    db.close()


def test_each_storage_has_its_own_copies(tmp_path):
    db, _ = fixture(tmp_path)
    old, new = plan(db, library="old"), plan(db, library="new")
    assert prove(db, old) and prove(db, new)
    assert db.stored("old", NAME).key == old.key and db.stored("new", NAME).key == new.key
    assert db.stored_digests("new") == {"a" * 64: NAME} and db.stored_digests("other") == {}
    assert db.library_ids() == {"old", "new"}
    assert db.retire_name(NAME) == 2 and db.stored_names("new") == {}
    assert [row.key for row in db.due("old", "retiring", limit=9)] == [old.key]
    db.close()


def test_a_known_file_is_noted_again_without_a_new_copy(tmp_path):
    db, _ = fixture(tmp_path)
    a = plan(db)
    assert db.plan("L", NAME, "1", 1, modified_ns=99, clean_version=2) is None
    row = db.current("L")[NAME]
    assert (row.key, row.modified_ns, row.clean_version) == (a.key, 99, 2)
    db.close()


def test_every_change_is_seen(tmp_path):
    db, _ = fixture(tmp_path)
    a = plan(db)
    stamp = db.changes()
    assert db.changes() == stamp
    assert db.retire_name(NAME) == 1
    assert db.changes() != stamp
    assert not prove(db, a)
    stamp = db.changes()
    b = plan(db)
    assert b.key != a.key and db.changes() != stamp
    db.close()


def test_concurrent_plan(tmp_path):
    db, clock = fixture(tmp_path)
    other = LibraryCopies(tmp_path / "jobs.db", clock=clock)
    barrier = Barrier(2)
    def race(instance):
        barrier.wait()
        return plan(instance)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(race, (db, other)))
    assert sum(row is not None for row in results) == 1
    assert len(db.current("L")) == 1
    other.close()
    db.close()


def test_stored_names_many_rows(tmp_path):
    db, _ = fixture(tmp_path)
    with sqlite3.connect(tmp_path / "jobs.db") as conn:
        conn.executemany(
            "INSERT INTO library_copies(key,library_id,name,sha256,size,modified_ns,clean_version,state,created_at)"
            " VALUES(?,'L',?,'h',1,1,1,'stored',?)",
            ((str(i), str(i // 2), i) for i in range(100_000)),
        )
    names = db.stored_names("L")
    assert len(names) == 50_000 and names["0"].key == "1" and names["49999"].key == "99999"
    db.close()


class World:
    """Each step invokes real journal methods; local/object effects are simulated."""
    def __init__(self, db, audit, clock, mutant=None):
        self.db, self.audit, self.clock, self.mutant = db, audit, clock, mutant
        self.live, self.current, self.local, self.fetch = True, 1, 1, None
        self.remote, self.puts, self.dels = {}, set(), set()
        self.makes = 1

    def rows(self):
        return {r[0]: (int(r[1]), r[2]) for r in self.audit.execute(
            "SELECT key,sha256,state FROM library_copies WHERE name=?", (NAME,))}

    def actions(self):
        rows = self.rows()
        actions = []
        if self.live and self.local:
            if self.local == self.current and self.current < 4:
                actions.append(("clean", None))
            if not any(v == self.local and s != "retiring" for v, s in rows.values()):
                actions.append(("plan", None))
        for key, (v, state) in rows.items():
            if state == "sending":
                if v == self.local:
                    actions.append(("send", key))
                if self.remote.get(key) == v:
                    actions.append(("prove", key))
                if self.local and self.local != v:
                    actions.append(("give_up", key))
            if state == "stored" and self.remote.get(key) == v:
                if self.live and self.local and (v == self.local or self.mutant == "free"):
                    actions.append(("free", key))
                if self.live and not self.local and self.fetch is None:
                    actions.append(("fetch", key))
            if state == "retiring":
                actions.append(("send_delete", key))
                if key not in self.remote and (self.mutant == "forget" or not any(p[0] == key for p in self.puts)):
                    actions.append(("forget", key))
        actions += [("put_arrives", p) for p in sorted(self.puts)]
        actions += [("delete_arrives", k) for k in sorted(self.dels)]
        if self.fetch is not None:
            actions += [("fetch_end", None), ("crash", None)]
        if self.live:
            actions.append(("delete", None))
        elif self.makes < 3:
            actions.append(("make", None))
        return actions

    def step(self, action, arg=None):
        rows = self.rows()
        if action == "clean":
            self.current += 1
            self.local = self.current
        elif action == "plan":
            if self.mutant == "reuse" and rows:
                # TLA's broken key variant overwrites the row under the original key.
                key = next(iter(rows))
                with self.audit:
                    self.audit.execute("UPDATE library_copies SET sha256=?,size=?,state='sending' WHERE key=?",
                                       (str(self.local), self.local, key))
            else:
                assert plan(self.db, self.local) is not None
        elif action == "send":
            self.db.sent(arg)
            self.puts.add((arg, rows[arg][0]))
        elif action == "put_arrives":
            self.puts.remove(arg)
            self.remote[arg[0]] = arg[1]
        elif action == "prove":
            assert self.db.prove(arg, sha256=str(rows[arg][0]), size=rows[arg][0])
        elif action == "give_up":
            self.db.give_up(arg)
        elif action == "free":
            self.local = 0
        elif action == "fetch":
            self.fetch = rows[arg][0]
        elif action == "fetch_end":
            if self.mutant == "fetch" or (self.live and not self.local and self.fetch == self.current):
                self.local = self.fetch
            self.fetch = None
        elif action == "crash":
            self.fetch = None
        elif action == "delete":
            self.db.retire_name(NAME)
            self.live, self.local = False, 0
        elif action == "make":
            self.live, self.current, self.local = True, 1, 1
            self.makes += 1
        elif action == "send_delete":
            self.dels.add(arg)
        elif action == "delete_arrives":
            self.dels.remove(arg)
            self.remote.pop(arg, None)
        elif action == "forget":
            # A settled request means the model's 24h late-arrival bound passed.
            # Advance only when no outstanding PUT can arrive, except the mutant.
            if self.mutant != "forget":
                self.clock.now += 86401
            self.db.forget(arg, wait_s=-1 if self.mutant == "forget" else 86400)
        self.check()

    def check(self):
        rows = self.rows()
        assert not self.live or self.local == self.current or any(
            v == self.current and s == "stored" and self.remote.get(k) == v for k, (v, s) in rows.items()
        ), "NeverLost"
        assert self.live or self.local == 0, "DeletedStaysDeleted"
        assert self.remote.keys() <= rows.keys(), "NothingForgotten"


def test_model_random(tmp_path):
    db, clock = fixture(tmp_path)
    rng = random.Random(72835)
    with sqlite3.connect(tmp_path / "jobs.db") as audit:
        start = time.monotonic()
        for _ in range(3000):
            # Independent initial state; the audit connection never mutates a live sequence.
            with audit:
                audit.execute("DELETE FROM library_copies")
            w = World(db, audit, clock)
            for _ in range(40):
                actions = w.actions()
                if actions:
                    w.step(*rng.choice(actions))
                else:
                    w.check()
        print(f"120000 model steps in {time.monotonic()-start:.2f}s")
    db.close()


def mutant_trace(tmp_path, mutant):
    db, clock = fixture(tmp_path)
    with sqlite3.connect(tmp_path / "jobs.db") as audit:
        w = World(db, audit, clock, mutant)
        w.step("plan")
        a = next(iter(w.rows()))
        w.step("send", a)
        if mutant == "forget":
            w.step("delete")
            w.step("forget", a)
            bad = ("put_arrives", (a, 1))
            expected = "NothingForgotten"
        else:
            w.step("put_arrives", (a, 1))
            w.step("prove", a)
            if mutant == "free":
                w.step("clean")
                bad, expected = ("free", a), "NeverLost"
            elif mutant == "fetch":
                w.step("free", a)
                w.step("fetch", a)
                w.step("delete")
                bad, expected = ("fetch_end", None), "DeletedStaysDeleted"
            else:
                w.step("delete")
                w.step("send_delete", a)
                w.step("make")
                w.step("plan")
                w.step("send", a)
                w.step("put_arrives", (a, 1))
                w.step("prove", a)
                w.step("free", a)
                bad, expected = ("delete_arrives", a), "NeverLost"
        try:
            w.step(*bad)
        except AssertionError as exc:
            assert str(exc).splitlines()[0] == expected
        else:
            raise AssertionError(f"{mutant} not caught")
    db.close()


def test_reused_key_mutant(tmp_path):
    mutant_trace(tmp_path, "reuse")


def test_free_without_hash_mutant(tmp_path):
    mutant_trace(tmp_path, "free")


def test_publish_without_recheck_mutant(tmp_path):
    mutant_trace(tmp_path, "fetch")


def test_forget_early_mutant(tmp_path):
    mutant_trace(tmp_path, "forget")


def test_the_list_teaches_only_what_the_table_does_not_know(tmp_path):
    """Any history of one file, a table from any moment of it (now, or a backup) and the list as last written: the version
    that counts after ``adopt`` is that of the newer of the two, and its object is still on the storage."""
    newer_table = older_table = 0
    for seed in range(300):
        rng, clock = random.Random(seed), Clock()
        db = LibraryCopies(tmp_path / f"{seed}.db", clock=clock)
        objects, listed, listed_at, backups, version = set(), None, -1, [], 0
        for step in range(rng.randrange(4, 25)):
            clock.now += 1
            act = rng.choice(["plan", "prove", "prove", "delete", "list", "list", "remove", "remove", "backup"])
            if act == "plan":
                version += 1
                plan(db, version)
            elif act == "prove" and (rows := db.due("L", "sending", limit=9)):
                row = rng.choice(rows)
                db.sent(row.key)
                objects.add(row.key)
                prove(db, row)
            elif act == "delete" and rng.random() < .4:
                db.retire_name(NAME)
            elif act == "list":
                listed, listed_at = db.stored("L", NAME), step
            elif act == "remove":       # as the copier does: never while the list names it
                for row in db.due("L", "retiring", limit=9):
                    if listed is None or listed.key != row.key:
                        objects.discard(row.key)
                        db.forget(row.key, wait_s=-1)
            elif act == "backup":
                path = tmp_path / f"{seed}-{step}.db"
                with sqlite3.connect(db._path) as source, sqlite3.connect(path) as target:
                    source.backup(target)
                backups.append((step, path))
        backups.append((99, db._path))
        for at, path in backups:
            table = LibraryCopies(path, clock=clock)
            before = table.stored("L", NAME)
            if listed is not None:
                table.adopt("L", [{key: getattr(listed, key) for key in ("name", "key", "sha256", "size", "modified_ns")}])
            after = table.stored("L", NAME)
            if at >= listed_at:
                newer_table += listed is not None
                assert (after and after.key) == (before and before.key), (seed, at)
            elif listed is not None:
                older_table += 1
                assert after.key == listed.key, (seed, at)
            # A backup between the last list and the end can name an object that was replaced since; nothing tells it so.
            if after is not None and (at == 99 or at < listed_at and listed is not None):
                assert after.key in objects, (seed, at)
            table.close()
        db.close()
    assert newer_table > 50 and older_table > 50
