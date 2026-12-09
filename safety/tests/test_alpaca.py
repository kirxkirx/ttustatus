import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from safety import config, wu_poll
from safety.alpaca import create_app
from safety.dew import DewMonitor
from safety.eventlog import EventLog
from safety.monitor import RainPoller, SafetyMonitor


def _client(tmp_path, monkeypatch, sun=-10.0, humidity=40.0, *, with_dew=False):
    monkeypatch.setattr(config, "INPUTS_FILE", str(tmp_path / "i.json"))
    monkeypatch.setattr(config, "STATE_FILE", str(tmp_path / "s.json"))
    monkeypatch.setattr(config, "LATCH_FILE", str(tmp_path / "l.json"))
    monkeypatch.setattr(config, "EVENT_LOG", str(tmp_path / "e.log"))
    monkeypatch.setattr(config, "WU_API_KEY", "testkey")
    monkeypatch.setattr(wu_poll, "discover_stations", lambda a, b: [("S1", 1.0)])
    monkeypatch.setattr(wu_poll, "poll_stations", lambda s, max_age_min=None: {
        "live": 1, "total": 1, "raining": [], "max_rate": 0.0, "results": []})
    with open(config.INPUTS_FILE, "w", encoding="utf-8") as f:
        json.dump({"ts": time.time(), "sun_altitude_deg": sun,
                   "humidity_pct": humidity}, f)
    log = EventLog(config.EVENT_LOG)
    dew = DewMonitor(config) if with_dew else None
    mon = SafetyMonitor(config, log, RainPoller(config, log), dew=dew)
    app = create_app(mon, config)
    app.testing = True
    return app.test_client(), mon


def test_configured_devices_lists_safetymonitor(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    body = c.get("/management/v1/configureddevices").get_json()
    assert body["ErrorNumber"] == 0
    assert body["Value"][0]["DeviceType"] == "SafetyMonitor"
    assert body["Value"][0]["DeviceNumber"] == 0


def test_envelope_fields_and_client_txn(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    body = c.get("/api/v1/safetymonitor/0/name?ClientTransactionID=42").get_json()
    for key in ("ClientTransactionID", "ServerTransactionID",
                "ErrorNumber", "ErrorMessage", "Value"):
        assert key in body
    assert body["ClientTransactionID"] == 42


def test_issafe_requires_connected(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    body = c.get("/api/v1/safetymonitor/0/issafe").get_json()
    assert body["ErrorNumber"] == 0x407     # NotConnected


def test_connect_then_issafe_true(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch, sun=-10.0, humidity=40.0)
    assert c.put("/api/v1/safetymonitor/0/connected",
                 data={"Connected": "true"}).get_json()["ErrorNumber"] == 0
    body = c.get("/api/v1/safetymonitor/0/issafe").get_json()
    assert body["ErrorNumber"] == 0
    assert body["Value"] is True


def _put_connection(client, device, value, client_id=None, transaction=1):
    form = {"Connected": value, "ClientTransactionID": transaction}
    if client_id is not None:
        form["clientid"] = client_id
    body = client.put(f"/api/v1/safetymonitor/{device}/connected", data=form).get_json()
    assert body["ErrorNumber"] == 0, body
    assert body["ClientTransactionID"] == transaction


@pytest.mark.parametrize("device,other_device,safe", [(0, 1, True), (1, 0, False)])
@pytest.mark.parametrize("second_address,first_id,second_id", [
    pytest.param("192.0.2.1", 7, 8, id="shared-address"),
    pytest.param("192.0.2.2", 7, 7, id="shared-client-id"),
    pytest.param("192.0.2.2", None, None, id="no-client-id"),
])
def test_one_client_disconnects_while_another_keeps_observing(
        tmp_path, monkeypatch, device, other_device, safe, second_address, first_id, second_id):
    first, _ = _client(tmp_path, monkeypatch, with_dew=True)
    second = first.application.test_client()
    first.environ_base["REMOTE_ADDR"] = "192.0.2.1"
    second.environ_base["REMOTE_ADDR"] = second_address
    path = f"/api/v1/safetymonitor/{device}"

    _put_connection(second, other_device, "true", second_id)
    assert first.get(path + "/connected").get_json()["Value"] is False
    _put_connection(first, device, "true", first_id)
    _put_connection(second, device, "true", second_id)
    _put_connection(second, device, "false", second_id, transaction=2)
    _put_connection(second, device, "false", second_id, transaction=3)  # retry

    assert first.get(path + "/connected").get_json()["Value"] is True
    verdict = first.get(path + "/issafe").get_json()
    assert verdict["ErrorNumber"] == 0 and verdict["Value"] is safe
    state = first.get("/status").get_json()
    assert state["connected"] is True and state["dew"]["connected"] is True

    _put_connection(first, device, "true", first_id, transaction=2)  # retry
    _put_connection(first, device, "false", first_id, transaction=3)
    assert first.get(path + "/connected").get_json()["Value"] is False
    assert first.get(path + "/issafe").get_json()["ErrorNumber"] == 0x407
    assert second.get(f"/api/v1/safetymonitor/{other_device}/connected").get_json()["Value"] is True


def test_concurrent_disconnect_and_connect_keep_the_joining_client(tmp_path, monkeypatch):
    leaving, _ = _client(tmp_path, monkeypatch)
    joining = leaving.application.test_client()
    _put_connection(leaving, 0, "true", 1)
    ready = Barrier(2)

    def update(client, value, client_id):
        ready.wait(timeout=10)
        _put_connection(client, 0, value, client_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        leave = pool.submit(update, leaving, "false", 1)
        join = pool.submit(update, joining, "true", 2)
        leave.result()
        join.result()

    assert joining.get("/api/v1/safetymonitor/0/connected").get_json()["Value"] is True
    _put_connection(joining, 0, "false", 2)
    assert joining.get("/api/v1/safetymonitor/0/connected").get_json()["Value"] is False


@pytest.mark.parametrize("query_id,form_id", [("0007", 7), ("0", None), ("4294967295", 4294967295)])
def test_client_id_is_numeric_across_puts(tmp_path, monkeypatch, query_id, form_id):
    c, _ = _client(tmp_path, monkeypatch)
    path = "/api/v1/safetymonitor/0/connected"
    reply = c.put(path, query_string={"CLIENTID": query_id}, data={"Connected": "True"})
    assert reply.get_json()["ErrorNumber"] == 0
    _put_connection(c, 0, "false", form_id)
    assert c.get(path).get_json()["Value"] is False


@pytest.mark.parametrize("fields", [
    {"Connected": "typo", "ClientID": "7"},
    {"Connected": "false", "ClientID": "invalid"},
    {"Connected": "false", "ClientID": "-1"},
    {"Connected": "false", "ClientID": "4294967296"},
])
def test_invalid_connection_update_preserves_the_connection(tmp_path, monkeypatch, fields):
    c, _ = _client(tmp_path, monkeypatch)
    _put_connection(c, 0, "true", 7)
    path = "/api/v1/safetymonitor/0/connected"
    assert c.put(path, data=fields).get_json()["ErrorNumber"] == 0x401
    assert c.get(path).get_json()["Value"] is True


def test_issafe_false_when_sun_up(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch, sun=5.0, humidity=40.0)
    c.put("/api/v1/safetymonitor/0/connected", data={"Connected": "true"})
    assert c.get("/api/v1/safetymonitor/0/issafe").get_json()["Value"] is False


def test_interfaceversion_and_setup(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    assert c.get("/api/v1/safetymonitor/0/interfaceversion").get_json()["Value"] == 2
    r = c.get("/setup/v1/safetymonitor/0/setup")
    assert r.status_code == 200
    assert b"Safety" in r.data or b"SAFE" in r.data


def test_wrong_device_number(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    body = c.get("/api/v1/safetymonitor/1/issafe").get_json()
    assert body["ErrorNumber"] == 0x400     # NotImplemented / no such device


# --- hazards on /setup and through the Alpaca API -------------------------------------
class _Stub:
    def __init__(self, comp):
        self.comp = comp

    def component(self, now=None):
        if isinstance(self.comp, BaseException):
            raise self.comp
        return self.comp


def _hz(veto=(), at_site=(), nearby=(), available=True, enabled=True, error=None):
    veto, at_site, nearby = list(veto), list(at_site), list(nearby)
    return {"safe": not veto, "enabled": enabled, "available": available,
            "veto_events": ["Tornado Warning", "Dust Storm Warning", "High Wind Warning"],
            "veto": veto, "at_site": at_site, "nearby": nearby,
            "counts": {"at_site": len(at_site), "nearby": len(nearby)},
            "point_age_s": 12, "area_age_s": 70, "error": error,
            "source": "NWS api.weather.gov active alerts"}


_TOR_VETO = {"key": "KLUB.TO.W.0012", "event": "Tornado Warning",
             "headline": "Tornado Warning <script>alert(1)</script>",
             "sender": "NWS Lubbock TX", "end_ts": time.time() + 1800,
             "end_local": "18:45 CDT", "first_seen_ts": time.time() - 60, "source": "both"}


def _view(event, color, vetoes=False, threat=None, headline=None):
    return {"key": "k-" + event, "event": event, "kind": "warning", "severity": "Extreme",
            "urgency": "Immediate", "headline": headline or event + " for Lubbock",
            "nws_headline": None, "sender": "NWS Lubbock TX", "area_desc": "Lubbock, TX",
            "onset": None, "ends": None, "expires": None, "end_local": "18:45 CDT",
            "color": color, "threat": threat, "vetoes": vetoes, "geometry_source": "polygon",
            "description": "", "instruction": ""}


def _info(**kw):
    d = {"safe": True, "info_only": True, "enabled": True,
         "feeds": {"wfigs": {"ok": True, "error": None, "age_s": 120, "count": 1},
                   "hms_smoke": {"ok": False, "error": "HTTP Error 404", "age_s": None,
                                 "count": 0}},
         "smoke": {"text": "Light smoke over the site (17-23 UTC)"},
         "fires": [], "spc": {"category": "MRGL", "label": "Marginal risk", "mds": []},
         "lsr": [{"text": "HAIL 1.00 in · 12 E Snyder · 140 km"}]}
    d.update(kw)
    return d


def test_setup_shows_the_veto_and_escapes_everything(tmp_path, monkeypatch):
    c, mon = _client(tmp_path, monkeypatch)
    at_site = [_view("Tornado Warning", "#FF0000", vetoes=True, threat="TORNADO EMERGENCY",
                     headline=_TOR_VETO["headline"])]
    nearby = [_view("Flood Watch", 'red" onmouseover="x')]      # invalid colour
    mon.hazards = _Stub(_hz(veto=[_TOR_VETO], at_site=at_site, nearby=nearby))
    mon.hazard_feeds = _Stub(_info(lsr=[{"text": "<b>HAIL</b>"}]))
    page = c.get("/setup").get_data(as_text=True)
    assert "UNSAFE" in page
    assert "VETO — Tornado Warning over the site until 18:45 CDT" in page
    assert "NWS Tornado Warning in effect for the site until" in page   # the reason
    assert "TORNADO EMERGENCY" in page and "background:#FF0000" in page
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert "onmouseover" not in page                   # an invalid colour never reaches CSS
    assert "<b>HAIL</b>" not in page and "&lt;b&gt;HAIL&lt;/b&gt;" in page
    assert "NWS alerts at the site" in page and "NWS alerts nearby (on the map)" in page
    assert "information only" in page
    assert "Tornado Warning, Dust Storm Warning, High Wind Warning" in page


def test_issafe_false_while_a_warning_vetoes(tmp_path, monkeypatch):
    c, mon = _client(tmp_path, monkeypatch)
    c.put("/api/v1/safetymonitor/0/connected", data={"Connected": "true"})
    assert c.get("/api/v1/safetymonitor/0/issafe").get_json()["Value"] is True
    mon.hazards = _Stub(_hz(veto=[_TOR_VETO]))
    assert c.get("/api/v1/safetymonitor/0/issafe").get_json()["Value"] is False
    mon.hazards = _Stub(_hz())                              # warning gone (fresh data)
    assert c.get("/api/v1/safetymonitor/0/issafe").get_json()["Value"] is True


def test_issafe_ignores_hazard_information_even_when_it_raises(tmp_path, monkeypatch):
    c, mon = _client(tmp_path, monkeypatch)
    c.put("/api/v1/safetymonitor/0/connected", data={"Connected": "true"})
    for comp in (_info(safe=False, veto=[_TOR_VETO]), RuntimeError("feeds exploded"), None):
        mon.hazard_feeds = _Stub(comp)
        body = c.get("/api/v1/safetymonitor/0/issafe").get_json()
        assert body["ErrorNumber"] == 0 and body["Value"] is True, comp


def test_setup_hazard_rows_when_unavailable_or_disabled(tmp_path, monkeypatch):
    c, mon = _client(tmp_path, monkeypatch)
    page = c.get("/setup").get_data(as_text=True)          # no pollers at all
    assert "(veto: Tornado Warning, Dust Storm Warning)</td><td>disabled" in page
    mon.hazards = _Stub(_hz(available=False, error="HTTP Error 503: Service Unavailable"))
    mon.hazard_feeds = _Stub(RuntimeError("feeds exploded"))
    r = c.get("/setup")
    assert r.status_code == 200
    page = r.get_data(as_text=True)
    assert "unavailable / stale (not gating)" in page and "HTTP Error 503" in page
    assert "feeds exploded" in page
    assert '<span class="badge">SAFE</span>' in page       # unavailable != unsafe


def test_setup_survives_oddly_shaped_hazard_info(tmp_path, monkeypatch):
    c, mon = _client(tmp_path, monkeypatch)
    mon.hazards = _Stub(_hz(at_site=["not a dict", _view("Wind Advisory", "#D2B48C")]))
    mon.hazard_feeds = _Stub(_info(feeds={"wfigs": "?", 3: None},
                                   fires=[{"acres": 12, "flag": True}, "Yellow Lake"],
                                   spc=["MRGL"], lsr=[{}] * 9, smoke=["x"]))
    r = c.get("/setup")
    assert r.status_code == 200
    page = r.get_data(as_text=True)
    assert "Wind Advisory" in page and "background:#D2B48C" in page
    # nine reports without a displayable text are counted, never called "none"; the
    # feed status is unknown, so what is shown is labelled last-known
    assert "Yellow Lake" in page and "Storm reports: 9 item(s) without a displayable" in page
    assert "last known, no current data (status unknown)" in page
    odd = dict(_hz(nearby=[_view("Dust Advisory", "#BDB76B\n")]), counts=[1],
               veto_events="Tornado Warning")
    mon.hazards = _Stub(odd)
    mon.hazard_feeds = _Stub(_info(fires="many"))           # not a list: never "none"
    r = c.get("/setup")
    assert r.status_code == 200
    page = r.get_data(as_text=True)
    assert "(veto: Tornado Warning)" in page and "Dust Advisory" in page
    assert "Wildfires: no current data (status unknown)" in page
    assert "#BDB76B" not in page                    # not a strict #RRGGBB: no swatch


def test_status_json_carries_both_hazard_components(tmp_path, monkeypatch):
    c, mon = _client(tmp_path, monkeypatch)
    mon.hazards = _Stub(_hz(veto=[_TOR_VETO]))
    mon.hazard_feeds = _Stub(_info(odd={1, 2}))              # a set: not JSON by itself
    body = c.get("/status").get_json()
    assert body["is_safe"] is False
    assert body["components"]["hazards"]["veto"][0]["event"] == "Tornado Warning"
    assert body["components"]["hazard_info"]["info_only"] is True


def test_setup_page_links_to_the_source_code(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    page = c.get("/setup").get_data(as_text=True)
    assert ('<br>\nSource code: <a href="https://github.com/kirxkirx/ttustatus" rel="noopener">'
            'github.com/kirxkirx/ttustatus</a></p>\n</body></html>') in page
