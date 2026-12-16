"""Compatibility checks for optional metrics in Komari's latest-status payload."""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

from config import AgentConfig
from komari_client import normalize_latest_status
from ui import ProxyPage, node_telemetry_text


class NodeTelemetryTests(unittest.TestCase):
    def test_formats_uptime_seconds_without_guessing_from_other_fields(self):
        for seconds, expected in ((7, "运行 7 秒"), (65, "运行 1 分 5 秒"),
                                  (3701, "运行 1 小时 1 分"), (180000, "运行 2 天 2 小时")):
            with self.subTest(seconds=seconds):
                self.assertEqual(node_telemetry_text({"uptime": seconds}), expected)
        for invalid in (None, 0, -30, True, 27.5, "600", 2**63, [], float("nan")):
            with self.subTest(invalid=invalid):
                self.assertEqual(node_telemetry_text({"uptime": invalid}), "")

    def test_minimal_and_legacy_integer_gpu_payloads(self):
        self.assertEqual(node_telemetry_text({"online": True, "gpu": 50, "gpu_count": 1}), "")
        self.assertEqual(node_telemetry_text({"gpu_detailed_info": [{"temperature": 42}]}), "GPU 1 42°C")
        status = {"online": False, "uptime": 300, "gpu_detailed_info": [{"name": "A", "temperature": 55.25}]}
        self.assertEqual(node_telemetry_text(status), "最近上报：运行 5 分 · GPU 1 (A) 55.25°C")

    def test_missing_and_invalid_gpu_readings(self):
        for invalid in (None, {}, "", 20, []):
            with self.subTest(invalid=invalid):
                self.assertEqual(node_telemetry_text({"gpu_detailed_info": invalid}), "")
        devices = [None, "GPU", {"name": "has no sensor"}]
        devices += [{"temperature": t} for t in (0, -5, True, "42", float("nan"), float("inf"), 10**400)]
        self.assertEqual(node_telemetry_text({"gpu_detailed_info": devices}), "")
        devices += [{"name": 123, "temperature": 65.5}]
        self.assertEqual(node_telemetry_text({"gpu_detailed_info": devices}), "GPU 11 65.5°C")

    def test_many_gpus_keep_display_bounded_and_include_hottest_remaining_device(self):
        devices = [{"name": "A" * 800, "temperature": 31 + i / 2} for i in range(10)]
        devices += [{"name": "no sensor", "temperature": None}]
        text = node_telemetry_text({"gpu_detailed_info": devices})
        self.assertIn("A" * 24 + "…", text)
        self.assertIn("GPU 3", text)
        self.assertNotIn("GPU 4", text)
        self.assertTrue(text.endswith("另 7 张 GPU，最高 35.5°C"))
        self.assertLess(len(text), 150)


class ProxyPageMetricTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.config = AgentConfig()
        self.page = ProxyPage(self.config)
        self.page.set_client({"uuid": "node-1", "name": "<b>Server name</b>", "mem_total": 8192}, self.config)
        self.addCleanup(self.page.deleteLater)

    def test_updates_plain_text_from_actual_per_node_status_shape(self):
        status = normalize_latest_status({
            "node-1": {
                "client": "node-1", "online": True, "cpu": 12.5, "ram": 2048,
                "uptime": 3661,
                "gpu_detailed_info": [{"name": "<b>GPU</b>\n\u202e", "temperature": 55.25}],
            },
            "node-2": {"client": "node-2", "uptime": 77},
        })
        self.page.update_metrics(status)
        label = self.page.node_telemetry_label
        self.assertFalse(label.isHidden())
        self.assertEqual(label.text(), "运行 1 小时 1 分 · GPU 1 (<b>GPU</b>) 55.25°C")
        self.assertEqual(label.textFormat(), QtCore.Qt.TextFormat.PlainText)
        self.assertEqual(self.page.title.textFormat(), QtCore.Qt.TextFormat.PlainText)
        self.assertEqual(self.page.cpu_bar.value(), 12)
        self.assertEqual(self.page.cpu_bar.format(), "12.5%")
        self.assertEqual(self.page.ram_bar.value(), 25)

    def test_legacy_refresh_and_server_switch_clear_stale_telemetry(self):
        self.assertTrue(self.page.node_telemetry_label.isHidden())
        self.page.update_metrics({"node-1": {"online": True, "uptime": 33}})
        self.assertFalse(self.page.node_telemetry_label.isHidden())
        self.page.update_metrics({"node-1": {"online": True, "net_total_up": 1024, "net_total_down": 2048}})
        self.assertEqual(self.page.traffic_label.text(), "↑ 1.00 KB  ↓ 2.00 KB")
        self.assertIn("在线", self.page.detail_label.text())
        self.assertTrue(self.page.node_telemetry_label.isHidden())
        self.page.update_metrics({"node-1": {"online": True, "uptime": 33}})
        self.page.set_client({"uuid": "node-2"}, self.config)
        self.assertTrue(self.page.node_telemetry_label.isHidden())
        self.assertEqual(self.page.node_telemetry_label.text(), "")


if __name__ == "__main__":
    unittest.main()
