"""联动交验台的判定测试：每条现场约定都要有可执行的证据。"""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from evacuation import (Bench, load_areas, load_messages, load_site,
                        approval_view, drill_view)


SITE = "fixtures/site.json"


def envelope(cursor, device, event, payload):
    return {"cursor": cursor, "device": device, "event": event, "payload": payload}


def bench(messages, areas=None):
    site = load_site(SITE)
    return Bench(site, messages, load_areas(areas, site))


def fixture_bench():
    site = load_site(SITE)
    return Bench(site, load_messages("fixtures/shift.ndjson"), load_areas(None, site))


class FixtureSemanticsTests(unittest.TestCase):
    """fixtures/shift.ndjson 已编码的现场情形。"""

    @classmethod
    def setUpClass(cls):
        cls.b = fixture_bench()

    def test_ack_is_not_position(self):
        review = self.b.drill_review()["F1"]
        self.assertTrue(review["acknowledged"])
        self.assertFalse(review["group_fully_at_position"])
        self.assertIn("半开", review["note"])

    def test_half_position_keeps_possible_unreachable(self):
        walk = next(w for w in self.b.walks if w.cursor == 15)
        self.assertEqual(walk.status, "rejected")
        # 该组合发生在 B1，而它标称 B0：不能用于当前证明。
        self.assertIn("B0", walk.note)
        half = next(p for p in self.b.positions if p.cursor == 6)
        self.assertEqual((half.door, half.position), ("D1", "half"))

    def test_port_reuse_requires_channel_and_action(self):
        # 游标 19 只有设备编号、实体节点对不上；游标 20 同工况实走经过 D1 补证。
        item = next(p for p in self.b.positions if p.cursor == 19)
        self.assertFalse(item.pending, "同工况实走复核后应可采信")
        self.assertIn("实走复核", item.note)
        # 游标 13 是旧启动轮次的晚到消息，不能覆盖现状。
        stale = next(p for p in self.b.positions if p.cursor == 13)
        self.assertTrue(stale.stale)

    def test_cannot_stitch_across_barrier_states(self):
        # B0 的步行和 B3 的轮椅各自成立，但不能拼成同一工况的完整证明。
        status = self.b.room_status("east", ["wheel", "walk"], "B0")
        self.assertEqual(status["modes"]["wheel"]["status"], "missing")

    def test_sensor_offline_blocks_recovery(self):
        restored = self.b.restoration("F1")
        self.assertEqual(restored["sensor_offline"], ["P1"])
        self.assertIn("试验位置", restored["caution"])
        # D1 在断开后另有设备编号到位，但恢复仍以房间实走为准。
        self.assertEqual(restored["rooms_recovered"], ["east"])
        self.assertEqual(restored["rooms_awaiting"], [])

    def test_barrier_epochs_are_contiguous(self):
        self.assertEqual(self.b.epoch_labels(), ["B0", "B1", "B2"])
        self.assertEqual(self.b.closed_barriers("B1"), ["p5"])
        self.assertEqual(self.b.closed_barriers("B2"), [])

    def test_group_action_can_cut_wheel_route(self):
        # east 在 B2 步行/轮椅都实测通过；但 G1 动作后轮椅路线（p1 经 D1）消失。
        status = self.b.room_status("east", ["wheel", "walk"], "B2")
        self.assertEqual(status["modes"]["wheel"]["status"], "usable")
        self.assertIn("G1", status["groups_that_cut_route"])
        self.assertEqual(status["status"], "limited")

    def test_wheel_limitation_is_separate(self):
        status = self.b.room_status("east", ["wheel", "walk"], "B2")
        self.assertIn("wheel", status["limitation"])
        self.assertIn("步行结果不能替代", status["limitation"]["wheel"])


class SyntheticTests(unittest.TestCase):
    """补充现场情形：用最小记录验证边界。"""

    def base(self):
        return [
            envelope(1, "panel", "installed", {"device": "D1", "node": "P1", "boot": 1, "port": 4}),
            envelope(2, "panel", "installed", {"device": "D3", "node": "P1", "boot": 1, "port": 5}),
            envelope(3, "panel", "installed", {"device": "D2", "node": "P2", "boot": 1, "port": 4}),
            envelope(4, "panel", "installed", {"device": "D4", "node": "P2", "boot": 1, "port": 5}),
            envelope(5, "panel", "installed", {"device": "D5", "node": "P3", "boot": 1, "port": 4}),
            envelope(6, "panel", "installed", {"device": "D6", "node": "P3", "boot": 1, "port": 5}),
        ]

    def test_ack_alone_never_opens(self):
        messages = self.base() + [
            envelope(7, "reviewer", "request", {"drill": "F1", "group": "G1", "trigger": "central"}),
            envelope(8, "panel", "actuate_ack", {"drill": "F1", "group": "G1"}),
        ]
        b = bench(messages)
        review = b.drill_review()["F1"]
        self.assertTrue(review["ack_is_not_position"])
        self.assertFalse(review["group_fully_at_position"])
        self.assertEqual(review["action_verified_rooms"], [])

    def test_full_group_position_and_walk_confirms(self):
        messages = self.base() + [
            envelope(7, "reviewer", "request", {"drill": "F1", "group": "G1", "trigger": "central"}),
            envelope(8, "panel", "actuate_ack", {"drill": "F1", "group": "G1"}),
            envelope(9, "panel", "position", {"drill": "F1", "node": "P1", "boot": 1, "port": 4, "position": "open"}),
            envelope(10, "panel", "position", {"drill": "F1", "node": "P1", "boot": 1, "port": 5, "position": "open"}),
            envelope(11, "site", "walk", {"drill": "F1", "path": ["p2", "p6"], "mode": "walk",
                                          "direction": "out", "condition": "B0"}),
        ]
        b = bench(messages)
        review = b.drill_review()["F1"]
        self.assertTrue(review["group_fully_at_position"])
        self.assertEqual(review["action_verified_rooms"], ["east"])

    def test_local_and_central_triggers_are_distinct(self):
        messages = self.base() + [
            envelope(7, "reviewer", "request", {"drill": "F1", "group": "G1", "trigger": "local"}),
            envelope(8, "reviewer", "request", {"drill": "F2", "group": "G2", "trigger": "central"}),
        ]
        b = bench(messages)
        self.assertEqual(b.drills["F1"]["trigger"], "local")
        self.assertEqual(b.drills["F2"]["trigger"], "central")

    def test_reused_port_across_boots_needs_device_id(self):
        messages = [
            envelope(1, "panel", "installed", {"device": "D1", "node": "P1", "boot": 1, "port": 4}),
            envelope(2, "panel", "offline", {"node": "P1", "boot": 1}),
            envelope(3, "panel", "online", {"node": "P1", "boot": 2}),
            envelope(4, "panel", "installed", {"device": "D3", "node": "P1", "boot": 2, "port": 4}),
            envelope(5, "panel", "position", {"node": "P1", "boot": 2, "port": 4, "position": "open"}),
            envelope(6, "panel", "position", {"node": "P1", "boot": 2, "port": 4, "device": "D1", "position": "open"}),
        ]
        b = bench(messages)
        # 新启动轮次下端号已属于 D3：裸端号回执归 D3。
        bare = next(p for p in b.positions if p.cursor == 5)
        self.assertEqual(bare.door, "D3")
        # 同一端号又声称是 D1：与当前指向不符，不归属。
        mismatched = next(p for p in b.positions if p.cursor == 6)
        self.assertIsNone(mismatched.door)
        self.assertIn("不符", mismatched.note)

    def test_unknown_port_without_install_is_unattributed(self):
        b = bench(self.base() + [
            envelope(7, "panel", "position", {"node": "P9", "boot": 1, "port": 1, "position": "open"}),
        ])
        self.assertIsNone(b.positions[0].door)
        self.assertIn("无实体安装", b.positions[0].note)

    def test_half_position_limits_wheel(self):
        messages = self.base() + [
            envelope(7, "reviewer", "request", {"drill": "F1", "group": "G1", "trigger": "central"}),
            envelope(8, "panel", "position", {"drill": "F1", "node": "P1", "boot": 1, "port": 4, "position": "half"}),
            envelope(9, "panel", "position", {"drill": "F1", "node": "P1", "boot": 1, "port": 5, "position": "open"}),
            envelope(10, "site", "walk", {"drill": "F1", "path": ["p1", "p5"], "mode": "wheel",
                                          "direction": "out", "condition": "B0"}),
        ]
        b = bench(messages)
        walk = next(w for w in b.walks if w.mode == "wheel")
        self.assertEqual(walk.status, "limited")
        self.assertFalse(walk.usable)
        self.assertIn("可能不可达", walk.note)

    def test_inbound_walk_does_not_prove_egress(self):
        messages = self.base() + [
            envelope(7, "site", "walk", {"drill": "F1", "path": ["p2", "p6"], "mode": "walk",
                                         "direction": "in", "condition": "B0"}),
        ]
        b = bench(messages)
        self.assertEqual(b.walks[0].status, "not_egress")
        status = b.room_status("east", ["walk"], "B0")
        self.assertEqual(status["status"], "held")

    def test_barrier_change_requires_new_evidence(self):
        messages = self.base() + [
            envelope(7, "site", "walk", {"drill": "F1", "path": ["p1", "p5"], "mode": "walk",
                                         "direction": "out", "condition": "B0"}),
            envelope(8, "site", "barrier", {"path": "p5", "state": "closed",
                                            "condition": "B1", "time": 30}),
        ]
        b = bench(messages)
        self.assertEqual(b.epoch_at(7), "B0")
        self.assertEqual(b.current_epoch(), "B1")
        # 同一房间当前工况没有实测，不能沿用 B0 的证明。
        self.assertEqual(b.room_status("east", ["walk"], "B1")["status"], "held")

    def test_revalidation_marks_unsupported_commitment(self):
        messages = self.base() + [
            envelope(7, "venue", "occupied", {"room": "east", "modes": ["walk"], "use": "class"}),
            envelope(8, "site", "walk", {"drill": "F1", "path": ["p1", "p5"], "mode": "walk",
                                         "direction": "out", "condition": "B0"}),
            envelope(9, "site", "barrier", {"path": "p1", "state": "closed",
                                            "condition": "B1", "time": 30}),
        ]
        b = bench(messages)
        row = next(item for item in b.revalidate() if item["room"] == "east")
        self.assertFalse(row["still_supported"])
        self.assertIn(row["action"], ("换路线", "撤回或等核查"))

    def test_alternate_route_must_be_measured(self):
        # 只在同一工况实测过的另一条路才算替代；没有实测就不凭“门看着开着”。
        messages = self.base() + [
            envelope(7, "site", "walk", {"drill": "F1", "path": ["p2", "p6"], "mode": "walk",
                                         "direction": "out", "condition": "B0"}),
        ]
        b = bench(messages)
        self.assertIsNone(b._alternate_route("east", "walk", "B0", b.walks))

    def test_plan_respects_closed_barrier_and_shared_egress(self):
        messages = self.base() + [
            envelope(7, "venue", "occupied", {"room": "east", "modes": ["walk"], "use": "class"}),
            envelope(8, "site", "walk", {"drill": "F1", "path": ["p2", "p6"], "mode": "walk",
                                         "direction": "out", "condition": "B0"}),
        ]
        b = bench(messages)
        plan = b.plan()
        for proposal in plan["proposals"]:
            self.assertNotIn("p2", proposal["route_avoiding_group"],
                             "不得把已占用的 east 退路拼进新证明")
        hall = [p for p in plan["proposals"] if p["room"] == "hall"]
        self.assertTrue(hall and hall[0]["shares_egress_with_open_area"])

    def test_areas_group_rooms_and_share_one_bench(self):
        areas = {"east": ["east"], "annex": ["east", "west"]}
        b = bench(self.base(), areas)
        approval = approval_view(b)
        plan = drill_view(b)
        self.assertEqual(set(approval["areas"]), {"east", "annex"})
        self.assertEqual(set(approval["areas"]["annex"]["rooms"]), {"east", "west"})
        self.assertEqual(plan["mode"], "drill")
        # 同一份 Bench：两边看到的当前工况一致。
        self.assertEqual(approval["current_epoch"], plan["current_epoch"])

    def test_new_group_and_room_work_without_code_change(self):
        site = json.loads(Path(SITE).read_text(encoding="utf-8"))
        site["groups"]["G9"] = ["D5", "D6"]
        site["rooms"]["north"] = {"type": ["walk"], "starts": "X"}
        b = Bench(site, self.base(), {room: [room] for room in site["rooms"]})
        self.assertIn("G9", b.retained_routes("east"))
        self.assertIn("north", b.areas)

    def test_application_is_not_a_commitment_until_issued(self):
        messages = self.base() + [
            envelope(7, "venue", "application", {"room": "west", "modes": ["walk"], "purpose": "exhibit"}),
        ]
        b = bench(messages)
        kinds = [c["kind"] for c in b.commitments()]
        self.assertEqual(kinds, ["application"])
        self.assertEqual(b.revalidate(), [])

    def test_ack_for_other_group_does_not_count(self):
        messages = self.base() + [
            envelope(7, "reviewer", "request", {"drill": "F1", "group": "G1", "trigger": "central"}),
            envelope(8, "panel", "actuate_ack", {"drill": "F1", "group": "G2"}),
        ]
        b = bench(messages)
        review = b.drill_review()["F1"]
        self.assertFalse(review["group_fully_at_position"])


class HttpViewTests(unittest.TestCase):
    def test_views_over_http(self):
        from threading import Thread
        from urllib.error import HTTPError
        from urllib.request import urlopen
        from evacuation import make_server

        b = fixture_bench()
        with make_server(b, 0) as service:
            thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            root = f"http://127.0.0.1:{service.server_address[1]}"
            try:
                with urlopen(root + "/areas", timeout=2) as response:
                    self.assertEqual(json.load(response)["areas"], ["east", "west", "hall"])
                with urlopen(root + "/approve/east", timeout=2) as response:
                    data = json.load(response)
                self.assertEqual(data["mode"], "approval")
                self.assertEqual(data["areas"]["east"]["epoch"], "B2")
                with urlopen(root + "/plan", timeout=2) as response:
                    self.assertIn("proposals", json.load(response)["plan"])
                with urlopen(root + "/drill/F1", timeout=2) as response:
                    self.assertFalse(json.load(response)["group_fully_at_position"])
                with self.assertRaises(HTTPError) as error:
                    urlopen(root + "/approve/nope", timeout=2)
                self.assertEqual(error.exception.code, 404)
                error.exception.close()
            finally:
                service.shutdown()
                thread.join(timeout=2)

    def test_areas_fixture_loads(self):
        site = load_site(SITE)
        b = Bench(site, load_messages("fixtures/shift.ndjson"),
                  load_areas("fixtures/areas.json", site))
        self.assertIn("shared_corridor", b.areas)
        self.assertEqual(b.areas["shared_corridor"], ["east", "hall"])


class CliSmokeTests(unittest.TestCase):
    def test_report_and_views_are_json(self):
        from evacuation import approval_view as approval, drill_view as drill, render_text
        b = fixture_bench()
        json.dumps(b.report(), ensure_ascii=False)
        json.dumps(approval(b), ensure_ascii=False)
        json.dumps(drill(b), ensure_ascii=False)
        self.assertIn("片区", render_text(b, approval(b)))


if __name__ == "__main__":
    unittest.main()
