"""Riwayat kiriman ke KLHK: hasil tiap paket (±30 bacaan) dilaporkan ke server
monitoring lewat event log, tanpa pernah mengganggu pengiriman datanya.

  sent     — diterima KLHK (langsung atau menyusul dari antrean)
  waiting  — belum diterima, disimpan di antrean
  rejected — ditolak KLHK berkali-kali, dipindah ke file rejected
  dropped  — dibuang dari antrean tanpa pernah diterima
"""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import api_client
from api_client import APIClient, klhk_record
from models import BackupData, DataBackupManager, decode_jwt_payload
from requests.exceptions import ConnectionError as NetError, Timeout

MM = "https://mm.example/api/post-data"
KLHK = "https://klhk.example/api/send-hourly"
REFUSED = -1   # datetime paket yang selalu ditolak KLHK


def _payload(first, last=None, uid="U2"):
    return {"uid": uid, "data": [{"datetime": first}, {"datetime": last or first + 120}]}


def _item(first, server_num=2, **kw):
    return BackupData(server_url=KLHK if server_num == 2 else MM, timestamp=first,
                      payload=_payload(first), server_num=server_num, **kw)


class FakeBuffer:
    def __init__(self, first=1000):
        self.first = first

    def get_payload(self, uid, include_power=False, device_id=None):
        return _payload(self.first, uid=uid)


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.client = APIClient.__new__(APIClient)   # lewati __init__: tanpa file/config asli
        self.client.secret_key_1, self.client.secret_key_2 = "k1", "k2"
        self.client.backup_manager = DataBackupManager(os.path.join(folder.name, "backup.json"))
        self.client.backup_manager.on_drop = self.client._on_backup_dropped
        self.client._accepted_at = {}
        self.client._write_log = lambda *a, **k: None
        self.client.check_internet_connection = lambda: True
        self.client._session = mock.Mock()
        self.client._session.post.side_effect = self._answer
        self.down = {}   # url -> exception atau (status, teks)
        patcher = mock.patch.multiple(api_client.config.server, server_url_1=MM, server_url_2=KLHK,
                                      uid_1="U1", uid_2="U2", klhk_enabled=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.records = []
        self.client.set_klhk_callback(self.records.append)

    def _answer(self, url, json=None, timeout=None):
        trouble = self.down.get(url)
        if isinstance(trouble, Exception):
            raise trouble
        if decode_jwt_payload(json["token"])["data"][0]["datetime"] == REFUSED:
            trouble = (400, "uid tidak dikenal")
        status, text = trouble or (200, '{"status":true,"desc":null}' if url == KLHK else '{"rows":2}')
        return mock.Mock(status_code=status, text=text, json=lambda: __import__("json").loads(text))

    def _results(self):
        return [(r["from"], r["result"], r["reason"]) for r in self.records]


class TestRecord(unittest.TestCase):
    def test_describes_the_period_and_never_the_measurements(self):
        payload = {"uid": "rahasia", "data": [{"datetime": 200, "pH": 7}, {"datetime": 80, "pH": 6}]}
        self.assertEqual(klhk_record(payload, "sent"),
                         {"from": 80, "to": 200, "rows": 2, "result": "sent", "reason": "", "info": ""})

    def test_a_night_without_power_is_not_part_of_the_package(self):
        times = [100, 220, 340, 30000, 30120]
        record = klhk_record({"data": [{"datetime": t} for t in times]}, "sent")
        self.assertEqual((record["from"], record["to"], record["rows"]), (100, 30120, 5))
        self.assertEqual(record["parts"], [[100, 340], [30000, 30120]])
        self.assertNotIn("parts", klhk_record(_payload(100), "sent"))

    def test_a_package_without_times_says_nothing(self):
        for payload in (None, {}, {"data": []}, {"data": [{"pH": 7}]}, {"data": "x"}):
            self.assertIsNone(klhk_record(payload, "sent"))


class TestFirstSend(Base):
    def test_accepted(self):
        self.assertEqual(self.client.send_all_data(FakeBuffer()), (True, True))
        self.assertEqual(self._results(), [(1000, "sent", "")])

    def test_already_there_counts_as_sent(self):
        self.down[KLHK] = (200, '{"status":false,"desc":"duplikasi data"}')
        self.client.send_all_data(FakeBuffer())
        self.assertEqual(self._results(), [(1000, "sent", "")])

    def test_waits_with_the_reason_it_failed(self):
        for trouble, reason in ((Timeout(), "timeout"), (NetError("putus"), "connection"),
                                ((503, "sibuk"), "server_error"), ((429, "pelan"), "server_error"),
                                ((400, "ditolak"), "refused")):
            with self.subTest(reason=reason):
                self.records.clear()
                self.down[KLHK] = trouble
                self.assertEqual(self.client.send_all_data(FakeBuffer()), (True, False))
                self.assertEqual(self._results()[-1], (1000, "waiting", reason))
        self.assertEqual(self.records[-1]["info"], "HTTP 400 | ditolak")

    def test_trouble_at_mm_is_not_blamed_on_klhk(self):
        self.down[MM] = Timeout()
        self.assertEqual(self.client.send_all_data(FakeBuffer()), (False, True))
        self.assertEqual(self._results(), [(1000, "sent", "")])

    def test_offline(self):
        self.client.check_internet_connection = lambda: False
        self.client.send_all_data(FakeBuffer())
        self.assertEqual(self._results(), [(1000, "waiting", "no_internet")])

    def test_no_key_yet_does_not_repeat_mm_trouble(self):
        self.client.secret_key_2 = ""
        self.down[MM] = Timeout()
        self.client.send_all_data(FakeBuffer())
        self.assertEqual(self._results(), [(1000, "waiting", "no_key")])
        self.assertEqual(self.records[0]["info"], "")

    def test_switched_off_reports_nothing(self):
        with mock.patch.object(api_client.config.server, "klhk_enabled", False):
            self.client.send_all_data(FakeBuffer())
        self.assertEqual(self.records, [])


class TestQueue(Base):
    def _queue(self, *items):
        for item in items:
            self.client.backup_manager.add(item)

    def test_a_late_package_is_reported_when_it_arrives(self):
        self._queue(_item(10), _item(20), _item(30, server_num=1))
        self.client.retry_backup()
        self.assertEqual(self._results(), [(10, "sent", ""), (20, "sent", "")])

    def test_a_retry_that_fails_again_stays_quiet(self):
        self.down[KLHK] = Timeout()
        self._queue(_item(10, reason="no_internet"))
        for _ in range(3):
            self.client.retry_backup()
        self.assertEqual(self.records, [])

    def test_a_first_refusal_is_told_once(self):
        # Menunggu karena internet, lalu KLHK ternyata menolaknya: alasannya berubah
        self._queue(_item(REFUSED, reason="no_internet"))
        for _ in range(3):
            self.client.retry_backup()
        self.assertEqual(self._results(), [(REFUSED, "waiting", "refused")])
        reloaded = DataBackupManager(self.client.backup_manager.backup_file)
        self.assertEqual(reloaded.get_all()[0].reason, "refused")   # bertahan setelah restart

    def test_refused_for_good(self):
        self.client._accepted_at[KLHK] = time.time()
        self._queue(_item(REFUSED, reason="refused", rejects=APIClient.MAX_REJECTS - 1))
        self.client.retry_backup()
        self.assertEqual(self._results(), [(REFUSED, "rejected", "refused")])
        self.assertEqual(self.records[0]["info"], "HTTP 400 | uid tidak dikenal")

    def test_what_leaves_the_queue_unsent_is_dropped(self):
        manager = self.client.backup_manager
        with mock.patch.object(DataBackupManager, "MAX_ITEMS", 2):
            self._queue(_item(10), _item(20), _item(30))
        self.assertEqual(self._results(), [(10, "dropped", "queue_full")])
        manager.purge_foreign_uids({"BARU"})
        self.assertEqual(self._results()[1:], [(20, "dropped", "uid_changed"), (30, "dropped", "uid_changed")])
        self.records.clear()
        self._queue(_item(40), _item(50, server_num=1))
        with mock.patch.object(api_client.config.server, "klhk_enabled", False):
            self.client.retry_backup()
        self.assertEqual(self._results(), [(40, "dropped", "klhk_off")])

    def test_the_reason_is_kept_in_the_queue_file(self):
        self.down[KLHK] = Timeout()
        self.client.send_all_data(FakeBuffer())
        self.assertEqual(self.client.backup_manager.get_all()[0].reason, "timeout")
        old = {"server_url": KLHK, "timestamp": 1}   # file dari versi sebelumnya
        self.assertEqual(BackupData.from_dict(old).reason, "")


class TestIsolation(Base):
    def test_a_broken_history_never_stops_the_data(self):
        def boom(record):
            raise RuntimeError("event log rusak")
        self.client.set_klhk_callback(boom)
        self.assertEqual(self.client.send_all_data(FakeBuffer()), (True, True))

    def test_results_from_before_the_event_log_are_handed_over(self):
        # purge di __init__ terjadi sebelum worker punya event log
        self.client._on_klhk = None
        self.client.send_all_data(FakeBuffer(1000))
        late = []
        self.client.set_klhk_callback(late.append)
        self.client.send_all_data(FakeBuffer(2000))
        self.assertEqual([r["from"] for r in late], [1000, 2000])

    def test_without_an_event_log_the_waiting_list_stays_small(self):
        self.client._on_klhk = None
        for i in range(APIClient.KLHK_EARLY_MAX + 5):
            self.client._report_klhk(_payload(i + 1), "sent")
        self.assertEqual(len(self.client._klhk_early), APIClient.KLHK_EARLY_MAX)


class TestWorker(unittest.TestCase):
    def test_writes_an_event_the_server_can_read(self):
        from main import AQMSWorker
        worker = AQMSWorker.__new__(AQMSWorker)
        worker._event_log = mock.Mock()
        worker._log_klhk(klhk_record(_payload(100), "sent"))
        worker._log_klhk(klhk_record(_payload(100), "waiting", "timeout"))
        (first, second) = worker._event_log.append.call_args_list
        self.assertEqual(first.args, ("klhk_send",))
        self.assertEqual(first.kwargs["severity"], "info")
        self.assertEqual(second.kwargs["severity"], "warning")
        self.assertEqual(json.loads(second.kwargs["detail"]),
                         {"from": 100, "to": 220, "rows": 2, "result": "waiting", "reason": "timeout", "info": ""})
        worker._event_log = None
        worker._log_klhk(klhk_record(_payload(100), "sent"))   # tanpa event log: diam

    def test_heartbeat_says_whether_klhk_is_on(self):
        from telemetry import build_status
        self.assertIs(build_status({"klhk_enabled": False})["klhk_enabled"], False)


if __name__ == "__main__":
    unittest.main()
