# 公共建筑分期复开的联动设备演练与放行

fixtures/site.json 保存场地、设备和业务约定。fixtures/shift.ndjson 为合成班次记录，所有人、设备及凭据编号用于室内联调。

## 现场记录

这里只联调模拟设备和模拟房间数据。paths 描述通道实体及方向，access 字段给出移动方式，false 表示通道不能以该方式使用。groups 登记联合动作应覆盖的设备。控制端号在 boot 内使用，panel 的 installed 提供实体身份证据。actuate_ack 表示请求收讫。position 为实际到位，half 及 unknown 不能视为可靠开放。walk 报现场在某次演练条件下实走的方向和种类。
site 的 barrier 表示施工围挡的实际状态，time 是站时钟。occupied 表示房间已经作开放承诺或当前占用，issued 是审批实际上已经发出的历史凭据。

## 本地回放

使用 Python 3.11 或更新版本，程序仅依赖标准库。在仓库根目录运行 `python3 -m unittest -v` 可检查数据与回放连接。运行 `python3 device_feed.py inspect` 查看设备消息数。`python3 device_feed.py serve` 在本机 9060 端口开启 HTTP 服务。可通过 --port、--trace 和 --outbox 调整监听端口、输入记录和发件文件。

设备信封每行包含 cursor、device、event 和 payload。cursor 从 1 开始，表示消息到达顺序；设备自身的时刻、序列和身份保留在 payload。可能晚到的现场消息按样本中的到达顺序回放。

GET /events 的 after 参数是最后读到的 cursor，缺省为 0，limit 在 1 到 250 之间。返回 events 以及可供下次读取的 after。POST /outbox 接收包含 device 和 payload 的 JSON 对象，返回 HTTP 202 表示发件已记入本地文件。实际设备的接收、读回和动作由各设备输入提供。

## 联动交验台

`evacuation.py` 只读取本地记录，不连接真实设备，把回放整理成审批端与演练端共用的证据视图。

```
python3 evacuation.py report                 # 完整判定（JSON）
python3 evacuation.py approve [--area 片区]  # 审批端：每片开放条件与实际通行
python3 evacuation.py plan [--area 片区]     # 演练端：下一次联合试验建议
python3 evacuation.py serve --port 9070      # HTTP 视图
python3 evacuation.py --feed http://127.0.0.1:9060 plan   # 直接从回放服务取数
```

HTTP：`GET /areas`、`GET /approve[/片区]`、`GET /plan[/片区]`、`GET /drill/<演练>`、`GET /report`。片区资料可加 `--areas areas.json`，形如 `{"areas": {"east": ["east"]}}`；缺省时每房间自成一片。

判定口径：

- **回执不等于到位。** `actuate_ack` 只说明请求收讫；门的状态只看 `position`，且必须能对应到实体通道。整组是否到位由 `group_fully_at_position` 单独给出。
- **端号重用要实体识别与现场动作。** 同一 node/boot/port 上换了设备，或设备编号与登记通道不一致时，单凭回执不归到该门；需同工况实走经过该门才补证。旧启动轮次的晚到消息标记 `stale`，不覆盖现状。
- **half / unknown 不是开放。** 这条通道记为“可能不可达”，实走仍算演练动作，但只能给出 `limited`，不能放行轮椅。
- **不同围挡状态不能拼接。** 每次施工围挡变化切一段工况 B0/B1/B2…；只有同一工况内的实走组合才能作为一次证明。复核时，既有承诺按当前工况重判为继续、限用、换路线或撤回。
- **组动作后仍要有路。** `retained_routes` 逐联动组假设该组门全部不可通行，检查房间是否还有撤离路线；某条实走证明所在的组会切断全部路线时，房间降为 `limited`。
- **传感器断开不宣布恢复。** `restoration` 按房间判定：断开后同一工况实测过的可继续，其余等核查或改走本周已证实的路线；并始终提示门可能仍停在试验位置。
- **轮椅单独成界。** 步行结果不能替代轮椅证明，`limitation` 与 `modes` 分别保留。

增加联动组或调整房间用途只需改 `fixtures/site.json`；新增片区只需一份片区资料，两边视图自动跟随。

