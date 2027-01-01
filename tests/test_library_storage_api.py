"""The owner connects a storage of their own, sees how it is doing, and disconnects it. Nobody else can."""
from __future__ import annotations

import hashlib
import json
import os
import threading

import pytest

from gateway import accounts, admin_store, library_files, library_restore, library_storage, library_sync, log_scrub, secret_store
from gateway.library_copies import LibraryCopies
from gateway.library_files import LibraryFiles
from gateway.library_store import S3Store, StoreError
from gateway.library_sync import LibrarySync, Trouble
from tests.support.fake_upstream.object_storage import FakeObjectStorage
from tests.library_storage_rig import flac, png
from tests.test_signin_who_can_enter import csrf_for, gateway, owner_and_admin  # noqa: F401  (gateway is a fixture)

PATH = "/admin/api/operator/library-storage"


def quick(place, access, secret):
    return S3Store(place, access, secret, connect_s=1, read_s=2, attempts=1)


@pytest.fixture
def library(gateway, tmp_path, monkeypatch):  # noqa: F811
    """The gateway's own Library, with a folder and a table of this test."""
    import proxy

    folder = tmp_path / "media"
    folder.mkdir()
    monkeypatch.setattr(proxy, "IMAGE_CACHE_DIR", folder)
    copies = LibraryCopies(tmp_path / "library_copies.db")
    monkeypatch.setattr(proxy.LIBRARY_FILES, "_copies", lambda: copies)
    monkeypatch.setattr(proxy.LIBRARY_STORAGE, "_make_store", quick)
    monkeypatch.setattr(proxy.LIBRARY_SYNC, "trouble", None)
    monkeypatch.setattr(proxy.LIBRARY_SYNC, "_stopping", threading.Event())     # an earlier test may have ended the gateway
    monkeypatch.setattr(library_sync, "MANIFEST_EVERY_S", 0)
    with FakeObjectStorage() as storage:
        yield storage
    proxy.LIBRARY_FILES.connected = None
    copies.close()


def body(storage, **changed):
    return {"address": storage.endpoint, "bucket": storage.bucket, "folder": "library", "region": "",
            "access_key_id": storage.access_key, "secret_access_key": storage.secret_key, **changed}


def connect(owner, storage, **changed):
    revision = owner.get(PATH).json()["revision"]
    return owner.put(PATH, headers={**csrf_for(owner), "If-Match": f'"{revision}"'}, json=body(storage, **changed))


def add(content: bytes, ending: str):
    import proxy

    path = proxy.IMAGE_CACHE_DIR / f"{hashlib.sha256(content).hexdigest()}{ending}"
    path.write_bytes(content)
    return path


def copy_all():
    import proxy

    proxy.LIBRARY_SYNC.run_once(proxy.LIBRARY_FILES.connected)


def test_the_owner_connects_a_storage_and_sees_the_files_arrive(gateway, library):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    path = add(flac(), ".flac")
    before = owner.get(PATH)
    assert before.json()["storage"] is None and before.headers["cache-control"] == "no-store"
    assert before.json()["here"] == {"path": str(path.parent), "files": 1, "bytes": path.stat().st_size}
    connected = connect(owner, library)
    assert connected.status_code == 200, connected.text
    one, none = {"files": 1, "bytes": path.stat().st_size}, {"files": 0, "bytes": 0}
    shown = connected.json()["storage"]
    assert shown == {"address": library.endpoint, "bucket": library.bucket, "folder": "library", "region": "", "state": "ok",
                     "message": None, "since": None, "copied": none, "to_copy": one, "only_there": none,
                     "keep_here_gb": 10, "no_room": False, "too_large": 0,
                     "unreadable": 0}
    copy_all()
    shown = owner.get(PATH).json()["storage"]
    assert (shown["copied"], shown["to_copy"]) == (one, none)
    path.unlink()
    assert owner.get(PATH).json()["storage"]["only_there"] == one
    assert admin_store.list_audit(path=gateway.path, action_prefix="operator.library_storage.")


def test_the_keys_are_stored_as_secrets_and_never_shown(gateway, library):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    answer = connect(owner, library)
    setting = admin_store.get_operator_setting(library_storage.SETTING_KEY, path=gateway.path)
    audit = admin_store.list_audit(path=gateway.path, action_prefix="operator.library_storage.")
    for text in (answer.text, owner.get(PATH).text, json.dumps(setting), json.dumps(audit, default=str)):
        assert library.secret_key not in text and library.access_key not in text
    again = connect(owner, library)     # new keys take the place of the old ones
    assert again.status_code == 200, again.text
    fresh = admin_store.get_operator_setting(library_storage.SETTING_KEY, path=gateway.path)["value"]
    assert fresh["secret_key_ref"] != setting["value"]["secret_key_ref"]
    assert fresh["library_id"] == setting["value"]["library_id"]


def test_only_the_owner_may_see_or_change_it(gateway, library):  # noqa: F811
    _, _, _, admin = owner_and_admin(gateway)
    headers = {**csrf_for(admin), "If-Match": "0"}
    answers = [admin.get(PATH), admin.put(PATH, headers=headers, json=body(library)), admin.delete(PATH, headers=headers),
               admin.patch(PATH, headers=headers, json={"keep_here_gb": 1})]
    assert [answer.status_code for answer in answers] == [403] * 4
    assert not library.requests


@pytest.mark.parametrize(("method", "module", "moment"), [
    ("PUT", secret_store, "put_provider_secret"), ("PUT", admin_store, "put_operator_setting_with_audit"),
    ("PATCH", admin_store, "put_operator_setting_with_audit"), ("DELETE", admin_store, "put_operator_setting_with_audit")])
def test_nothing_changes_when_the_owner_signs_out_everywhere_first(gateway, library, monkeypatch, method, module, moment):  # noqa: F811
    owner, owner_id, *_ = owner_and_admin(gateway)
    assert connect(owner, library).status_code == 200
    before = gateway.rows("SELECT * FROM operator_settings"), gateway.rows("SELECT * FROM provider_secrets")
    original, ended = getattr(module, moment), []

    def sign_out_first(*args, **kw):
        ended or ended.append(accounts.revoke_person_sessions(owner_id, path=gateway.path))
        return original(*args, **kw)

    revision = owner.get(PATH).json()["revision"]
    monkeypatch.setattr(module, moment, sign_out_first)
    refused = owner.request(method, PATH, headers={**csrf_for(owner), "If-Match": f'"{revision}"'},
                            json={"PUT": body(library), "PATCH": {"keep_here_gb": 1}}.get(method))

    assert ended and refused.status_code == 401, refused.text
    assert (gateway.rows("SELECT * FROM operator_settings"), gateway.rows("SELECT * FROM provider_secrets")) == before


def test_a_change_needs_the_revision_it_was_made_from(gateway, library):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    assert owner.put(PATH, headers=csrf_for(owner), json=body(library)).status_code == 428
    assert connect(owner, library).status_code == 200
    stale = owner.put(PATH, headers={**csrf_for(owner), "If-Match": '"0"'}, json=body(library))
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "settings_conflict")
    assert owner.get(PATH).json()["storage"]["state"] == "ok"


@pytest.mark.parametrize(("changed", "switch", "status", "code"), [
    ({"access_key_id": "wrong"}, None, 400, "refused"), ({"bucket": "other-bucket"}, None, 400, "no_bucket"),
    ({}, "down", 503, "unreachable"), ({}, "full", 400, "full"),
    ({"address": "not an address"}, None, 400, "invalid"), ({"address": "https://a.example/path"}, None, 400, "invalid"),
    ({"address": "https://user:word@a.example"}, None, 400, "invalid"), ({"bucket": ""}, None, 400, "invalid"),
    ({"folder": "a/../b"}, None, 400, "invalid"), ({"secret_access_key": ""}, None, 400, "invalid"),
    ({"extra": "x"}, None, 400, "invalid"), ({"region": 5}, None, 400, "invalid")])
def test_a_storage_that_does_not_work_is_refused_and_nothing_is_kept(gateway, library, changed, switch, status, code):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    if switch:
        setattr(library, switch, True)
    refused = connect(owner, library, **changed)
    assert (refused.status_code, refused.json()["error"]["code"]) == (status, f"library_storage_{code}"), refused.text
    assert refused.json()["error"]["message"].endswith(".") and library.secret_key not in refused.text
    assert admin_store.get_operator_setting(library_storage.SETTING_KEY, path=gateway.path) is None


def test_the_keys_are_kept_out_of_the_log_before_they_are_sent_anywhere():
    library_storage.place_from({"address": "https://s3.example.com", "bucket": "music", "access_key_id": "an-access-key-of-the-owner",
                                "secret_access_key": "a-secret-key-of-the-owner"})
    line = log_scrub.scrub("the storage said: an-access-key-of-the-owner / a-secret-key-of-the-owner")
    assert "of-the-owner" not in line


def test_a_change_that_is_too_late_touches_nothing_on_the_storage(gateway, library):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    answer = owner.put(PATH, headers={**csrf_for(owner), "If-Match": '"stale"'}, json=body(library))
    assert answer.json()["error"]["code"] == "settings_conflict" and not library.requests


def test_a_place_that_was_marked_but_not_saved_can_be_connected_later(gateway, library, monkeypatch):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)

    def changed_meanwhile(*_args, **_kwargs):
        raise admin_store.SettingsConflictError("changed")

    with monkeypatch.context() as patch:
        patch.setattr(admin_store, "put_operator_setting_with_audit", changed_meanwhile)
        assert connect(owner, library).status_code == 409
    assert not library.objects
    assert connect(owner, library).status_code == 200


def test_a_place_whose_first_connection_broke_off_can_be_connected_later(gateway, library, monkeypatch):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    looks = []

    def breaks_off_after_the_id_was_written(store):
        looks.append(store)
        if len(looks) == 2:
            raise StoreError("unreachable")
        return library_files.library_id(store)

    with monkeypatch.context() as patch:
        patch.setattr(library_storage, "library_id", breaks_off_after_the_id_was_written)
        assert connect(owner, library).status_code == 503
    assert "library/library.json" in library.objects
    assert connect(owner, library).status_code == 200


def test_other_storage_with_the_same_id_must_hold_what_is_only_on_this_one(gateway, library):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    path = add(flac(), ".flac")
    connect(owner, library)
    copy_all()
    library.objects["moved/library.json"] = library.objects["library/library.json"]
    path.unlink()
    refused = connect(owner, library, folder="moved")
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "library_storage_files_there")
    for key, held in list(library.objects.items()):
        library.objects[key.replace("library/", "moved/", 1)] = held
    copied = next(key for key in library.objects if key.startswith("moved/files/"))
    library.damage(copied)
    assert connect(owner, library, folder="moved").status_code == 409
    library.damage(copied)      # the same bit again: whole
    assert connect(owner, library, folder="moved").status_code == 200
    assert library_files.read(path) == flac()


def test_changed_bytes_count_as_still_to_copy(gateway, library):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    path = add(flac(), ".flac")
    connect(owner, library)
    copy_all()
    path.write_bytes(flac(b"other sound"))
    assert owner.get(PATH).json()["storage"]["to_copy"]["files"] == 1


def test_the_place_of_another_azizam_is_refused(gateway, library):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    library.objects["library/library.json"] = json.dumps({"library_id": "of-another"}).encode()
    refused = connect(owner, library)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "library_storage_other_library")
    assert json.loads(library.objects["library/library.json"]) == {"library_id": "of-another"}


def test_disconnecting_removes_nothing_and_the_same_place_needs_no_second_copy(gateway, library):  # noqa: F811
    import proxy

    owner, *_ = owner_and_admin(gateway)
    path = add(flac(), ".flac")
    connect(owner, library)
    copy_all()
    held, revision = dict(library.objects), owner.get(PATH).json()["revision"]
    path_bytes = path.read_bytes()
    path.unlink()
    headers = {**csrf_for(owner), "If-Match": f'"{revision}"'}
    refused = owner.delete(PATH, headers=headers)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "library_storage_files_there")
    path.write_bytes(path_bytes)
    gone = owner.delete(PATH, headers=headers)
    assert gone.status_code == 200 and gone.json()["storage"] is None
    assert proxy.LIBRARY_FILES.connected is None and dict(library.objects) == held
    setting = admin_store.get_operator_setting(library_storage.SETTING_KEY, path=gateway.path)["value"]
    assert "secret_key_ref" not in setting
    assert connect(owner, library).json()["storage"]["copied"]["files"] == 1


def change(owner, **told):
    revision = owner.get(PATH).json()["revision"]
    return owner.patch(PATH, headers={**csrf_for(owner), "If-Match": f'"{revision}"'}, json=told)


def test_the_owner_says_how_much_stays_here(gateway, library, monkeypatch):  # noqa: F811
    import proxy

    owner, *_ = owner_and_admin(gateway)
    assert change(owner, keep_here_gb=1).json()["error"]["code"] == "library_storage_not_connected"
    assert connect(owner, library).json()["storage"]["keep_here_gb"] == library_storage.KEEP_HERE_GB
    path, secrets = add(flac(), ".flac"), gateway.rows("SELECT * FROM provider_secrets")
    for wrong in ({}, {"keep_here_gb": 0}, {"keep_here_gb": 1.5}, {"keep_here_gb": True}, {"keep_here_gb": 1, "bucket": "x"}):
        assert change(owner, **wrong).status_code == 400
    monkeypatch.setattr(library_storage, "GB", 1)       # so that one small song is too much
    monkeypatch.setattr(library_sync, "UNUSED_S", -60)
    assert change(owner, keep_here_gb=5).json()["storage"]["keep_here_gb"] == 5
    assert gateway.rows("SELECT * FROM provider_secrets") == secrets
    copy_all()
    shown = owner.get(PATH).json()
    assert not path.exists() and shown["storage"]["only_there"]["files"] == 1 and shown["here"]["files"] == 0
    assert connect(owner, library).json()["storage"]["keep_here_gb"] == 5       # new keys change nothing else

    headers = {**csrf_for(owner), "If-Match": f'"{owner.get(PATH).json()["revision"]}"'}
    assert owner.delete(PATH, headers=headers).json()["error"]["code"] == "library_storage_files_there"
    assert change(owner, keep_here_gb=None).json()["storage"]["keep_here_gb"] is None
    copy_all()
    headers["If-Match"] = f'"{owner.get(PATH).json()["revision"]}"'
    assert path.exists() and owner.delete(PATH, headers=headers).json()["storage"] is None
    assert proxy.LIBRARY_FILES.connected is None


@pytest.mark.parametrize("leaving", ["disconnect", "connect elsewhere"])
def test_no_file_goes_while_the_connection_changes(gateway, library, monkeypatch, leaving):  # noqa: F811
    """The copier read the copy back, and wants to free the file just after the change counted the files here."""
    import proxy

    owner, *_ = owner_and_admin(gateway)
    connect(owner, library)
    path, files = add(flac(), ".flac"), proxy.LIBRARY_FILES
    copy_all()
    copy, info, now, freed = files.stored(path.name), path.stat(), files.connected, []
    copier = threading.Thread(target=lambda: freed.append(files.free(now, copy, info, unused_since=float("inf"))))
    save = library_storage.LibraryStorage._save

    def late(*args, **kw):
        copier.start()
        copier.join(0.3)
        return save(*args, **kw)

    monkeypatch.setattr(library_storage.LibraryStorage, "_save", late)
    if leaving == "disconnect":
        headers = {**csrf_for(owner), "If-Match": f'"{owner.get(PATH).json()["revision"]}"'}
        assert owner.delete(PATH, headers=headers).status_code == 200
    else:
        assert connect(owner, library, folder="other").status_code == 200
    copier.join(10)
    assert freed == [False] and path.exists()


def test_trouble_is_told_in_a_sentence(gateway, library, monkeypatch):  # noqa: F811
    import proxy

    owner, *_ = owner_and_admin(gateway)
    connect(owner, library)
    for code, state in [("unreachable", "unreachable"), ("refused", "refused"), ("full", "full"), ("no_bucket", "wrong_place"),
                        ("wrong_place", "wrong_place"), ("other", "error")]:
        monkeypatch.setattr(proxy.LIBRARY_SYNC, "trouble", Trouble(code, 1_800_000_000.5))
        shown = owner.get(PATH).json()["storage"]
        assert (shown["state"], shown["since"]) == (state, 1_800_000_000) and shown["message"].endswith(".")


def test_a_start_with_the_storage_off_still_knows_what_is_there(gateway, library):  # noqa: F811
    import proxy

    owner, *_ = owner_and_admin(gateway)
    path = add(png(1), ".png")
    connect(owner, library)
    copy_all()
    path.unlink()
    library.down = True
    proxy.LIBRARY_FILES.connected = None
    before = len(library.requests)
    proxy.LIBRARY_STORAGE.open()
    assert len(library.requests) == before      # a start never waits for the storage
    assert library_files.kept(path)


def test_a_start_that_cannot_read_the_keys_still_knows_what_is_there(gateway, library, monkeypatch):  # noqa: F811
    import proxy

    owner, *_ = owner_and_admin(gateway)
    path = add(png(1), ".png")
    connect(owner, library)
    copy_all()
    path.unlink()

    def lost(_ref, _origin):
        raise KeyError("no such secret")

    monkeypatch.setattr(proxy.LIBRARY_STORAGE, "_secret_for", lost)
    proxy.LIBRARY_STORAGE.open()
    assert library_files.kept(path)
    with pytest.raises(library_files.FileAway):
        library_files.read(path)


# ---- a new computer

class New:
    """An installation with nothing on it but one account."""

    def __init__(self, root, admin_path):
        self.folder, self.admin_path = root / "new-media", admin_path
        self.copies = LibraryCopies(root / "new-jobs.db")
        self.files = LibraryFiles(lambda: self.folder, lambda: self.copies)
        self.sync = LibrarySync(self.files, lambda: root / "new-clean.db")
        self.storage = library_storage.LibraryStorage(
            self.files, self.sync, admin_path=lambda: self.admin_path, make_store=quick, secret_for=lambda *_: "unused")


def test_a_library_comes_back_on_an_empty_installation(gateway, library, tmp_path, monkeypatch):  # noqa: F811
    import proxy

    owner, owner_id, *_ = owner_and_admin(gateway)
    song, picture = add(flac(), ".flac"), add(png(1), ".png")
    known = {"asset_id": f"ast_{song.stem}", "owner_key_hashes": [f"user:{owner_id}"], "maker_person_ids": [owner_id]}
    (song.parent / f"{song.stem}.meta.json").write_text(json.dumps(known))
    (song.parent / f"{picture.stem}.meta.json").write_text(json.dumps({"owner_key_hashes": ["user:somebody-else"]}))
    connect(owner, library)
    copy_all()
    held = dict(library.objects)
    contents = {path.name: path.read_bytes() for path in (song, picture)}

    new = New(tmp_path, gateway.path)
    monkeypatch.setattr(new.storage, "_secret_for", lambda ref, origin: proxy.runtime_secrets.resolve(ref, origin=origin))
    email = next(user["email"] for user in admin_store.list_users(path=gateway.path) if user["id"] == owner_id)
    done = library_restore.restore(new.storage, body(library), admin_path=gateway.path, give_to=email, everything_here=True)
    assert done == library_restore.Restored(2, 2, 1, {}, 0)
    assert {name: (new.folder / name).read_bytes() for name in contents} == contents
    assert json.loads((new.folder / f"{song.stem}.meta.json").read_text()) == known
    given = json.loads((new.folder / f"{picture.stem}.meta.json").read_text())
    assert given["owner_key_hashes"] == [f"user:{owner_id}"] and given["maker_person_ids"] == [owner_id]
    assert dict(library.objects) == held        # a restore changes nothing there
    new.sync.run_once(new.files.connected)
    assert {key for key in library.objects if "/files/" in key} == {key for key in held if "/files/" in key}
    # Again: nothing is replaced.
    (new.folder / f"{picture.stem}.meta.json").write_text("{}")
    assert library_restore.restore(new.storage, body(library), admin_path=gateway.path).given == 0
    assert (new.folder / f"{picture.stem}.meta.json").read_text() == "{}"
    new.copies.close()


def test_a_restore_says_which_files_did_not_come_back(gateway, library, tmp_path):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    lost, good = add(flac(b"1"), ".flac"), add(flac(b"2"), ".flac")
    connect(owner, library)
    copy_all()
    import proxy

    library.lose("library/" + proxy.LIBRARY_FILES.stored(lost.name).key)
    new = New(tmp_path, gateway.path)
    new.storage._secret_for = lambda ref, origin: proxy.runtime_secrets.resolve(ref, origin=origin)
    done = library_restore.restore(new.storage, body(library), admin_path=gateway.path, everything_here=True)
    assert (done.listed, done.back, list(done.failed)) == (2, 1, [lost.name]) and (new.folder / good.name).exists()
    new.copies.close()


def test_a_new_computer_has_the_library_without_bringing_it_all(gateway, library, tmp_path):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    lost, good, late = add(flac(b"1"), ".flac"), add(flac(b"2"), ".flac"), add(flac(b"3"), ".flac")
    connect(owner, library)
    copy_all()
    import proxy

    library.lose("library/" + proxy.LIBRARY_FILES.stored(lost.name).key)
    new = New(tmp_path, gateway.path)
    done = restored(new, gateway, library, everything_here=False)
    assert (done.listed, done.back, list(done.failed)) == (3, 2, [lost.name]) and not (new.folder / good.name).exists()
    new.files.bring(good.name)
    assert (new.folder / good.name).read_bytes() == flac(b"2")
    new.sync.run_once(new.files.connected)      # the cleaner of this installation looks at the others
    assert (new.folder / late.name).exists()
    new.copies.close()


@pytest.mark.parametrize("reports", [True, False])
def test_a_restore_does_not_call_a_damaged_copy_restored(gateway, library, tmp_path, reports):  # noqa: F811
    """Its size is right, so only its bytes can tell: by the storage's own checksum, or by reading them."""
    library.checks_bytes = reports
    owner, *_ = owner_and_admin(gateway)
    song, good = add(flac(b"1"), ".flac"), add(flac(b"2"), ".flac")
    connect(owner, library)
    copy_all()
    import proxy

    other = tmp_path / "other"
    other.write_bytes(flac(b"~"))
    proxy.LIBRARY_FILES.connected.store.put(proxy.LIBRARY_FILES.stored(song.name).key, other, size=other.stat().st_size,
                                            sha256=hashlib.sha256(flac(b"~")).hexdigest())
    new = New(tmp_path, gateway.path)
    done = restored(new, gateway, library, everything_here=False)
    assert (done.listed, done.back, list(done.failed)) == (2, 1, [song.name]) and not (new.folder / good.name).exists()
    new.copies.close()


def restored(new, gateway, library, **more):  # noqa: F811
    import proxy

    new.storage._secret_for = lambda ref, origin: proxy.runtime_secrets.resolve(ref, origin=origin)
    return library_restore.restore(new.storage, body(library), admin_path=gateway.path, **{"everything_here": True, **more})


@pytest.mark.parametrize("found", ["nothing", "no list", "another list"])
def test_a_refused_restore_leaves_nothing_connected(gateway, library, tmp_path, found):  # noqa: F811
    owner_and_admin(gateway)
    if found != "nothing":
        library.objects["library/library.json"] = json.dumps({"library_id": "of-another"}).encode()
    if found == "another list":
        library.objects["library/manifest.json"] = b'{"version":1,"library_id":"yet-another","files":[]}'
    held, new = dict(library.objects), New(tmp_path, gateway.path)
    with pytest.raises(library_restore.RestoreRefused):
        restored(new, gateway, library)
    assert new.files.connected is None and dict(library.objects) == held
    assert admin_store.get_operator_setting(library_storage.SETTING_KEY, path=gateway.path) is None
    new.copies.close()


def test_a_second_restore_can_name_the_person(gateway, library, tmp_path):  # noqa: F811
    owner, owner_id, *_ = owner_and_admin(gateway)
    song = add(flac(), ".flac")
    record = f"{song.stem}.meta.json"
    (song.parent / record).write_text(json.dumps({"owner_key_hashes": ["user:somebody-else"]}))
    connect(owner, library)
    copy_all()
    new = New(tmp_path, gateway.path)
    assert restored(new, gateway, library).given == 0
    email = next(user["email"] for user in admin_store.list_users(path=gateway.path) if user["id"] == owner_id)
    assert restored(new, gateway, library, give_to=email).given == 1
    assert json.loads((new.folder / record).read_text())["maker_person_ids"] == [owner_id]
    new.copies.close()


@pytest.mark.parametrize("field", ["name", "key"])
def test_a_list_that_names_a_file_elsewhere_is_refused(gateway, library, tmp_path, field):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    add(flac(), ".flac")
    connect(owner, library)
    copy_all()
    listed = json.loads(library.objects["library/manifest.json"])
    listed["files"][0][field] = {"name": "/" * 57 + "outside.flac", "key": f"files/{'0' * 32}./../../other"}[field]
    library.objects["library/manifest.json"] = json.dumps(listed).encode()
    new = New(tmp_path, gateway.path)
    with pytest.raises(library_restore.RestoreRefused):
        restored(new, gateway, library)
    assert new.files.connected is None
    new.copies.close()


def test_a_damaged_record_here_does_not_stop_a_restore(gateway, library, tmp_path):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    song = add(flac(), ".flac")
    connect(owner, library)
    copy_all()
    new = New(tmp_path, gateway.path)
    new.folder.mkdir()
    record = new.folder / f"{song.stem}.meta.json"
    email = admin_store.list_users(path=gateway.path)[0]["email"]
    for damaged in ('{"owner_key_hashes": 5}', '{"owner_key_hashes": "x"}'):
        record.write_text(damaged)
        assert restored(new, gateway, library, give_to=email).back == 1 and record.read_text() == damaged
    new.copies.close()


def test_a_refused_restore_from_an_older_place_touches_nothing_of_the_present_one(gateway, library, tmp_path, monkeypatch):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    song = add(flac(), ".flac")
    connect(owner, library)
    copy_all()
    for key, data in list(library.objects.items()):     # an older replica of the same Library
        library.objects[key.replace("library/", "old/", 1)] = data
    song.write_bytes(flac(b"the newer version"))
    os.utime(song, (2_000_000_000, 2_000_000_000))
    copy_all()
    import proxy

    before, held = proxy.LIBRARY_FILES.stored(song.name), dict(library.objects)
    song.unlink()
    with pytest.raises(library_storage.StorageRefused) as refused:
        library_restore.restore(proxy.LIBRARY_STORAGE, body(library, folder="old"), admin_path=gateway.path)
    assert refused.value.code == "library_storage_files_there"
    copy_all()
    assert proxy.LIBRARY_FILES.stored(song.name) == before and dict(library.objects) == held
    assert library_files.read(song) == flac(b"the newer version")


def test_a_list_that_is_behind_undoes_nothing_when_the_folder_is_lost(gateway, library, monkeypatch):  # noqa: F811
    """The folder is lost, the databases are not, and the list is some minutes old."""
    import proxy

    owner, *_ = owner_and_admin(gateway)
    changed, deleted, same = add(flac(b"1"), ".flac"), add(flac(b"2"), ".flac"), add(flac(b"3"), ".flac")
    def record(path):
        return path.parent / f"{path.stem}.meta.json"
    for path in (changed, deleted, same):
        record(path).write_text(json.dumps({"owner_key_hashes": ["user:first"]}))
    connect(owner, library)
    copy_all()
    behind = library.objects["library/manifest.json"]
    changed.write_bytes(flac(b"the newer version"))
    os.utime(changed, (2_000_000_000, 2_000_000_000))
    copy_all()
    library.objects["library/manifest.json"] = behind
    proxy.LIBRARY_FILES.copies.retire_name(deleted.name)
    for path in (changed, deleted, same):
        path.unlink()
        record(path).unlink()
    monkeypatch.setattr(proxy.LIBRARY_SYNC, "_manifest", None)
    done = library_restore.restore(proxy.LIBRARY_STORAGE, body(library), admin_path=gateway.path, everything_here=True)
    assert list(done.failed) == [deleted.name] and changed.read_bytes() == flac(b"the newer version")
    copy_all()
    assert proxy.LIBRARY_FILES.stored(changed.name) and proxy.LIBRARY_FILES.stored(same.name)
    objects = [data for key, data in library.objects.items() if "/files/" in key]
    assert flac(b"the newer version") in objects and flac(b"3") in objects
    assert not record(changed).exists()        # the listed record is that of other bytes
    assert json.loads(record(same).read_text()) == {"owner_key_hashes": ["user:first"]}


def test_a_restore_that_breaks_off_at_any_point_loses_nothing_there(gateway, library, tmp_path, monkeypatch):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    song, other = add(flac(), ".flac"), add(flac(b"2"), ".flac")
    owners = {path.name: {"owner_key_hashes": [f"user:{path.stem[:8]}"]} for path in (song, other)}
    for name, record in owners.items():
        (song.parent / f"{name.partition('.')[0]}.meta.json").write_text(json.dumps(record))
    connect(owner, library)
    copy_all()
    held = {key: data for key, data in library.objects.items() if "/files/" in key}
    listed = json.loads(library.objects["library/manifest.json"])["files"]
    assert {row["name"]: row["sidecar"] for row in listed} == owners

    class Off(BaseException):
        pass

    def off(*_args, **_kwargs):
        raise Off

    points = [(library_restore, "_set_aside"), (LibraryCopies, "adopt"), (library_storage.LibraryStorage, "_save"),
              (library_storage.LibraryStorage, "open"), (library_restore, "_record"), (LibraryFiles, "bring")]
    for number, (where, name) in enumerate(points):
        new = New(tmp_path / str(number), gateway.path)
        new.folder.mkdir(parents=True)
        (new.folder / song.name).write_bytes(flac()[:-1] + b"~")
        with monkeypatch.context() as patch:
            patch.setattr(where, name, off)
            with pytest.raises(Off):
                restored(new, gateway, library)
        new.storage.open()      # the gateway starts instead of a second restore
        try:
            new.sync.run_once(new.files.connected)
        except StoreError as exc:
            assert exc.code == "restore_first" and not new.copies.library_ids(), name
        assert {key: data for key, data in library.objects.items() if "/files/" in key} == held, name
        assert not restored(new, gateway, library).failed and (new.folder / song.name).read_bytes() == flac(), name
        assert (new.folder / other.name).exists()
        for path, record in owners.items():
            assert json.loads((new.folder / f"{path.partition('.')[0]}.meta.json").read_text()) == record, name
        new.copies.close()


@pytest.mark.parametrize("other", [flac()[:-1] + b"~", b"cut off"], ids=["same length", "shorter"])
def test_a_restore_keeps_a_different_file_beside_and_the_copy_on_the_storage(gateway, library, tmp_path, other):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    song = add(flac(), ".flac")
    connect(owner, library)
    copy_all()
    copied, new = song.read_bytes(), New(tmp_path, gateway.path)
    new.folder.mkdir()
    (new.folder / song.name).write_bytes(other)
    done = restored(new, gateway, library)
    assert not done.failed and [(new.folder / name).read_bytes() for name in library_restore.set_aside_in(new.folder)] == [other]
    assert (new.folder / song.name).read_bytes() == copied
    new.sync.run_once(new.files.connected)
    assert [data for key, data in library.objects.items() if "/files/" in key] == [copied]
    assert not restored(new, gateway, library).failed and len(library_restore.set_aside_in(new.folder)) == 1
    new.copies.close()


def test_an_object_that_is_larger_than_listed_is_not_read_to_its_end(gateway, library, tmp_path):  # noqa: F811
    import proxy

    owner, *_ = owner_and_admin(gateway)
    song = add(flac(), ".flac")
    connect(owner, library)
    copy_all()
    library.objects["library/" + proxy.LIBRARY_FILES.stored(song.name).key] = flac() + bytes(50_000_000)
    song.unlink()
    with pytest.raises(library_files.FileAway) as away:
        library_files.read(song)
    assert away.value.code == "library_file_damaged" and not list(song.parent.glob("*.flac*"))


def listed(**changed):
    row = {"name": "a" * 64 + ".flac", "key": "files/" + "b" * 32 + ".flac", "sha256": "c" * 64, "size": 5, "modified_ns": 7,
           "sidecar": None, **changed}
    return json.dumps({"version": 1, "library_id": "L", "files": [row]})


def test_a_list_of_ours_is_read():
    rows, damaged = library_restore._listed(listed(), "L")
    assert rows[0]["size"] == 5 and not damaged


def test_a_damaged_entry_does_not_take_the_others_with_it():
    good, bad = (json.loads(listed(**changed))["files"][0] for changed in ({}, {"name": "d" * 64 + ".png", "key": 5}))
    text = json.dumps({"version": 1, "library_id": "L", "files": [bad, good, good, None]})
    assert library_restore._listed(text, "L") == ([good], 3)


@pytest.mark.parametrize("record", [{"owner_key_hashes": "user:x"}, {"maker_person_ids": [5]}, "x", 5])
def test_a_damaged_record_in_the_list_costs_only_the_record(record):
    rows, damaged = library_restore._listed(listed(sidecar=record), "L")
    assert damaged == 1 and [row["sidecar"] for row in rows] == [None]


@pytest.mark.parametrize("changed", [{"size": -5}, {"size": 6 * 1024 ** 4}, {"modified_ns": -1}, {"key": "files/../library.json"}])
def test_a_list_with_a_wrong_row_restores_nothing(changed):
    with pytest.raises(library_restore.RestoreRefused):
        library_restore._listed(listed(**changed), "L")


@pytest.mark.parametrize("manifest", [None, "{", '{"version":1,"library_id":"L","files":[{"name":"../../x"}]}',
                                      '{"version":2,"library_id":"L","files":[]}', '{"version":1,"library_id":"M","files":[]}'])
def test_a_list_that_is_not_ours_restores_nothing(manifest):
    with pytest.raises(library_restore.RestoreRefused):
        library_restore._listed(manifest, "L")
