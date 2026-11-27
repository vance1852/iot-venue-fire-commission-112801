# 公共建筑分期复开的联动设备演练与放行

fixtures/site.json 保存场地、设备和业务约定。fixtures/shift.ndjson 为合成班次记录，所有人、设备及凭据编号用于室内联调。

## 现场记录

这里只联调模拟设备和模拟房间数据。paths 描述通道实体及方向，access 字段给出移动方式，false 表示通道不能以该方式使用。groups 登记联合动作应覆盖的设备。控制端号在 boot 内使用，panel 的 installed 提供实体身份证据。actuate_ack 表示请求收讫。position 为实际到位，half 及 unknown 不能视为可靠开放。walk 报现场在某次演练条件下实走的方向和种类。
site 的 barrier 表示施工围挡的实际状态，time 是站时钟。occupied 表示房间已经作开放承诺或当前占用，issued 是审批实际上已经发出的历史凭据。

## 本地回放

使用 Python 3.11 或更新版本，程序仅依赖标准库。在仓库根目录运行 `python3 -m unittest -v` 可检查数据与回放连接。运行 `python3 device_feed.py inspect` 查看设备消息数。`python3 device_feed.py serve` 在本机 9060 端口开启 HTTP 服务。可通过 --port、--trace 和 --outbox 调整监听端口、输入记录和发件文件。

设备信封每行包含 cursor、device、event 和 payload。cursor 从 1 开始，表示消息到达顺序；设备自身的时刻、序列和身份保留在 payload。可能晚到的现场消息按样本中的到达顺序回放。

GET /events 的 after 参数是最后读到的 cursor，缺省为 0，limit 在 1 到 250 之间。返回 events 以及可供下次读取的 after。POST /outbox 接收包含 device 和 payload 的 JSON 对象，返回 HTTP 202 表示发件已记入本地文件。实际设备的接收、读回和动作由各设备输入提供。
