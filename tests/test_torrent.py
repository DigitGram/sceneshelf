"""Torrent clients against fake servers: find a folder's torrent, move it, test the connection."""

import json
import xmlrpc.client

import httpx

from sceneshelf.integrations import torrent
from sceneshelf.settings import Settings


def fake(client, handler):
    client._http = httpx.Client(transport=httpx.MockTransport(handler), auth=getattr(client._http, "auth", None))
    return client


def test_deluge_finds_and_moves_a_torrent():
    calls = []
    state = {"connected": False}

    def handler(request):
        body = json.loads(request.content)
        method, params = body["method"], body["params"]
        calls.append((method, params))
        if method == "web.connect":
            state["connected"] = True
        result = {
            "auth.login": params == ["secret"],
            "web.connected": state["connected"],
            "web.get_hosts": [["host1", "127.0.0.1", 58846, "localclient"]],
            "web.connect": None,
            "core.get_torrents_status": {"abc": {"name": "Artist-Album-WEB-2026-GRP", "save_path": "/data/inbox",
                                                 "progress": 100.0}},
            "core.move_storage": None,
            "daemon.info": "2.1.1",
        }[method]
        return httpx.Response(200, json={"result": result, "error": None, "id": body["id"]})

    client = fake(torrent.Deluge("http://deluge:8112", "secret"), handler)
    assert client.url == "http://deluge:8112/json"
    found = client.find("/data/inbox/Artist-Album-WEB-2026-GRP")
    assert found.id == "abc" and found.progress == 1.0
    assert client.find("/data/inbox/Other-Album-WEB-2026-GRP") is None
    client.move(found, "/data/music/Pop/2026/12")
    assert ("core.move_storage", [["abc"], "/data/music/Pop/2026/12"]) in calls
    assert ("web.connect", ["host1"]) in calls  # the web interface was not connected to its daemon yet
    assert client.test() == "Deluge 2.1.1"


def test_deluge_wrong_password():
    def handler(request):
        body = json.loads(request.content)
        return httpx.Response(200, json={"result": False, "error": None, "id": body["id"]})

    client = fake(torrent.Deluge("http://deluge:8112/json", "wrong"), handler)
    try:
        client.test()
    except PermissionError as exc:
        assert "password" in str(exc)
    else:
        raise AssertionError("a wrong password must fail")


def rtorrent_server(fail_mv=False):
    calls = []
    rows = [["AAA", "Artist-Album-WEB-2026-GRP", "/data/inbox/Artist-Album-WEB-2026-GRP", 1, 500, 1000],
            ["BBB", "single.flac", "/data/inbox", 0, 10, 10]]

    def handler(request):
        params, method = xmlrpc.client.loads(request.content)
        calls.append((method, params))
        if method == "execute.throw" and fail_mv:
            body = xmlrpc.client.dumps(xmlrpc.client.Fault(-503, "mv: cannot move"), methodresponse=True)
            return httpx.Response(200, content=body.encode())
        result = {"d.multicall2": rows, "system.client_version": "0.9.8"}.get(method, 0)
        return httpx.Response(200, content=xmlrpc.client.dumps((result,), methodresponse=True).encode())

    return handler, calls


def test_rtorrent_finds_and_moves_a_folder():
    handler, calls = rtorrent_server()
    client = fake(torrent.RTorrent("http://rutorrent:8080", "user", "pw"), handler)
    assert client.url == "http://rutorrent:8080/RPC2"
    found = client.find("/data/inbox/Artist-Album-WEB-2026-GRP")
    assert (found.id, found.save_path, found.progress) == ("AAA", "/data/inbox", 0.5)
    assert client.find("/data/inbox/single.flac").id == "BBB"
    client.move(found, "/data/music/Pop/2026/12")
    steps = [(m, p) for m, p in calls if m != "d.multicall2"]
    assert steps == [
        ("d.stop", ("AAA",)), ("d.close", ("AAA",)),
        ("execute.throw", ("", "mv", "-n", "--", "/data/inbox/Artist-Album-WEB-2026-GRP",
                           "/data/music/Pop/2026/12/Artist-Album-WEB-2026-GRP")),
        ("d.directory_base.set", ("AAA", "/data/music/Pop/2026/12/Artist-Album-WEB-2026-GRP")),
        ("d.start", ("AAA",)),
    ]
    assert client.test() == "rTorrent 0.9.8"


def test_rtorrent_keeps_seeding_when_the_move_fails():
    handler, calls = rtorrent_server(fail_mv=True)
    client = fake(torrent.RTorrent("http://rutorrent:8080/RPC2"), handler)
    found = client.find("/data/inbox/Artist-Album-WEB-2026-GRP")
    try:
        client.move(found, "/data/music")
    except RuntimeError as exc:
        assert "cannot move" in str(exc)
    else:
        raise AssertionError("a failed mv must raise")
    methods = [m for m, _ in calls if m != "d.multicall2"]
    assert methods == ["d.stop", "d.close", "execute.throw", "d.start"]  # started again where it was


def test_make_client_picks_the_chosen_one():
    s = Settings(torrent_client="deluge", deluge_url="http://deluge:8112", deluge_password="x")
    assert isinstance(torrent.make_client(s), torrent.Deluge)
    s = Settings(torrent_client="rtorrent", rtorrent_url="http://rutorrent/RPC2")
    assert isinstance(torrent.make_client(s), torrent.RTorrent)
    assert torrent.make_client(Settings(torrent_client="rtorrent")) is None  # no address yet
