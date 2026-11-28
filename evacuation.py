"""分期复开联动交验台：把设备回放整理成可核对的开放条件。

只读取本地记录，不连接真实设备。审批端用 report()/area() 核对每片开放条
件；演练端用 plan() 挑选下一次联合试验。两边共用同一份 Bench 与同一份
site/areas 资料，因此增加联动组或调整房间用途时无需改代码。

判定要点：
  * actuate_ack 只表示指令收讫，绝不代表整组到位。
  * position 必须能对应到实体的 node/boot/port，或带有明确的设备编号；
    端号被多轮设备复用时，缺启动轮次的回执不能归到任何门。
  * half / unknown 不能当作开放；其实走既记下演练所需动作，也保留“这段
    通道可能不可达”。
  * 围挡状态每变化一次就切一段工况（epoch）。只有同一段工况内的实走组合
    才能拼成一次有效证明，不能跨工况拼接。
  * 演练接收后传感器断开，在得到新的明确到位之前不宣布路线已恢复。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import argparse
import json
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen

EXIT = "out"
OUT_DIRECTIONS = {"out", "exit", "egress"}
POSITIONS = {"open", "closed", "half", "unknown"}
DEFINITE = {"open", "closed"}

WALK_LABEL = {
    "confirmed": "同一工况实走通过",
    "limited": "实走通过，但门况存疑，可能不可达",
    "contradicted": "与门况矛盾，不采信",
    "not_egress": "非撤离方向，不作撤离证明",
    "rejected": "不采信",
}
ROOM_STATUS_LABEL = {"usable": "可用", "limited": "限用", "held": "暂不放行"}


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def load_site(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("rooms", "paths", "groups", "device_channels"):
        if key not in data:
            raise ValueError(f"场地资料缺少 {key}")
    return data


def load_messages(*paths):
    messages = []
    for path in paths:
        with Path(path).open(encoding="utf-8") as source:
            messages.extend(json.loads(line) for line in source if line.strip())
    validate_messages(messages)
    return messages


def validate_messages(messages):
    for index, message in enumerate(messages, start=1):
        payload = message.get("payload")
        if (message.get("cursor") != index or not isinstance(payload, dict)
                or not all(isinstance(message.get(name), str) and message.get(name)
                           for name in ("device", "event"))):
            raise ValueError(f"消息格式有误，游标 {index}")


def reindex(messages):
    """截取或追加消息后重新编号，保持到达顺序。"""
    result = []
    for index, message in enumerate(messages, start=1):
        item = json.loads(json.dumps(message))
        item["cursor"] = index
        result.append(item)
    return result


def load_areas(path, site):
    """片区资料形如 {"areas": {"east": ["east"]}}；缺省时每房间自成一片。"""
    if path is None:
        return {room: [room] for room in site["rooms"]}
    data = path if isinstance(path, dict) else json.loads(Path(path).read_text(encoding="utf-8"))
    areas = data.get("areas", data)
    for name, rooms in areas.items():
        for room in rooms:
            if room not in site["rooms"]:
                raise ValueError(f"片区 {name} 引用了未知房间 {room}")
    return areas


def fetch_feed(url):
    """从本地回放服务按游标读完事件，用于只连模拟设备时取数。"""
    events, after = [], 0
    while True:
        with urlopen(f"{url.rstrip('/')}/events?after={after}&limit=250", timeout=3) as response:
            page = json.load(response)
        batch = page["events"]
        if not batch:
            break
        events.extend(batch)
        after = page["after"]
    return reindex(events)


# ---------------------------------------------------------------------------
# 场地拓扑
# ---------------------------------------------------------------------------


class Site:
    """把 paths 展开为图；节点为房间起点、走廊端点和出口。"""

    def __init__(self, data):
        self.data = data
        self.rooms = data["rooms"]
        self.paths = data["paths"]
        self.groups = data["groups"]
        self.graph = defaultdict(list)
        for name, path in self.paths.items():
            self.graph[path["from"]].append((path["to"], name, path["door"]))
            if path.get("bidirectional", True):
                self.graph[path["to"]].append((path["from"], name, path["door"]))
        self.room_by_start = {room["starts"]: name for name, room in self.rooms.items()}

    def start_of(self, room):
        return self.rooms[room]["starts"]

    def room_at(self, node):
        if node not in self.room_by_start:
            raise ValueError(f"节点 {node} 不对应任何房间，不能作为实走起点")
        return self.room_by_start[node]

    def doors_of(self, paths):
        return tuple(self.paths[name]["door"] for name in paths)

    def paths_of(self, doors):
        return [name for name, path in self.paths.items() if path["door"] in doors]

    def contiguous(self, paths):
        for first, second in zip(paths, paths[1:]):
            ends = {self.paths[first]["from"], self.paths[first]["to"]}
            if not ends & {self.paths[second]["from"], self.paths[second]["to"]}:
                return False
        return True

    def routes(self, room, mode, blocked_paths=(), blocked_doors=(), limit=12):
        """房间到出口的简单可行路线，避开给定通道与门。"""
        start = self.start_of(room)
        found = []
        stack = [(start, [], [], [start])]
        while stack and len(found) < limit:
            node, paths, doors, seen = stack.pop()
            if node == EXIT:
                found.append({"paths": paths, "doors": doors})
                continue
            for neighbour, name, door in self.graph.get(node, []):
                if neighbour in seen:
                    continue
                if name in blocked_paths or door in blocked_doors:
                    continue
                if mode not in self.paths[name]["access"]:
                    continue
                stack.append((neighbour, paths + [name], doors + [door], seen + [neighbour]))
        found.sort(key=lambda route: (len(route["paths"]), route["paths"]))
        return found

    def group_covering(self, doors):
        needed = set(doors)
        for name, members in self.groups.items():
            if needed and needed <= set(members):
                return name
        for name, members in self.groups.items():
            if needed & set(members):
                return name
        return None


# ---------------------------------------------------------------------------
# 记录
# ---------------------------------------------------------------------------


@dataclass
class Position:
    cursor: int
    door: str | None
    position: str
    basis: str
    stale: bool
    note: str = ""
    node: str | None = None
    device: str | None = None
    pending: bool = False   # 有设备身份，但缺实体通道匹配，等现场动作补证


@dataclass
class Walk:
    cursor: int
    drill: str
    room: str | None
    mode: str
    direction: str
    epoch: str
    stated_condition: str | None
    paths: tuple[str, ...]
    doors: tuple[str, ...]
    door_states: dict[str, str | None]
    status: str
    note: str

    @property
    def proves_egress(self):
        return self.status in ("confirmed", "limited")

    @property
    def usable(self):
        return self.status == "confirmed" and self.direction in OUT_DIRECTIONS

    def as_dict(self):
        return {
            "cursor": self.cursor,
            "drill": self.drill,
            "room": self.room,
            "mode": self.mode,
            "direction": self.direction,
            "epoch": self.epoch,
            "stated_condition": self.stated_condition,
            "status": self.status,
            "label": WALK_LABEL[self.status],
            "proves_egress": self.proves_egress,
            "usable": self.usable,
            "paths": list(self.paths),
            "doors": list(self.doors),
            "door_states": self.door_states,
            "note": self.note,
        }


# ---------------------------------------------------------------------------
# 交验台
# ---------------------------------------------------------------------------


class Bench:
    def __init__(self, site, messages, areas=None):
        self.site = site if isinstance(site, Site) else Site(site)
        self.messages = list(messages)
        validate_messages(self.messages)
        self.areas = areas if isinstance(areas, dict) else load_areas(areas, self.site.data)

        self.installs = {}                     # (node, boot, port) -> device
        self.device_boots = defaultdict(set)   # device -> {(node, boot, port)}
        self.node_ports = defaultdict(set)     # (node, port) -> {device}
        self.conflicts = set()                 # 同一实体端号被两台设备占用
        self.active_boot = {}
        self.online = {}
        self.positions = []                    # 已尝试归属的 Position（含未归属）
        self.offline_events = []
        self.barriers = {}
        self.barrier_events = []
        self.epoch_runs = []                   # [{"label","start","signature"}]
        self.drills = {}
        self.raw_walks = []
        self.occupied = {}
        self.issued = []
        self.applications = []
        self.walks = []
        self.acks = []
        self._replay()

    # -- 回放 ---------------------------------------------------------------

    def _replay(self):
        self.epoch_runs = [{"label": "B0", "start": 0,
                            "signature": tuple(sorted(self.barriers.items()))}]
        for message in self.messages:
            cursor, device, event, payload = (message["cursor"], message["device"],
                                              message["event"], message["payload"])
            if device == "panel":
                self._panel(event, payload, cursor)
            elif device == "site":
                self._site(event, payload, cursor)
            elif device == "venue":
                self._venue(event, payload, cursor)
            elif device == "reviewer" and event == "request":
                self.drills[payload["drill"]] = dict(payload, cursor=cursor,
                                                     epoch=self.epoch_at(cursor))
        self._interpret_walks()
        self._confirm_pending()
        # 补证后再解释一次，使实走所依据的门况包含刚转为可采信的到位。
        self._interpret_walks()

    def _panel(self, event, payload, cursor):
        node, boot, port = payload.get("node"), payload.get("boot"), payload.get("port")
        if event == "installed":
            key, device = (node, boot, port), payload["device"]
            if key in self.installs and self.installs[key] != device:
                self.conflicts.add(key)
            self.installs[key] = device
            self.device_boots[device].add(key)
            self.node_ports[(node, port)].add(device)
            if boot is not None:
                self.active_boot[node] = max(self.active_boot.get(node, boot), boot)
            self.online[node] = True
        elif event == "ack":
            self.acks.append(dict(payload, cursor=cursor))
        elif event == "actuate_ack":
            self.acks.append(dict(payload, cursor=cursor))
        elif event == "position":
            self.positions.append(self._attribute(payload, cursor))
        elif event == "offline":
            self.online[node] = False
            self.offline_events.append({"cursor": cursor, "node": node, "boot": boot})
        elif event == "online":
            self.online[node] = True
            if boot is not None:
                self.active_boot[node] = max(self.active_boot.get(node, boot), boot)

    def _attribute(self, payload, cursor):
        node, boot, port = payload.get("node"), payload.get("boot"), payload.get("port")
        raw = payload.get("position")
        position = raw if raw in POSITIONS else "unknown"
        device = payload.get("device")
        key = (node, boot, port)
        if device:
            if key in self.installs and self.installs[key] != device:
                return Position(cursor, None, position, "device", False,
                                "回执设备与端号当前指向不符", node, device)
            if device not in self.device_boots:
                return Position(cursor, None, position, "device", False,
                                "缺少实体安装证据，需现场动作确认", node, device)
            install_nodes = {install[0] for install in self.device_boots[device]}
            stale = boot is not None and boot < self.active_boot.get(node, boot)
            if node is not None and node not in install_nodes:
                # 设备编号说明“可能是这个门”，但实体通道对不上。不能单凭编号
                # 归到该门：要等同一工况里有现场实走真正经过它，才转为采信。
                return Position(cursor, device, position, "device", stale,
                                "设备编号与登记通道不同，待现场动作确认", node, device,
                                pending=True)
            return Position(cursor, device, position, "device", stale, "", node, device)
        if boot is not None:
            door = self.installs.get(key)
            if door is not None:
                stale = boot < self.active_boot.get(node, boot)
                basis = "channel"
                note = "端号被多轮设备复用时按启动轮次归属" if boot < self.active_boot.get(node, boot) else ""
                return Position(cursor, door, position, basis, stale, note, node, door)
        owners = self.node_ports.get((node, port), set())
        if len(owners) == 1:
            door = next(iter(owners))
            return Position(cursor, door, position, "port", False,
                            "端号唯一，可归属", node, door)
        if len(owners) > 1:
            return Position(cursor, None, position, "port", False,
                            "端号被多轮设备复用，需设备编号或现场动作", node, None)
        return Position(cursor, None, position, "port", False, "无实体安装记录", node, None)

    def _site(self, event, payload, cursor):
        if event == "barrier":
            path, state = payload["path"], payload["state"]
            changed = self.barriers.get(path, "open") != state
            self.barriers[path] = state
            self.barrier_events.append({"cursor": cursor, "path": path,
                                        "state": state, "condition": payload.get("condition")})
            if changed:
                label = self._new_epoch_label(payload.get("condition"))
                self.epoch_runs.append({"label": label, "start": cursor,
                                        "signature": tuple(sorted(self.barriers.items()))})
        elif event == "walk":
            self.raw_walks.append(dict(payload, cursor=cursor))

    def _venue(self, event, payload, cursor):
        epoch = self.epoch_at(cursor)
        if event == "occupied":
            self.occupied[payload["room"]] = dict(payload, epoch=epoch)
        elif event == "released":
            self.occupied.pop(payload["room"], None)
        elif event == "issued":
            self.issued.append(dict(payload, epoch=epoch))
        elif event == "application":
            self.applications.append(dict(payload, epoch=epoch))

    def _new_epoch_label(self, hint):
        used = {run["label"] for run in self.epoch_runs}
        if hint and hint not in used:
            return hint
        index = len(self.epoch_runs)
        while f"B{index}" in used:
            index += 1
        return f"B{index}"

    # -- 时间点 -------------------------------------------------------------

    def epoch_at(self, cursor):
        label = self.epoch_runs[0]["label"]
        for run in self.epoch_runs:
            if run["start"] <= cursor:
                label = run["label"]
        return label

    def epoch_labels(self):
        return [run["label"] for run in self.epoch_runs]

    def current_epoch(self):
        return self.epoch_at(len(self.messages))

    def barrier_closed(self, path, epoch=None):
        epoch = epoch or self.current_epoch()
        state = "open"
        for event in self.barrier_events:
            if self.epoch_at(event["cursor"]) == epoch:
                if event["path"] == path:
                    state = event["state"]
        return state == "closed"

    def closed_barriers(self, epoch=None):
        epoch = epoch or self.current_epoch()
        return sorted(path for path in self.site.paths if self.barrier_closed(path, epoch))

    def position_before(self, door, cursor):
        """某门在某到达顺序之前最后一次可采信的到位；旧轮次与待证记录不算。"""
        state = None
        for item in self.positions:
            if item.cursor >= cursor:
                break
            if item.door == door and not item.stale and not item.pending:
                state = item
        return state

    def _confirm_pending(self):
        """设备编号指向该门、但实体通道对不上时，需要同一工况的现场实走补证。

        只有实走真正经过该门且方向为撤离，这条到位才转为可采信；否则一直保留
        待证状态，不拿编号冒充归属。
        """
        for item in self.positions:
            if not item.pending:
                continue
            for walk in self.walks:
                if walk.cursor <= item.cursor or not walk.proves_egress:
                    continue
                if walk.epoch != self.epoch_at(item.cursor):
                    continue
                if item.door in walk.doors:
                    item.pending = False
                    item.note = "设备编号与登记通道不同，已经同工况实走复核归属"
                    break

    def door_node(self, door):
        keys = self.device_boots.get(door, set())
        if not keys:
            return None
        return max(keys, key=lambda key: (key[1] or 0))[0]

    def door_status(self, door, cursor=None):
        cursor = cursor or len(self.messages) + 1
        item = self.position_before(door, cursor)
        node = self.door_node(door)
        if node is not None and self.online.get(node) is False:
            return "unknown", "节点断开，位置不明"
        if item is None:
            return None, "无到位回报"
        if item.position in ("half", "unknown"):
            return item.position, "半开或位置不明，不能视为开放"
        return item.position, ""

    def fresh_after(self, door, cursor):
        """某门在给定到达顺序之后，是否有新的、可采信的明确到位。"""
        for item in self.positions:
            if (item.door == door and item.cursor > cursor and not item.stale
                    and not item.pending and item.position in DEFINITE):
                return item
        return None

    # -- 实走 ---------------------------------------------------------------

    def _interpret_walks(self):
        self.walks = []
        for raw in self.raw_walks:
            payload, cursor = raw, raw["cursor"]
            paths = tuple(payload.get("path") or [])
            mode = payload.get("mode")
            direction = payload.get("direction")
            stated = payload.get("condition")
            epoch = self.epoch_at(cursor)
            doors = self.site.doors_of(paths) if self._paths_known(paths) else ()
            states = {door: (self.position_before(door, cursor).position
                             if self.position_before(door, cursor) else None)
                      for door in doors}
            status, note = self._judge(payload, paths, mode, direction, stated, epoch, states)
            room = None
            if self._paths_known(paths):
                origin = self.site.paths[paths[0]]["from"]
                if origin in self.site.room_by_start:
                    room = self.site.room_by_start[origin]
            self.walks.append(Walk(cursor, payload.get("drill", "?"), room, mode, direction,
                                   epoch, stated, paths, doors, states, status, note))

    def _paths_known(self, paths):
        return bool(paths) and all(name in self.site.paths for name in paths)

    def _judge(self, payload, paths, mode, direction, stated, epoch, states):
        if not paths:
            return "rejected", "未记录实走通道"
        if not self._paths_known(paths):
            return "rejected", "通道不在场地资料中"
        for name in paths:
            if mode not in self.site.paths[name]["access"]:
                return "rejected", f"通道 {name} 不支持该移动方式"
        if not self.site.contiguous(paths):
            return "rejected", "通道不在同一连线上，不能算一次实走组合"
        if stated and stated != epoch:
            return "rejected", f"工况标记 {stated} 与到达时的围挡工况 {epoch} 不符，不能用于当前证明"
        if direction not in OUT_DIRECTIONS:
            return "not_egress", "方向为进入，按门况保留记录但不作撤离证明"
        if any(self.barrier_closed(name, epoch) for name in paths):
            return "contradicted", "实走通道在围挡状态下已封闭"
        if any(state == "closed" for state in states.values()):
            closed = [door for door, state in states.items() if state == "closed"]
            return "contradicted", "实走所称通过的门处于关闭：" + "、".join(closed)
        uncertain = [door for door, state in states.items() if state in ("half", "unknown")]
        if uncertain:
            return "limited", ("实走动作成立，但门 " + "、".join(uncertain)
                               + " 到位为半开或位置不明，这段通道可能不可达")
        unreported = [door for door, state in states.items() if state is None]
        if unreported:
            return "confirmed", ("实走通过；门 " + "、".join(unreported)
                                 + " 无到位回报，按现场实走记录")
        return "confirmed", "同一工况实走通过，门况与实走一致"

    # -- 房间判定 -----------------------------------------------------------

    def room_status(self, room, modes, epoch):
        modes_result = {}
        for mode in modes:
            walks = [w for w in self.walks if w.room == room and w.mode == mode
                     and w.epoch == epoch and w.proves_egress]
            confirmed = [w for w in walks if w.usable]
            limited = [w for w in walks if w.status == "limited"]
            chosen = confirmed[0] if confirmed else limited[0] if limited else None
            if confirmed:
                status, note = "usable", "同一工况实走通过"
            elif limited:
                status, note = "limited", limited[0].note
            else:
                status, note = "missing", "缺少该移动方式的同一工况实走证据"
            modes_result[mode] = {
                "status": status,
                "note": note,
                "proof": chosen.as_dict() if chosen else None,
                "alternate": self._alternate_route(room, mode, epoch, walks),
            }
        values = [m["status"] for m in modes_result.values()]
        if all(value == "usable" for value in values):
            overall = "usable"
        elif any(value == "usable" for value in values) or any(value == "limited" for value in values):
            overall = "limited"
        else:
            overall = "held"
        # 条件核查：本条撤离证明所在的联动组动作后，是否仍有路。实走已通过，
        # 但若该组动作会切断全部路线，则不能仅凭“每只卷帘试关过”宣布开放。
        retained = self.retained_routes(room, epoch)
        lost_modes = {}
        proof_groups = set()
        for mode, result in modes_result.items():
            proof = result["proof"]
            if not proof:
                continue
            groups = {group for group, members in self.site.groups.items()
                      if set(proof["doors"]) & set(members)}
            proof_groups |= groups
            lost = sorted(group for group in groups if not retained[group]["modes"][mode]["retained"])
            result["group_action_keeps_route"] = not lost
            if lost:
                lost_modes[mode] = lost
        broken = sorted(group for group in proof_groups if not retained[group]["retained"])
        if broken and overall == "usable":
            overall = "limited"
        limitation = self._limitation(modes_result)
        for mode, groups in lost_modes.items():
            extra = (f"联动组 {'、'.join(groups)} 动作后该移动方式失去撤离路线，"
                     "不能仅凭单独试关或当前实测放行")
            limitation[mode] = (limitation.get(mode, "") + "；" + extra).lstrip("；")
        return {
            "room": room,
            "epoch": epoch,
            "status": overall,
            "label": ROOM_STATUS_LABEL[overall],
            "modes": modes_result,
            "limitation": limitation,
            "retained_routes": retained,
            "groups_that_cut_route": broken,
            "retained_note": ("联动组 " + "、".join(broken) +
                              " 动作后本房间将失去可用撤离路线，不能仅凭单独试关放行"
                              if broken else None),
        }

    def _limitation(self, modes_result):
        """无障碍边界：按移动方式单独陈述，不用步行结果掩盖轮椅缺口。"""
        out = {}
        for mode, result in modes_result.items():
            if mode != "wheel":
                continue
            if result["status"] == "usable":
                out[mode] = "已按轮椅单独实测；步行结果不能替代"
            elif result["status"] == "limited":
                out[mode] = "轮椅通道可能不可达，需现场核查或改走已证实的路线"
            else:
                out[mode] = "缺少轮椅实走证据，不得凭步行结果放行"
        return out

    def _alternate_route(self, room, mode, epoch, used_walks):
        """另一条本周已证实的路线：只认同一工况下的实测通过记录。

        没有实测就不凭“门看起来都开着”放行；此类情况留给现场核查。
        """
        used = {tuple(walk.paths) for walk in used_walks}
        for walk in self.walks:
            if (walk.room == room and walk.mode == mode and walk.epoch == epoch
                    and walk.usable and tuple(walk.paths) not in used):
                return {"paths": list(walk.paths), "source": f"cursor {walk.cursor} 实测"}
        return None

    def _modes_of(self, payload):
        room = payload["room"]
        return payload.get("modes") or self.site.rooms[room]["type"]

    def commitments(self):
        result = []
        for permit in self.issued:
            result.append({"kind": "issued", "key": permit.get("permit"),
                           "room": permit["room"], "modes": self._modes_of(permit),
                           "basis": permit.get("basis"), "epoch": permit.get("epoch")})
        for room, info in self.occupied.items():
            result.append({"kind": "occupied", "key": info.get("use"),
                           "room": room, "modes": self._modes_of(info),
                           "basis": info.get("basis"), "epoch": info.get("epoch")})
        for application in self.applications:
            result.append({"kind": "application", "key": application.get("purpose"),
                           "room": application["room"], "modes": self._modes_of(application),
                           "basis": application.get("basis"), "epoch": application.get("epoch")})
        return result

    def revalidate(self):
        """围挡改变后，逐条重判既有开放安排是否仍有证据支持。"""
        current = self.current_epoch()
        result = []
        for commitment in self.commitments():
            if commitment["kind"] == "application":
                continue
            basis = commitment.get("basis")
            current_status = self.room_status(commitment["room"], commitment["modes"], current)
            if current_status["status"] == "usable":
                action = "继续使用"
            elif current_status["status"] == "limited":
                action = "限用；无障碍使用单独核查"
            else:
                alternate = any(m["alternate"] for m in current_status["modes"].values())
                action = "换路线" if alternate else "撤回或等核查"
            result.append({
                "room": commitment["room"],
                "kind": commitment["kind"],
                "key": commitment["key"],
                "basis": basis,
                "current_epoch": current,
                "still_supported": current_status["status"] == "usable",
                "action": action,
                "status": current_status,
                "basis_evidence": self.room_status(commitment["room"], commitment["modes"],
                                                   basis) if basis else None,
            })
        return result

    # -- 演练 ---------------------------------------------------------------

    def drill_review(self):
        result = {}
        for name, request in self.drills.items():
            group = request["group"]
            doors = tuple(self.site.groups.get(group, []))
            acked = [ack for ack in self.acks if ack.get("drill") == name]
            positions = [item for item in self.positions
                         if item.cursor in self._position_cursors(name)]
            attributed = [item for item in positions if item.door in doors]
            definite = {item.door for item in attributed
                        if item.position in DEFINITE and not item.stale}
            unsure = [item for item in attributed if item.position not in DEFINITE]
            walks = [w for w in self.walks if w.drill == name]
            result[name] = {
                "drill": name,
                "group": group,
                "trigger": request.get("trigger"),
                "doors": list(doors),
                "epoch": request.get("epoch"),
                "acknowledged": bool(acked),
                "ack_groups": [ack.get("group") for ack in acked],
                "ack_is_not_position": bool(acked) and not attributed,
                "attributed_positions": [self._position_dict(item) for item in attributed],
                "unattributed_positions": [self._position_dict(item) for item in positions
                                           if item.door not in doors],
                "group_fully_at_position": bool(doors) and set(doors) <= definite and not unsure,
                "action_verified_rooms": sorted({w.room for w in walks if w.proves_egress}),
                "walks": [w.as_dict() for w in walks],
                "note": self._drill_note(acked, doors, definite, unsure, walks),
            }
        return result

    def _position_cursors(self, drill):
        return {message["cursor"] for message in self.messages
                if message["device"] == "panel" and message["event"] == "position"
                and message["payload"].get("drill") == drill}

    def _drill_note(self, acked, doors, definite, unsure, walks):
        if acked and not definite and not unsure:
            return "只收到联动指令回执，不能认定整组已到位"
        if unsure:
            return "存在半开或位置不明的门，整组未全部到位"
        if doors and set(doors) <= definite:
            return "整组门有明确到位；开放仍须以同工况实走为准"
        return "未收到该组完整到位"

    def _position_dict(self, item):
        return {
            "cursor": item.cursor,
            "door": item.door,
            "position": item.position,
            "basis": item.basis,
            "stale": item.stale,
            "note": item.note,
            "node": item.node,
        }

    def restoration(self, drill):
        """演练后的恢复判定。

        传感器断开后，设备可能仍停在试验位置：仅凭“后来又有回执”不能宣布
        路线恢复。按房间分别给出结论——已在断开之后同一工况实测通过的房间
        可继续使用；其余房间等核查，或改走本周别处已证实的路线。
        """
        request = self.drills[drill]
        doors = self.site.groups.get(request["group"], [])
        nodes = {self.door_node(door) for door in doors} - {None}
        ack = next((item["cursor"] for item in self.acks if item.get("drill") == drill), None)
        offline = [event for event in self.offline_events
                   if event["node"] in nodes and (ack is None or event["cursor"] > ack)]
        if not offline:
            return {"drill": drill, "doors": doors, "sensor_offline": [],
                    "sensor_repositioned": None, "rooms_recovered": [],
                    "rooms_awaiting": [], "note": "未发生演练后断开",
                    "rooms": {}, "measured_walks": []}
        last_offline = max(event["cursor"] for event in offline)
        epoch = self.current_epoch()
        rooms = {}
        # 已发出凭据与已占用房间都要按房间重判，不能整片一起宣布恢复。
        wanted = {permit["room"]: permit.get("modes") or self.site.rooms[permit["room"]]["type"]
                  for permit in self.issued}
        for room, info in self.occupied.items():
            wanted.setdefault(room, self._modes_of(info))
        for room, modes in wanted.items():
            measured = [walk for walk in self.walks
                        if walk.room == room and walk.mode in modes
                        and walk.usable and walk.epoch == epoch
                        and walk.cursor > last_offline]
            if measured:
                rooms[room] = {"decision": "继续使用，断开后已实测",
                               "paths": {}}
                for walk in measured:
                    rooms[room]["paths"].setdefault(walk.mode, list(walk.paths))
                continue
            alternate = None
            for mode in modes:
                alternate = self._alternate_route(room, mode, epoch, [])
                if alternate:
                    alternate["mode"] = mode
                    break
            rooms[room] = {
                "decision": ("改用本周已证实的路线" if alternate
                             else "等核查，不宣布恢复"),
                "alternate": alternate,
            }
        sensor_ok = all(self.fresh_after(door, last_offline) for door in doors)
        recovered_rooms = [room for room, result in rooms.items()
                           if result["decision"].startswith("继续")]
        return {
            "drill": drill,
            "doors": doors,
            "sensor_offline": [event["node"] for event in offline],
            "sensor_repositioned": sensor_ok,
            "caution": ("演练接收后传感器断开，门可能仍停在试验位置；"
                        "新的到位回执不能单独宣布路线恢复，须靠同一工况实走"),
            "epoch_at_disconnect": self.epoch_at(last_offline),
            "epoch_now": epoch,
            "epoch_changed_since_disconnect": self.epoch_at(last_offline) != epoch,
            "rooms_recovered": recovered_rooms,
            "rooms_awaiting": [room for room in rooms if room not in recovered_rooms],
            "note": ("传感器断开后尚未得到门的新明确到位；恢复仍按房间实测判断，"
                     "未实测房间等核查" if not sensor_ok else
                     "传感器已有新到位，但可能仍是试验位置；恢复按房间实测判断，"
                     "未实测房间等核查"),
            "rooms": rooms,
            "measured_walks": [walk.as_dict() for walk in self.walks
                               if walk.drill == drill or walk.cursor > last_offline],
        }

    def recovery(self, epoch=None):
        """当前工况下逐房间说明：可继续、限用、等核查或改用已证实路线。"""
        epoch = epoch or self.current_epoch()
        result = []
        for commitment in self.commitments():
            status = self.room_status(commitment["room"], commitment["modes"], epoch)
            if status["status"] == "usable":
                decision = "继续使用，本工况已实测"
            elif status["status"] == "limited":
                decision = "限用，等待现场核查或改走另一条已证实路线"
            elif any(m["alternate"] for m in status["modes"].values()):
                decision = "换用本工况已证实的路线"
            else:
                decision = "暂停，等待核查"
            result.append({"room": commitment["room"], "kind": commitment["kind"],
                           "epoch": epoch, "status": status, "decision": decision})
        return result

    # -- 演练端：下一次联合试验 ---------------------------------------------

    def plan(self, area=None, epoch=None):
        epoch = epoch or self.current_epoch()
        rooms = self.areas.get(area, [area]) if area else list(self.site.rooms)
        occupied = {room: self.room_status(room, self._modes_of(info), epoch)
                    for room, info in self.occupied.items()}
        guaranteed = {}
        for room, status in occupied.items():
            routes = {}
            for mode, result in status["modes"].items():
                # 只有“可用”模式下的路线才算已保证；限用或缺失不能当作退路。
                if result["status"] == "usable":
                    paths = (result["proof"]["paths"] if result["proof"]
                             else result["alternate"]["paths"] if result["alternate"] else [])
                    if paths:
                        routes[mode] = paths
            guaranteed[room] = routes
        proposals = []
        for room in rooms:
            modes = self.site.rooms[room]["type"]
            for mode in modes:
                status = self.room_status(room, [mode], epoch)["modes"][mode]
                if status["status"] == "usable":
                    continue
                proposal = self._proposal(room, mode, epoch, guaranteed)
                if proposal:
                    proposals.append(proposal)
        closed = self.closed_barriers(epoch)
        return {
            "epoch": epoch,
            "closed_barriers": closed,
            "occupied": {
                room: {"modes": self._modes_of(info),
                       "guaranteed_routes": guaranteed.get(room, {}),
                       "status": occupied[room]["status"]}
                for room, info in self.occupied.items()
            },
            "proposals": proposals,
            "warning": ("一次试验只在一个工况内成立；不得把不同围挡状态的实走拼成同一次证明"
                        if proposals else "当前工况无需新的联合试验"),
        }

    def _proposal(self, room, mode, epoch, guaranteed):
        """挑一个联动组：动作后房间仍保有可用撤离路线。

        候选组必须同时满足：
          * 该组的门不在所选路线上（否则动作会反噬自己的退路）；
          * 路线不被当前施工围挡切断；
          * 若房间已开放，该路线不与仍开放区域已保证的路线拼成两次证明。
        """
        closed = set(self.closed_barriers(epoch))
        shares = {}
        for other, routes in guaranteed.items():
            if other != room:
                for paths in routes.values():
                    if paths:
                        shares[other] = set(paths)
        candidates = []
        for group, doors in self.site.groups.items():
            for route in self.site.routes(room, mode, blocked_paths=closed,
                                          blocked_doors=doors):
                overlap = [other for other, paths in shares.items()
                           if set(route["paths"]) & paths]
                candidates.append({
                    "group": group,
                    "doors": doors,
                    "route": route,
                    "overlap": overlap,
                })
                break
        if not candidates:
            return None
        candidates.sort(key=lambda item: (len(item["overlap"]), len(item["route"]["paths"]),
                                          item["group"]))
        best = candidates[0]
        retained = self.retained_routes(room, epoch).get(best["group"], {})
        return {
            "room": room,
            "mode": mode,
            "epoch": epoch,
            "proposed_group": best["group"],
            "expected_doors": list(best["doors"]),
            "route_avoiding_group": best["route"]["paths"],
            "route_doors": best["route"]["doors"],
            "shares_egress_with_open_area": best["overlap"],
            "verified_paths": best["route"]["paths"],
            "after_group_actions_retained": retained.get("retained"),
            "note": ("试验与仍开放区域共用退路，须在同一围挡状态下一次走通"
                     if best["overlap"] else "路线避开预计动作的联动组"),
        }

    def retained_routes(self, room, epoch=None):
        """联动组动作后，房间是否仍保有撤离路线。

        对每个联动组，假设该组门全部按动作后的最不利状态（不可通行）来算，
        并要求剩余路线避开当前施工围挡。返回逐组结论，供审批与演练共用。
        """
        epoch = epoch or self.current_epoch()
        modes = self.site.rooms[room]["type"]
        closed = set(self.closed_barriers(epoch))
        result = {}
        for group, doors in self.site.groups.items():
            per_mode = {}
            for mode in modes:
                routes = self.site.routes(room, mode, blocked_paths=closed,
                                          blocked_doors=doors)
                per_mode[mode] = {
                    "retained": bool(routes),
                    "route": routes[0]["paths"] if routes else None,
                    "doors": routes[0]["doors"] if routes else None,
                }
            result[group] = {
                "group": group,
                "doors": list(doors),
                "retained": all(item["retained"] for item in per_mode.values()),
                "modes": per_mode,
            }
        return result

    def area(self, name):
        rooms = self.areas.get(name, [name])
        epoch = self.current_epoch()
        statuses = []
        for room in rooms:
            modes = self.site.rooms[room]["type"]
            status = self.room_status(room, modes, epoch)
            status["retained_routes"] = self.retained_routes(room, epoch)
            statuses.append(status)
        usable = [s["room"] for s in statuses if s["status"] == "usable"]
        limited = [s["room"] for s in statuses if s["status"] == "limited"]
        held = [s["room"] for s in statuses if s["status"] == "held"]
        return {
            "area": name,
            "rooms": rooms,
            "epoch": epoch,
            "closed_barriers": self.closed_barriers(epoch),
            "usable": usable,
            "limited": limited,
            "held": held,
            "rooms_detail": statuses,
        }

    # -- 汇总 ---------------------------------------------------------------

    def report(self):
        doors = {}
        for door in sorted(self.device_boots):
            status, note = self.door_status(door)
            doors[door] = {"status": status, "note": note, "node": self.door_node(door)}
        return {
            "epochs": [{"label": run["label"], "start": run["start"],
                        "signature": dict(run["signature"])} for run in self.epoch_runs],
            "current_epoch": self.current_epoch(),
            "barriers": dict(self.barriers),
            "closed_barriers": self.closed_barriers(),
            "doors": doors,
            "port_conflicts": ["/".join(str(part) for part in key) for key in sorted(self.conflicts)],
            "positions": [self._position_dict(item) for item in self.positions],
            "unattributed_positions": [self._position_dict(item) for item in self.positions
                                       if item.door is None],
            "walks": [walk.as_dict() for walk in self.walks],
            "drills": self.drill_review(),
            "areas": {name: self.area(name) for name in self.areas},
            "revalidation": self.revalidate(),
            "recovery": self.recovery(),
            "applications": self.applications,
        }


def compile_bench(site_path, trace_paths=("fixtures/shift.ndjson",), areas_path=None):
    """便捷构造：从文件建立交验台，供脚本或交互使用。"""
    site = load_site(site_path)
    return Bench(site, load_messages(*trace_paths), load_areas(areas_path, site))


# ---------------------------------------------------------------------------
# 本地视图：审批端与演练端各看各的，共用同一份 Bench
# ---------------------------------------------------------------------------


def approval_view(bench, area=None):
    """审批端：每片开放条件与当前可确认的实际通行。"""
    areas = bench.areas if area is None else {area: bench.areas.get(area, [area])}
    return {
        "mode": "approval",
        "current_epoch": bench.current_epoch(),
        "areas": {name: bench.area(name) for name in areas},
        "revalidation": bench.revalidate(),
        "recovery": bench.recovery(),
        "drills": bench.drill_review(),
    }


def drill_view(bench, area=None):
    """演练端：在当前开放承诺下可做的下一次联合试验。"""
    return {
        "mode": "drill",
        "current_epoch": bench.current_epoch(),
        "plan": bench.plan(area=area),
        "drill_review": bench.drill_review(),
        "restoration": {name: bench.restoration(name) for name in bench.drills},
    }


def render_text(bench, view):
    lines = [f"工况 {view['current_epoch']}；施工围挡：{bench.closed_barriers() or '无'}"]
    if view["mode"] == "approval":
        for name, area in view["areas"].items():
            lines.append(f"片区 {name}：可用 {area['usable'] or '—'}；"
                         f"限用 {area['limited'] or '—'}；暂不放行 {area['held'] or '—'}")
            for room in area["rooms_detail"]:
                for mode, result in room["modes"].items():
                    lines.append(f"  {room['room']}/{mode}：{result['status']} — {result['note']}")
        for item in view["revalidation"]:
            lines.append(f"复核 {item['room']}（{item['kind']} {item['key']}）：{item['action']}")
        for name, drill in view["drills"].items():
            lines.append(f"演练 {name}（{drill['group']}，{drill['trigger']}）：{drill['note']}")
    else:
        for item in view["plan"]["proposals"]:
            lines.append(f"建议 {item['room']}/{item['mode']}：联动组 {item['proposed_group']}，"
                         f"撤离线 {'→'.join(item['route_avoiding_group'])}；{item['note']}")
        for name, restored in view["restoration"].items():
            lines.append(f"恢复 {name}：{restored['note']}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="分期复开联动交验台")
    parser.add_argument("--site", default="fixtures/site.json")
    parser.add_argument("--trace", action="append", default=None,
                        help="设备回放记录，可重复；缺省用 fixtures/shift.ndjson")
    parser.add_argument("--areas", default=None)
    parser.add_argument("--feed", default=None, help="从本地回放服务取数，如 http://127.0.0.1:9060")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("report")
    approval = sub.add_parser("approve")
    approval.add_argument("--area")
    drill = sub.add_parser("plan")
    drill.add_argument("--area")
    server = sub.add_parser("serve")
    server.add_argument("--port", type=int, default=9070)
    args = parser.parse_args()

    traces = args.trace or ["fixtures/shift.ndjson"]
    messages = fetch_feed(args.feed) if args.feed else load_messages(*traces)
    site = load_site(args.site)
    bench = Bench(site, messages, load_areas(args.areas, site))

    if args.action == "report":
        print(json.dumps(bench.report(), ensure_ascii=False, indent=2))
    elif args.action == "approve":
        view = approval_view(bench, args.area)
        print(render_text(bench, view))
        print(json.dumps(view, ensure_ascii=False, indent=2))
    elif args.action == "plan":
        view = drill_view(bench, args.area)
        print(render_text(bench, view))
        print(json.dumps(view, ensure_ascii=False, indent=2))
    else:
        serve(bench, args.port)


def make_handler(bench):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def reply(self, status, value):
            data = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            target = urlsplit(self.path)
            parts = [unquote(part) for part in target.path.split("/") if part]
            if parts == ["areas"]:
                self.reply(200, {"areas": list(bench.areas), "current_epoch": bench.current_epoch()})
            elif parts == ["approve"] or parts == ["approve", "all"]:
                self.reply(200, approval_view(bench))
            elif len(parts) == 2 and parts[0] == "approve":
                if parts[1] not in bench.areas:
                    self.reply(404, {"error": "没有该片区"})
                else:
                    self.reply(200, approval_view(bench, parts[1]))
            elif parts == ["plan"]:
                self.reply(200, drill_view(bench))
            elif len(parts) == 2 and parts[0] == "plan":
                if parts[1] not in bench.areas:
                    self.reply(404, {"error": "没有该片区"})
                else:
                    self.reply(200, drill_view(bench, parts[1]))
            elif len(parts) == 2 and parts[0] == "drill":
                if parts[1] not in bench.drills:
                    self.reply(404, {"error": "没有该演练"})
                else:
                    self.reply(200, bench.drill_review()[parts[1]])
            elif parts == ["report"]:
                self.reply(200, bench.report())
            else:
                self.reply(404, {"error": "视图不存在"})

    return Handler


def make_server(bench, port):
    """绑定回环地址的视图服务；port 为 0 时由系统分配。"""
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(bench))


def serve(bench, port):
    with make_server(bench, port) as service:
        print(f"交验台视图 http://127.0.0.1:{service.server_address[1]}", flush=True)
        service.serve_forever()


if __name__ == "__main__":
    main()
