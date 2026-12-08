# Roborock Plus

[![HACS](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz/)

当前版本：**v0.13.0**

本地未发布改动（2026-11-17）：新增门扇碰撞区配置、预览和现场确认。**按用户接受的假设：确认新鲜 paused 后主动新读一次地图，以响应坐标检查门扇碰撞区；条件通过才开门并确认全开后恢复。该假设尚非已验证的固件保证。** REQ-70..75 停靠间隙、参数简化及底图快照绑定已本地完成：1351 项通过，44/44 Python、6/6 前端安全变异及真实浏览器缓存回归通过。尚未部署、重启 HA 或提交；以下新行为仅描述本地实现。

基于官方内置 `roborock` 集成演化的 Home Assistant 自定义集成。除了保留原有能力、补齐暂停恢复语义之外，主要解决一件事：
扫地机停在一扇电动门后面，出门清扫时门要开，回来时门要开，其余时间门要关，而任何一步出错都不能让它撞门。

- 可与内置 `roborock` 并存
- 暂停后继续原任务，而不是重新开始
- 原生支持「扫地机在门内，靠一扇 `cover` 出入」的部署
- 可对接自建服务器 [python-roborock/local_roborock_server](https://github.com/Python-roborock/local_roborock_server)

---

## 目录

1. [功能](#功能)
2. [和电动门配合](#和电动门配合)
3. [安装](#安装)
4. [连接方式](#连接方式)
5. [配置参数](#配置参数)
6. [实体](#实体)
7. [服务](#服务)
8. [配套蓝图](#配套蓝图)
9. [故障排查](#故障排查)
10. [已知限制](#已知限制)

---

## 功能

### 暂停与恢复

官方集成没有区分任务类型。暂停后点继续，有时会重新开始而不是接着扫。这个集成记录了暂停时的任务类型（全屋、划区、房间、回基站、建图），`vacuum.start` 会恢复原任务。也可以直接调用 `roborock_plus.resume_task`。

### `task_active`

`vacuum.*.state` 表达不了「任务还在不在」。暂停时它是 `paused`，但任务其实没结束；中途回充时它是 `charging`，但机器人还会再出来。

`binary_sensor.<robot>_task_active` 补上这个语义：

| 情况 | `vacuum.state` | `task_active` |
| --- | --- | --- |
| 正在清扫 | `cleaning` | `on` |
| 清扫中暂停 | `paused` | `on` |
| 中途回充 | `charging` | `on` |
| 任务结束回基站 | `returning` | `on` |
| 已结束 | `docked` / `charging` | `off` |

判断清扫是否真的在跑，用这个，不要看服务调用有没有报错。命令被服务器接受，不代表机器人动了。

### 电动门协同

见下一节。

### 危险区

原手画矩形 `safe_zone` 继续用于出库和关门，保留可视化编辑面板和出库点推算。新增门扇碰撞区由尺寸生成，独立显示，不覆盖原矩形，也不宣称升级了原关门区域算法。

### 卡困检测

`binary_sensor.<robot>_stuck`，依据位置长时间不动、任务仍在进行等信号判断。

### 地图与坐标

地图图片实体（图层可配），以及查询机器人位置、充电座位置的服务。

---

## 和电动门配合

### 场景

充电座在门内侧。机器人要出门清扫，门得开；扫完回来，门得开；其余时间门关着。这扇门在 HA 里是一个 `cover`。

难点不在开和关，而在：

- 门「正在开」和「已经全开」是两回事，机器人不能在门没开到位时出发
- 机器人出门后门要及时关，否则敞着几小时
- 机器人回程时门要开，否则它撞门
- 回程中它会暂停，而暂停的机器人看起来像「任务结束了」
- 任何一步没确认就不能继续

### 两种模式

配置项 `task_door_mode`：

| 模式 | 行为 | 适用 |
| --- | --- | --- |
| `hold_open` | 任务期间门一直开着，任务结束才关 | 门在室内，敞着无妨 |
| `after_exit` | 出门后关门；返航确认暂停后新读一次地图，安全才开门并确认全开后恢复，失败/未知/危险则告警保持 | 需要出门后关门；采用下述用户接受的读图假设 |

`after_exit` 是主要验证的模式，下面的时序都指它。

### 完整时序

```
1. 清扫命令进来
2. 开门 → 等确认全开
3. 受控出库：app_goto_target 到出库点
4. 等机器人报告 trip 结束，并确认在危险区外
5. 关门 → 等确认全闭
6. 下发清扫命令 → 等 task_active = on
7. 清扫中：机器人出区就关门；中途回充或洗抹布也走第 9 步返航检查
8. 任务结束，机器人回程
9. 回程需开门：暂停 → 等新的 paused 状态 → 主动新读一次地图 → 核验位置和几何
   安全且条件齐全：开门 → 确认全开 → 恢复；失败/未知/危险：held_at_door 并告警
10. 成功返航后按原任务完成/停靠规则收尾；若 held 则等待人工处理，不因坐标变化或 reset 自动解除，也不自动关门
```

门已确认全开且未处于人工保持时，无需重复开门。`resume_task` 只重试同一次受管返航的安全检查，不绕过位置限制；位置跳出危险区、恢复门磁或 reset 都不会自动解除 `held_at_door`。

### 配置门扇碰撞区（本地未发布）

本轮已本地实现停靠机身间隙标定（REQ-70..74），不再要求找出地图基站点在实物上的位置。新版停靠确认的坐标作为固定锚点；机器人清扫时移动，不会把门的模型一起移动。

在原车库选项的主页面填写物理参数；已有门实体、反馈和时间保留在高级设置。支持固定铰链且开角不超过 90° 的单扇/双扇平开门，以及固定顶铰链、不向侧面平移的上翻门。间隙标定仅适用于原始坐标对应已核对圆心、朝门侧外缘距离确实等于实际半径的圆形机身；不适用时不能用扩大直径或余量猜位置。

| 参数 | 怎么填写 |
| --- | --- |
| 机身靠门侧到柜门的间隙 | 机器人停靠时，从朝门侧实际机身边缘垂直量到关闭门板的柜内侧平面，单位 mm；旧的基站到门距离不能直接填入 |
| 门型、运动侧和铰链 | 按实际选择；只展示对应的门板尺寸 |
| 门宽和门板尺寸 | 单扇量铰链到最远门缘；双扇分别量取，不默认等宽；上翻量顶铰链到最远门缘 |
| 实际机身直径 | 已有值优先预填；没有可靠型号数据时留空实测，不猜通用直径 |
| 安全余量 | 已有值优先；首次建议 100mm，明确是待现场核对的工程初值，不是固件误差保证；包括测量、定位、门厚与铰链平面偏差 |
| 出库方向、横向偏移 | 地图上选择出库箭头，不手填角度；居中/0mm 只预填，核对后确认，偏心则在高级项填写相对停靠中心的偏移 |

门中心到停靠中心的法向距离＝间隙＋实际直径/2；安全余量仅参与碰撞扩张，不能用来移动门平面。未知实物尺寸保持空白，建议值不会自动变成已确认值；主界面最终集中核对，无需每个数值单独点确认。

确认步骤：

1. 保存物理参数草稿。Options 保存仍可能重载集成，未来请在没有活动任务时配置；当前本地实施不会操作 HA。
2. 机器人实际停靠且状态为充电/充电完成时打开原地图编辑器，自动新读原始 ROBOT_POSITION，并显示同一份响应生成的固定底图快照；不手填 X/Y，不用 charger 或浏览器缓存的普通地图替代。
3. 看白色机身圆圈核对中心与实际大小，选择地图出库箭头，确认居中或填写偏移；后端生成门线与危险区。
4. 青色为参考点/门线/箭头，橙黄色为门扫过范围，紫色为计入半径与余量后的中心禁入区，红色为原危险区；原红区须覆盖紫色区，停靠位置须通过碰撞检查。
5. 核对所有预填值、机身圆心/圆形适用性和现场安装，勾选确认再保存。只有保存成功才显示几何已确认；确认服务不重载、不移动设备。

候选、底图快照与预览草稿绑定，有效期最长 5 分钟；离座、换图、相关配置变化或重新读取会撤销旧草稿。快照未加载成功、损坏或版本不匹配时无法确认。修改参数、箭头或偏移会清除现场确认；迟到图片和预览响应不能覆盖新预览。新开编辑器或读候选本身不会删除仍然有效的已提交校准。

新版确认保存固定停靠中心、方向/偏移、版本和底图快照编号，不保存整张图片。旧基站距离与旧确认保留，但不能授权新版返航；包括已有 schema=2 但没有快照编号的确认，也须重新读图核对一次。旧基站距离还须重测机身间隙。正常新版确认可跨重载保留；换门、反馈配置、地图或测量基准变化仍会失效。

如果 Zones 提示“重新核对”，请等机器人实际停靠，在 Zones 重新读取，核对机身圆圈、出柜方向和防撞预览，再确认保存一次。已有尺寸和红框可继续使用。需要开门返航时，自动流程与 HA 的“回基站”都检查当前楼层、门口墙格及暂停后的位置。柜门固定在核对过的位置。机器人中心到门扇活动范围的最短距离必须大于机身半径加配置的安全余量，等于边界也保持暂停。基站图标单独漂移不会改变这个距离或阻止返航。地图无法核实时保持暂停，门磁确认全开后才继续返航。

回程顺序保持：确认新的 paused → 独立新读一次地图 → 检查已确认固定几何和当前坐标 → 安全才开门 → 确认全开 → app_resume。危险、读图失败、缺坐标、几何失效或上下文撤销均 held，不自动 goto 或重试。相切也属于危险，held 后需要人工明确继续，且仍重查条件。真实推送可撤销许可，不能冒充暂停确认；地图/配置变回旧值不能复活许可，离座推送也会撤销旧停靠豁免。

上述流程继续采用用户接受的设计假设：暂停确认后新请求得到的地图位置是最终停止位置。它不是已验证的固件采样保证；没有可信源位置时间。`ready` 只代表几何已确认，不能单独授权开门。

原 safe_zone、受控出库和关门算法不在本轮改变范围。未来部署须单独授权；回滚需恢复匹配版本的代码/前端及配置、确认记录备份，不删除 Store，写 HA 与重启分别授权。详见[核对清单](docs/garage-control-checklist.md)。

### 门的反馈来源

`open_source` / `close_source` 三选一：

| 类型 | 说明 | 可靠性 |
| --- | --- | --- |
| `contact` | 门磁 `binary_sensor` | 最好，物理确认 |
| `position` | `cover` 的 `current_position` | 次之，可能不准 |
| `timed` | 按行程时间估算 | 最差，前两者都不可用时才用 |

极性必须自己填。同样表示「全开」，有的门磁报 `on`，有的报 `off`。`open_contact_state` / `close_contact_state` 就是填「这个状态代表到位」。填反的后果是集成把开着的门当成关着。

### 出库方向

`controlled_exit_direction: auto` 取「充电座到危险区中心」的主轴，不取最近的边。

实测几何：

| 边 | 充电座到该边的距离 |
| --- | --- |
| -X | 699 mm |
| +X | 373 mm |
| -Y | 1316 mm（真实出库方向） |
| +Y | 325 mm |

按最近的边会推出 +X 或 +Y，把机器人推向旁边那扇门。可以手动指定方向。

### 相关实体

| 实体 | 用途 |
| --- | --- |
| `binary_sensor.<robot>_garage_fully_open_confirmed` | 门确认全开 |
| `binary_sensor.<robot>_garage_fully_closed_confirmed` | 门确认全闭 |
| `binary_sensor.<robot>_garage_control_problem` | 有故障 |
| `sensor.<robot>_garage_control_phase` | 当前阶段 |
| `binary_sensor.<robot>_in_danger_zone` | 在危险区内 |
| `binary_sensor.<robot>_outside_danger_zone` | 在危险区外 |

排查问题先看 `garage_control_phase` 和 `garage_control_problem` 的 `reason` 属性。

> 实体 ID 里带有 garage 字样，是历史命名，未随文档改动。

---

## 安装

### HACS

1. HACS → 自定义存储库 → 添加 `https://github.com/kaattz/roborock_plus`，类别选「集成」
2. 搜索 `Roborock Plus` 安装
3. 重启 Home Assistant
4. 设置 → 设备与服务 → 添加集成 → Roborock Plus

### 手动

```bash
cd /config
git clone https://github.com/kaattz/roborock_plus.git tmp
cp -r tmp/custom_components/roborock_plus custom_components/
rm -rf tmp
```

重启 Home Assistant。

蓝图不随 HACS 更新，需单独下载，见[配套蓝图](#配套蓝图)。

### 与内置 roborock 并存

可以。两者 domain 不同，实体不冲突。但若两套同时登录同一账号，云端请求会翻倍。

---

## 连接方式

### 云端

安装时选区域（`auto` / `us` / `eu` / `ru` / `cn`），用 Roborock App 的邮箱登录，填收到的验证码。

### 自建服务器

配置时区域选 **Manual**，填服务器地址。配合 [local_roborock_server](https://github.com/Python-roborock/local_roborock_server)：

| 方面 | 云端 | 自建 |
| --- | --- | --- |
| 状态延迟 | 数秒到十几秒 | 亚秒级 |
| 位置采样 | 稀疏，约 30 秒一次丢包 | 密集 |
| 门控可靠性 | 时序判断容易落在采样间隙 | 明显更稳 |
| 隐私 | 数据经厂商服务器 | 局域网内 |

门控更依赖采样密度。判断「是否已出区」「是否已停止」都看状态采样；云端每 30 秒左右有一段约 1.2 秒的丢包，正好落在关键判断上时集成会保守处理（不关门、继续等），代价是延后，不是误动作。

本地状态轮询间隔可配，1–60 秒，默认 1 秒。

---

## 配置参数

配置分两层。

### 集成选项

设置 → 设备与服务 → Roborock Plus → 配置：

| 参数 | 说明 |
| --- | --- |
| 地图可绘制元素 | 路径、充电座、禁区、障碍物、虚拟墙等图层开关 |
| 本地状态轮询间隔 | 1–60 秒，默认 1 |

### 门绑定

选一台机器人后分三步填写。

#### 第一步：门与来源

| 参数 | 键 | 说明 |
| --- | --- | --- |
| 启用门控 | `enabled` | 总开关，默认关 |
| 受控门 cover 实体 | `cover_entity_id` | 那扇电动门 |
| 任务期间门的模式 | `task_door_mode` | `hold_open` 或 `after_exit` |
| 全开判断来源 | `open_source` | `contact` / `position` / `timed` |
| 全闭判断来源 | `close_source` | 同上 |
| 家庭关闭许可 | `close_permission_entity` | 可选；关掉它集成就不会关门 |

#### 第二步：来源反馈

仅当选了 `contact` 或 `position` 时显示。

| 参数 | 键 | 说明 |
| --- | --- | --- |
| 全开门磁 | `open_contact` | 代表门已全开的 `binary_sensor` |
| 全闭门磁 | `close_contact` | 代表门已全闭的 `binary_sensor` |
| 全开到位值 | `open_contact_state` | 该门磁在全开时报 `on` 还是 `off` |
| 全闭到位值 | `close_contact_state` | 同上 |
| 位置反馈类型 | `position_kind` | `measured` 或 `estimated` |
| 全开位置阈值 | `open_position` | 0–100 |
| 全闭位置阈值 | `close_position` | 0–100 |

#### 第三步：时间与安全确认

| 参数 | 键 | 范围 | 说明 |
| --- | --- | --- | --- |
| 开门行程时间 | `open_travel_seconds` | 1–600 | 仅 `timed` 模式使用 |
| 关门行程时间 | `close_travel_seconds` | 1–600 | 同上 |
| 行程余量 | `travel_margin_seconds` | 0–120 | 加在行程时间上 |
| 门磁稳定时间 | `contact_settle_seconds` | 0–60 | 门磁是锁存开关，通常填 0 |
| 位置稳定时间 | `position_settle_seconds` | 0–60 | 位置读数需持续多久才认 |
| 门动作超时 | `operation_timeout_seconds` | 1–1800 | 一次开门或关门最多等多久 |
| 停靠稳定时间 | `dock_settle_seconds` | 1–300 | 判断已停靠需稳定多久 |
| 接受估算位置的风险 | `allow_estimated` | 布尔 | 用 `estimated` 时必须勾 |
| 确认门控权已交接 | `handover_confirmed` | 布尔 | 从旧自动化接管时必须勾 |
| 清扫前受控出库 | `controlled_exit_enabled` | 布尔 | 见下 |
| 出库到达超时 | `controlled_exit_timeout_seconds` | 10–300 | 默认 120 |
| 出库方向 | `controlled_exit_direction` | 五选一 | `auto` / `north` / `south` / `east` / `west` |
| 出库距离 | `controlled_exit_distance_mm` | 1–65535 | 超出危险区边界多少毫米，默认 623 |

### 出库距离的含义

存的是从危险区边界往外多少毫米，不是从充电座算。安全规则约束的是机器人离门多远，也就是离区界多远；「从充电座前进多少」是同一趟行程的另一种说法，界面换算显示，不存储。

填 100 就是走到区外 100mm 处。到达判断以机器人报告 trip 结束为准，坐标只做事后校核（属性 `controlled_exit_arrival_offset_mm` 记录实际差多少）。这样填多少就走多少，不会被容差吃掉。

---

## 实体

以 `vacuum.g20s_ultra` 为例，前缀 `g20s_ultra`。

### 主要实体

| 实体 | 说明 |
| --- | --- |
| `vacuum.<robot>` | 扫地机主体 |
| `binary_sensor.<robot>_task_active` | 任务是否还在进行（暂停也算） |
| `binary_sensor.<robot>_in_cleaning` | 是否在清扫 |
| `binary_sensor.<robot>_stuck` | 是否卡住 |
| `binary_sensor.<robot>_in_danger_zone` | 在危险区内 |
| `binary_sensor.<robot>_outside_danger_zone` | 在危险区外 |
| `binary_sensor.<robot>_garage_fully_open_confirmed` | 门确认全开 |
| `binary_sensor.<robot>_garage_fully_closed_confirmed` | 门确认全闭 |
| `binary_sensor.<robot>_garage_control_problem` | 门控故障 |
| `sensor.<robot>_garage_control_phase` | 门控阶段 |
| `image.<robot>_map` | 地图 |
| `select.*` / `switch.*` / `number.*` / `button.*` | 设置与动作 |

### 阶段取值

| 值 | 含义 |
| --- | --- |
| `idle` | 空闲，门不归集成管 |
| `opening` | 正在开门 |
| `outside` | 机器人在门外 |
| `controlled_exit` | 受控出库中 |
| `closing` | 正在关门 |
| `closed_outside` | 机器人在外，门已关 |
| `pausing_return` | 回程中，正在暂停 |
| `held_at_door` | 安全条件未满足，停住告警，等待人工处理 |
| `resuming_return` | 门已开，正在恢复回程 |
| `blocked` | 被故障挡住，看 `reason` |

---

## 服务

| 服务 | 说明 |
| --- | --- |
| `roborock_plus.resume_task` | 继续被暂停的任务；held 时仅重试同次受管返航的完整检查，不强制放行 |
| `roborock_plus.get_maps` | 地图列表 |
| `roborock_plus.get_vacuum_current_position` | 机器人当前坐标 |
| `roborock_plus.get_dock_position` | 充电座坐标 |
| `roborock_plus.set_vacuum_goto_position` | 指定 goto 目标 |
| `roborock_plus.get_safe_zone` | 读取危险区 |
| `roborock_plus.get_safe_zone_suggestion` | 推算建议危险区 |
| `roborock_plus.set_safe_zone` | 写入危险区 |
| `roborock_plus.clear_safe_zone` | 清除危险区 |
| `roborock_plus.confirm_door_sweep` | 校验并保存几何确认，不移动门或机器人 |
| `roborock_plus.request_garage_open` | 请求开门 |
| `roborock_plus.request_garage_close` | 请求关门 |
| `roborock_plus.reset_garage_control` | 重查门控状态；不解除回程安全保持、不发动作 |
| `roborock_plus.start_garage_cleaning_stage` | 多阶段清扫的段启动 |

在 Roborock Plus Zones 里编辑红框时，请选择当前机器人的地图并加载底图。切换地图或另一页面已经保存过红框时，请重新加载并框选。直接调用 `set_safe_zone` 或 `clear_safe_zone` 的脚本，需在服务数据里增加 `coordinate_space: vacuum`，表示按机器人原始地图坐标管理该区域。已有红框会原样保留。若曾在其他底图上框选，请切回正确地图核对。

清扫中可以保存地图显示设置。需要重载的普通设置会在车库任务结束并安全空闲后生效，期间继续监控当前任务的返航和关门。

---

## 配套蓝图

蓝图不随 HACS 更新，需要单独导入。Home Assistant 的蓝图界面可以直接从 URL 导入：

1. 设置 → 自动化与场景 → 蓝图
2. 右下角「导入蓝图」
3. 粘贴下面的地址，确认

扫地机分区定时清扫：

```
https://raw.githubusercontent.com/kaattz/roborock_plus/main/blueprints/%E6%89%AB%E5%9C%B0%E6%9C%BA%E5%88%86%E5%8C%BA%E5%AE%9A%E6%97%B6%E6%B8%85%E6%89%AB.yaml
```

多阶段清扫：

```
https://raw.githubusercontent.com/kaattz/roborock_plus/main/blueprints/%E5%A4%9A%E9%98%B6%E6%AE%B5%E6%B8%85%E6%89%AB.yaml
```

导入后 HA 会把它存在 `blueprints/automation/` 下的一个子目录里，子目录名取自导入地址的
GitHub 账号（`kaattz`）。这个名字不影响使用，蓝图按文件名区分。界面上能直接看到。

地址用的是 `raw.githubusercontent.com`，不是 GitHub 的文件页面。文件页面的 HTML 不是蓝图，导入会失败。

若 HA 无法访问外网，改成手动放置：把这两个文件放进 `blueprints/automation/` 下的任意子目录，
再重载蓝图。放好后的相对路径要写进自动化的 `use_blueprint.path`。

- [`blueprints/扫地机分区定时清扫.yaml`](blueprints/扫地机分区定时清扫.yaml)
- [`blueprints/多阶段清扫.yaml`](blueprints/多阶段清扫.yaml)

### 扫地机分区定时清扫

按房间清扫，支持有人跳过、门磁检查、失败重试、全程通知。

#### 参数

| 参数 | 键 | 默认 | 说明 |
| --- | --- | --- | --- |
| 扫地机 | `vacuum_entity` | — | 只选这一个，其余实体从设备自动推导 |
| 何时清扫 | `my_trigger` | — | 自定义触发器 |
| 区域 | `areas` | — | HA 区域，可多选 |
| 意图 | `cleaning_mode` | 扫拖一体 | 仅扫地 / 扫拖一体 / 仅拖地 |
| 拖地强度 | `mop_intensity` | `medium` | 仅扫地时忽略，强制 `off` |
| 拖地模式 | `mop_route` | `standard` | 走几遍的路线 |
| 人体传感器 | `presence_sensors` | `[]` | 留空＝不检查 |
| 门磁 | `door_sensors` | `[]` | 留空＝不检查；填了就必须都开着才扫 |
| 门开状态 | `door_open_state` | `on` | 门磁开门时报什么；反极性填 `off` |
| 重试窗口 | `retry_window_minutes` | 30 | 人体和门磁共用；0＝只试一次 |
| 重试间隔 | `retry_interval_minutes` | 5 | 窗口 ÷ 间隔 = 尝试次数 |
| 信息发送 | `notify_script` | `script.alert_notify` | 脚本需接收 `title` / `message` / `level` |
| 开始时通知 | `notify_on_start` | `true` | |
| 跳过时通知 | `notify_on_skip` | `true` | 建议开着，否则点了没反应看不出原因 |

#### 通知

| 时机 | level | 标题 |
| --- | --- | --- |
| 配置错误 | warning | 找不到设备实体 |
| 开始 | info | 已开始清扫 |
| 跳过 | info | 本轮跳过（附原因） |
| 完成 | info | 已完成（附用时） |
| 中断 | critical | 清扫中断（离线或报错） |
| 超时 | warning | 清扫超时（8 小时） |
| 异常结束 | warning | 清扫异常结束（任务结束 120 秒后仍没回基站） |
| 未执行 | warning | 定时清扫未执行（整轮从未启动过清扫） |

「已完成」与「异常结束」的判据是**任务结束后再等最多 120 秒**看机器人有没有回基站，
不是在任务结束的那一刻采一次状态：实测 `task_active` 会比 `vacuum` 早 4～11 秒变 off，
采在那个窗口里会把正常结束报成异常。「未执行」看的是本轮有没有真的启动过清扫
（`clean_started`），不是「此刻任务在不在跑」——后者在每次正常扫完之后也成立。

#### 示例

```yaml
- id: '1794200000001'
  alias: 主卧打扫任务
  use_blueprint:
    path: kaattz/扫地机分区定时清扫.yaml
    input:
      vacuum_entity: vacuum.your_robot
      areas: [master_bedroom]
      cleaning_mode: 仅扫地
      presence_sensors: []
      door_sensors: [binary_sensor.master_bedroom_door]
      door_open_state: 'on'
      my_trigger:
      - trigger: time
        at: '10:00:00'
        weekday: [tue, thu, sat]
```

#### 通知脚本接口

蓝图调用时传三个参数：

```yaml
data:
  level: info | warning | critical
  title: 标题
  message: 正文
```

自己写一个接收这三个参数的脚本即可：

```yaml
alert_notify:
  alias: alert_notify
  mode: parallel
  fields:
    title: {required: true, selector: {text: {}}}
    message: {required: true, selector: {text: {}}}
    level:
      default: info
      selector:
        select: {options: [info, warning, critical]}
  sequence:
  - action: persistent_notification.create
    data:
      title: '{{ title }}'
      message: '{{ message }}'
  - action: notify.mobile_app_your_phone
    data:
      title: '{{ title }}'
      message: '{{ message }}'
```

### 多阶段清扫

`blueprints/多阶段清扫.yaml`

把一个清扫拆成多段（例如先扫后拖），每段经过同一套门互锁，确认本段成功后才启动下一段。人工中断、失败或超时都会停止后续。

| 参数 | 说明 |
| --- | --- |
| 扫地机 | |
| 分段传感器 | 区分阶段的实体 |
| 清扫阶段列表 | 每段的目标与模式 |
| 阶段超时 | 每段最多等多久 |

### 这套东西怎么配合

| 谁 | 管什么 |
| --- | --- |
| 集成 | 门和机器人的时序、互锁、每一步的确认。不管什么时候该扫 |
| 蓝图 | 什么时候扫、扫哪个房间、有人要不要跳过、失败怎么重试、通知发给谁 |
| 自动化 | 家庭策略：周几几点、什么事件触发、谁收到消息 |

集成负责不出事故，蓝图负责按你的意愿做事。在自动化里自己写开门关门就绕过了互锁。

---

## 故障排查

先看两个：

```yaml
sensor.<robot>_garage_control_phase        # 当前阶段
binary_sensor.<robot>_garage_control_problem   # 有无故障，reason 属性说明原因
```

### 常见 reason

| reason | 含义 | 处理 |
| --- | --- | --- |
| `duplicate_binding` | 门被另一个已失效的集成实例占着 | 重启 Home Assistant |
| `pause_not_observed` | 暂停命令发了但状态没确认 | 检查网络或采样；机器人可能停着，需人工恢复 |
| `geometry_unconfirmed` | 门扇几何未配置或未确认 | 填写尺寸并现场核对预览；确认不解除位置限制 |
| `position_unverifiable` | 本次独立读图或位置/地图关联未满足检查条件 | 保持暂停并检查来源；人工继续仍须重新读图和完整检查，不直接放行 |
| `position_timeout` | 未在时限内取得所需位置证据 | 保持停止，检查来源和现场位置 |
| `robot_in_door_sweep` | 机身与门运动范围相交或相切 | 现场排除碰撞后再处理，不直接驱动门 |
| `resume_not_observed` | 恢复后未观察到原返航 | 检查设备状态，不自动重复恢复 |
| `return_continue_required` / `return_context_lost` | 需要人工继续或原返航归属丢失 | 核对现场和任务，不重放旧命令 |
| `open_not_confirmed` | 门没在超时内确认全开 | 检查门磁极性、行程时间、门是否卡住 |
| `close_not_confirmed` | 门没确认全闭 | 同上 |
| `controlled_exit_failed` | 受控出库没在超时内完成 | 检查出库点是否可达 |
| `estimated_risk_not_accepted` | 用了估算位置但没勾风险确认 | 回配置勾上，或改用 `contact` |
| `handover_required` | 从旧自动化接管但没确认交接 | 回配置勾上 |

### 点了没反应

按顺序查：

1. `binary_sensor.<robot>_task_active` 是否为 `on`——已经有任务在跑，`mode: single` 会丢弃新请求
2. `sensor.<robot>_garage_control_phase` 是否为 `blocked`——看 `reason`
3. 自动化的 `current` 属性是否大于 0——蓝图可能在重试循环里（有人、门没开、机器人忙）
4. 有没有收到「本轮跳过」通知——蓝图会写明原因

### 门开了但机器人不走

- 检查 `binary_sensor.<robot>_garage_fully_open_confirmed` 是否为 `on`
- 状态是 `unknown` 说明门磁读不到：未接线、极性填反，或实体不可用

---

## 已知限制

- 只支持 V1 协议。Q7、Q10、A01 等新协议型号不在范围
- 一扇门只能绑一台机器人；多台共用一扇门不支持，但可以分别绑不同的门
- 原 `safe_zone` 是矩形；新增门扇足迹独立生成，不改变原区域判定
- 地图请求走服务器；自动回程采用用户接受的“新鲜 paused 确认后单次新请求响应即停车点”假设，尚无独立固件采样保证；自建服务器本身不提供该保证
- 受控出库依赖 `app_goto_target`，机器人必须在基站上
- 蓝图在重试窗口内条件满足就自动开始；条件始终不满足时只发一条失败通知

---

## 致谢

基于 Home Assistant 官方 `roborock` 集成演化。地图解析使用 `vacuum-map-parser-roborock`，设备通信使用 `python-roborock`。
