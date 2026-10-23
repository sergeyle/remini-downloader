"""Review server: token-protected writes, read-only lookups confined to known files."""

import json
import threading
import urllib.error
import urllib.request

import pytest

np = pytest.importorskip("numpy")

from test_faces import person, seed_faces  # noqa: E402

from remini_dl import faces, review  # noqa: E402
from remini_dl.config import Config  # noqa: E402
from remini_dl.store import Store  # noqa: E402


@pytest.fixture
def server(tmp_path):
    cfg = Config(out_dir=tmp_path / "out", state_dir=tmp_path / "state")
    Store(cfg.db_path).close()
    rng = np.random.default_rng(5)
    seed_faces(cfg, person(rng, rng.normal(size=32), 6), [0] * 6)
    faces.label(cfg, "Ann", faces=[1, 2, 3])
    faces.match(cfg, faces.MatchParams())
    srv = review.serve(cfg, faces.MatchParams(), 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield cfg, base, srv
    srv.shutdown()
    srv.server_close()


def call(url, data=None, token=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None)
    if token:
        req.add_header("X-Review-Token", token)
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.read()


def page_token(base):
    html = call(base + "/")[1].decode()
    return html.split('const TOKEN = "')[1].split('"')[0]


def labels(cfg):
    db = faces._connect_uri(cfg)
    out = dict(db.execute("SELECT face_id, person FROM labels").fetchall())
    db.close()
    return out


def test_state_lists_unlabeled_faces(server):
    cfg, base, _ = server
    state = json.loads(call(base + "/api/state")[1])
    assert state["kids"] == ["Ann"]
    shown = {i["id"] for i in state["lists"]["Ann"]["new"] + state["lists"]["Ann"]["near"]}
    assert shown and not shown & {1, 2, 3}  # labeled faces are not up for review


def test_writes_need_the_page_token(server):
    cfg, base, _ = server
    with pytest.raises(urllib.error.HTTPError) as e:
        call(base + "/api/label", {"faces": [4], "name": "-"})
    assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError):
        call(base + "/api/label", {"faces": [4], "name": "-"}, token="guess")
    assert 4 not in labels(cfg)


def test_label_unlabel_and_rematch(server):
    cfg, base, _ = server
    token = page_token(base)
    call(base + "/api/label", {"faces": [4, 5], "name": "-"}, token)
    assert labels(cfg)[4] == "-" and labels(cfg)[5] == "-"
    call(base + "/api/label", {"faces": [5], "name": None}, token)
    assert 5 not in labels(cfg)
    summary = json.loads(call(base + "/api/rematch", {}, token)[1])
    assert summary["labeled"]["-"] == 1


def test_photo_only_serves_downloaded_media(server):
    cfg, base, _ = server
    for path in ("/photo/..%2F..%2Fetc%2Fpasswd", "/photo/unknown", "/crop/999"):
        with pytest.raises(urllib.error.HTTPError) as e:
            call(base + path)
        assert e.value.code == 404


def test_assign_undo_and_status_endpoints(server):
    cfg, base, _ = server
    token = page_token(base)
    status = json.loads(call(base + "/api/status")[1])
    assert status["cluster_run"] == "r1" and status["faces"] == 6
    clusters = json.loads(call(base + "/api/clusters")[1])
    assert [c["id"] for c in clusters["clusters"]] == [0]
    call(base + "/api/assign", {"cluster": 0, "name": "Ann"}, token)
    assert sum(v == "Ann" for v in labels(cfg).values()) == 6
    call(base + "/api/assign", {"cluster": 0, "name": None}, token)  # unassign keeps manual 1-3
    assert set(labels(cfg)) == {1, 2, 3}
    reverted = json.loads(call(base + "/api/undo", {}, token)[1])["reverted"]
    assert reverted["summary"] == "cluster 0 unassigned"
    history = json.loads(call(base + "/api/history")[1])
    assert history[0]["reverted"] and not history[1]["reverted"]
