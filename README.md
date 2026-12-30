# Roborock Plus

[![HACS](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz/)

当前版本 **[v0.16.0](https://github.com/kaattz/roborock_plus/releases/tag/v0.16.0)** · [中文更新记录](CHANGELOG.md)

**从 v0.15.0 升级**　最低支持 Home Assistant 2026.8.0，无需迁移配置，已有有效 v3 标定可继续使用。启用柜门控制后，中途补电或基站服务期间失去全开确认，集成会请求暂停并告警，不会自动重开门。重启、重载或从 App 启动清扫后，若门未确认全开且无法确认机器人在柜外，也可能触发保护暂停。HACS 不会更新蓝图和本地告警自动化，请按需参照[升级说明](CHANGELOG.md)单独更新。

**从 v0.14.x 升级**　自建服务器上的 V1 扫地机在清扫时可独立更新防撞坐标。已有有效标定可继续使用。使用分区定时清扫的用户请[单独更新蓝图](#配套蓝图)，以接收「清扫结果待确认」提醒。

**从 v0.13.0 或更早版本升级**　已开启「清扫前受控出库」的 G20S Ultra 在普通固定柜门模式下改用遥控离座。请先核对[离座条件与关门流程](#清扫与返航流程)。使用分区定时清扫的用户需[单独更新蓝图](#配套蓝图)。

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

`task_active` 表示任务仍在进行。判断是否已经开扫，还要检查设备状态。遥控离座和准备拖布时也可能已有任务。

### 电动门协同

见下一节。

### 危险区

Zones 根据门板、机身尺寸和实测间隙生成门扇活动范围。已标定的普通 v3 柜门按这个范围检查关门净空。原有矩形 `safe_zone` 继续保留，供使用矩形区域的配置和实体使用。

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
| `after_exit` | 清扫过程中确认净空后关门。返航需要开门时，先确认暂停并检查位置，门全开后才继续 | 需要出门后关门 |

`after_exit` 是主要验证的模式，下面的时序都指它。

### 清扫与返航流程

以下以普通 v3 固定柜门、双门磁和 `after_exit` 为例。自动关门需要门体支持停止动作。

1. **确认停靠。** 启用受控出库的 G20S Ultra（`roborock.vacuum.a143`）在新发起全屋、房间、划区或定点清扫时，先核对稳定充电、任务状态、楼层、门磁和固定标定。手动抱回基站后，地图缺少机身坐标或保留旧位置不会单独阻止这一步。
2. **开门并离座。** 独立的全开、全闭门磁确认门已全开后，集成只发送一次 `app_rc_start`，由机器自行离座。它不发送前进指令，也不按原出库距离补走。离座时允许地图编号短暂缺失，但必须在原超时内恢复原地图。确认设备退出遥控、连续两次报告空闲且门仍全开后，才下发清扫命令。其他机型沿用原有出库方式。
3. **清扫中检查关门。** 用同一帧的机身和基站坐标计算相对位置，同时检查原始机身位置。两种判断都须确认机身越过门扇范围。取较小的安全净空，至少 1.5 米并持续 15 秒才允许关门。地图失效、标定改变或基站标记突然跳变会中断计时。
4. **关门途中继续检查。** 净空低于 0.8 米、机器人折返或位置失效会触发停门和暂停保护。全闭须由门磁确认。仅有停止命令回执无法证明门扇已停稳。
5. **返航与收尾。** 回站需要开门时，先确认机器人暂停，再读取地图并核对通行条件。确认全开后才恢复返航。中途回站拆卸拖布后继续清扫会重新检查关门条件。任务结束回站后，至少稳定充电 30 秒并通过停靠净空检查才自动关门。

门已确认全开且未处于人工保持时，无需重复开门。`resume_task` 只重试同一次受管返航的安全检查，不绕过位置限制；恢复门磁或移动机器人不会自动解除 `held_at_door`。人工送回基座后，从故障与本次连续无任务充电两者中较晚的时间算起，等满 `dock_settle_seconds`，再显式调用 `reset_garage_control`。支持短出库的普通 v3 固定柜门只核验保存的标定，其他配置仍须核验停靠净空。后续出柜和关门继续执行原有检查。

### 重启、外部任务和基站服务

只有启用了柜门绑定的 V1 设备才有这项保护。未绑定设备仍可运行例程。绑定初始化失败时，清扫、例程和回座等移动入口会被拦截，请先处理配置告警。

- 从 App 或机身启动的任务不会自动取得开门或恢复权限。门未确认全开时，可信坐标显示机器人在柜外清扫，集成只告警。无法证明在柜外时，集成会请求暂停。
- 仅重启或重载后首次发现正在清扫且位置不明时，先告警并给一次 2.5 秒读图窗口。自建服务器复用快速坐标通道，按 v3 标定核对同帧相对位置。官方云仍受原采样限制。窗口到期仍无法核实就请求暂停。已确认柜外后，同层连续清扫短暂缺图时保持告警，最多等 6 秒。重复缺图不会延长等待。已确认进入危险区、刚离座或正在返航时不等待读图。
- 回洗、集尘、拆装拖布或任务中补电时，门失去全开确认会触发保护暂停。若未确认停稳，首次再次运动且门未全开时会再尝试一次。不会自动重开或恢复。
- 更改启用的绑定前，请确认涉及新旧启用绑定的设备均已静止停靠、无任务和在途控制，柜门未运动。旧门离线时可禁用绑定或换成正常静止的新门。仅保存禁用草稿或同条目下未绑定的设备无需停靠。禁用后该设备失去集成门控保护。

**“请求暂停”不代表已经停稳。** HA 离线、设备失联或固件拒绝暂停时，机器人仍可能移动。请远离门口并核实现场。手机推送依赖配套的柜门告警自动化，集成自身提供问题实体和事件。

### 配置门扇碰撞区

在机器人停靠时测量机身到门板的间隙。保存标定后，门扇范围以已核对的停靠中心为基准。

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

1. 在没有活动任务时保存物理参数草稿。保存选项可能重载集成。
2. 机器人实际停靠且状态为充电/充电完成时打开原地图编辑器，自动新读原始 ROBOT_POSITION，并显示同一份响应生成的固定底图快照；不手填 X/Y，不用 charger 或浏览器缓存的普通地图替代。
3. 看白色机身圆圈核对中心与实际大小，选择地图出库箭头，确认居中或填写偏移；后端生成门线与危险区。
4. 核对门线、门扇活动范围、计入半径与余量后的禁入区以及停靠位置。保存无框候选只记录候选方案，不能直接启用自动通行。
5. 核对所有预填值、机身圆心/圆形适用性和现场安装，勾选确认再保存。只有保存成功才显示几何已确认；确认服务不重载、不移动设备。

候选、底图快照与预览草稿绑定，有效期最长 5 分钟；离座、换图、相关配置变化或重新读取会撤销旧草稿。快照未加载成功、损坏或版本不匹配时无法确认。修改参数、箭头或偏移会清除现场确认；迟到图片和预览响应不能覆盖新预览。新开编辑器或读候选本身不会删除仍然有效的已提交校准。

从 v0.13.0 升级时，有效的 v3 标定可继续使用。更早的 v2 记录通过核验后会自动升级。若 Zones 提示重新核对，请在实际停靠时重新读取地图，核对机身圆圈、门扇活动范围和出柜方向，再保存。移动基站或改变柜门安装位置后需要重新标定。

返航需要开门时，自动流程和 HA 的「回基站」都会检查当前楼层、暂停后的新地图和门扇净空。机身与门扇范围相切时也保持暂停。普通 v3 柜门的墙格变化只作诊断。地图无法核实或通行条件不满足时，机器人保持暂停并告警。

集成使用确认暂停后新请求返回的位置判断停车点。固件没有提供独立的采样时间保证。标定状态 `ready` 只能证明设置已确认。详见[核对清单](docs/garage-control-checklist.md)。

### 门的反馈来源

`open_source` / `close_source` 三选一：

| 类型 | 说明 | 可靠性 |
| --- | --- | --- |
| `contact` | 门磁 `binary_sensor` | 最好，物理确认 |
| `position` | `cover` 的 `current_position` | 次之，可能不准 |
| `timed` | 按行程时间估算 | 最差，前两者都不可用时才用 |

极性必须自己填。同样表示「全开」，有的门磁报 `on`，有的报 `off`。`open_contact_state` / `close_contact_state` 就是填「这个状态代表到位」。填反的后果是集成把开着的门当成关着。

### 出库方向

仅在按矩形危险区推算出库点时，`controlled_exit_direction: auto` 取充电座到危险区中心的主轴。G20S Ultra 的遥控离座不使用这个方向参数。

实测几何：

| 边 | 充电座到该边的距离 |
| --- | --- |
| -X | 699 mm |
| +X | 373 mm |
| -Y | 1316 mm（真实出库方向） |
| +Y | 325 mm |

按最近的边会推出 +X 或 +Y，把机器人推向旁边那扇门。可以手动指定方向。

### 相关实体

启用柜门绑定后，设备页会增加四个二值传感器和一个阶段传感器。下表的实体 ID 仅为示例，实际名称以 HA 设备页为准。

| 实体 | 用途 |
| --- | --- |
| `binary_sensor.<robot>_garage_fully_open_confirmed` | 门确认全开 |
| `binary_sensor.<robot>_garage_fully_closed_confirmed` | 门确认全闭 |
| `binary_sensor.<robot>_garage_passage_allowed` | 门的通行状态，仅供诊断，不授予运动权限 |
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

V1 本地状态轮询间隔可设为 1–60 秒，默认 5 秒。地图取图间隔单独设置。

使用快速坐标通道时，普通清扫的首张地图立即开始绘制。同一楼层后续绘图至少间隔 5 秒，等待期间只保留最新一帧。坐标更新独立于绘图，因此地图上的图标可能比位置传感器稍晚更新。

下载集成诊断可查看各设备最近 60 次地图请求的结果计数和分段耗时。`rpc_ms`、`coordinates_ms`、`render_ms` 分别表示取图、坐标解析和绘图耗时。各段只统计实际测得的值，未绘制的帧不会按 0 毫秒计算。诊断还包括柜门反馈、暂停时间、标定版本和卡困状态。

使用自建服务器且由集成管理柜门时，V1 扫地机的防撞判断无需等待地图绘制。关门前连续检查净空以及柜门关闭期间，面板可能暂时显示上一张地图，位置检查仍在继续。若地图取图间隔设为 1 秒，位置从请求发起时起有效 2 秒。重复地图不会延长有效期，关门途中位置失效仍会触发保护。

---

## 配置参数

配置分两层。

### 集成选项

设置 → 设备与服务 → Roborock Plus → 配置：

| 参数 | 说明 |
| --- | --- |
| 地图可绘制元素 | 路径、充电座、禁区、障碍物、虚拟墙等图层开关 |
| 本地状态轮询间隔 | 1–60 秒，默认 5 秒 |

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

按矩形危险区推算出库点时，距离从区域边界向外计算。按门扇模型推算时，使用已确认的出库方向和门扇防撞范围。实际到达取决于地图和机器人反馈。

若控制阶段实体显示 `controlled_exit_method: app_rc_start`，离座距离由设备决定。修改出库距离参数不会让机器额外前进。

---

## 实体

在「设置 → 设备与服务 → Roborock Plus」中打开设备页查看实体。下表按平台和功能列出，括号内的键方便核对源码。实体 ID 会受语言、设备名和用户重命名影响，编写自动化时请从 HA 复制实际 ID。

### V1 扫地机和基站

设备型号、启动时能读取的数据和可用功能决定实体清单。除下表标明默认禁用的项目外，集成默认启用已创建的实体。已有实体沿用 HA 中的启用设置。

| 平台 | 实体与条件 |
| --- | --- |
| `vacuum` | 扫地机主体，例如 `vacuum.g20s_ultra` |
| `sensor` 扫地机 | 状态（`status`）、电量、当前房间（`current_room`）、清扫进度、本次面积和时长、累计次数/面积/时长、上次清扫开始和结束时间、扫地机故障（`vacuum_error`） |
| `sensor` 基站与维护 | 基站故障（`dock_error`）、拖布烘干剩余时间，以及主刷、边刷、滤网、维护刷、滤水器和传感器的剩余维护时间 |
| `binary_sensor` 任务 | 任务进行中（`task_active`，含任务暂停期间）、清扫标志（`in_cleaning`）、充电、卡住（`stuck`） |
| `binary_sensor` 水箱与拖布 | 拖布烘干、拖布安装、水箱安装、缺水、污水箱满、清水箱空、清洁液耗尽 |
| `binary_sensor` 危险区 | 已配置矩形危险区（`has_danger_zone`）、在区内（`in_danger_zone`）、在区外（`outside_danger_zone`） |
| `binary_sensor` / `sensor` 柜门 | 仅启用绑定后提供全开确认、全闭确认、通行状态、门控故障及门控阶段，见[相关实体](#相关实体)。初始化失败时保留故障提示 |
| `image` | 每张已发现的地图一个图片实体，按地图名显示 |
| `select` | 拖地强度（`mop_intensity`）、拖地模式（`mop_mode`）、集尘模式、当前地图（`selected_map`） |
| `number` | 音量（`volume`） |
| `switch` | 童锁、状态指示灯、勿扰模式。错峰充电开关默认禁用 |
| `time` | 勿扰开始和结束时间。错峰充电开始和结束时间默认禁用 |
| `button` | 每条例程一个按钮。主刷、边刷、空气滤网、传感器的四个耗材复位按钮默认禁用 |

未设置矩形危险区时，区内和区外传感器均为 `off`。已设置但缺少可信位置时，两者都可能显示 `unknown`。不要据此推断关门安全。

### 其他协议

| 设备 | 可用实体 |
| --- | --- |
| B01 Q7 扫地机 | `vacuum` 主体，`select` 水量和清扫模式，`sensor` 状态、电量及主刷、边刷、滤网、传感器、拖布剩余时间 |
| B01 Q10 扫地机 | `vacuum` 主体，`select` 清扫模式，`button` 集尘，`sensor` 状态、电量、进度、本次和累计面积与时长、累计次数，以及主刷、边刷、滤网、传感器已用时间 |
| A01 Dyad 洗地机 | `sensor` 状态、电量、滤网和滚刷剩余寿命、故障、累计运行时间 |
| A01 Zeo 洗衣机 | `sensor` 状态、倒计时、洗涤剩余时间、故障、清洗后次数，`binary_sensor` 洗涤剂和柔顺剂不足，`select` 程序、模式、温度、烘干、脱水、漂洗和两种添加剂类型，`switch` 声音，`button` 开始、暂停和关机 |

### 阶段取值

| 值 | 含义 |
| --- | --- |
| `idle` | 空闲，门不归集成管 |
| `opening` | 正在开门 |
| `outside` | 机器人在门外 |
| `pausing_exit` | 出库暂停阶段（预留枚举值） |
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
| `roborock_plus.get_safe_zone_editor_context` | 读取 Zones 编辑器所需的地图、标定、当前位置和已保存的危险区 |
| `roborock_plus.get_safe_zone_suggestion` | 推算建议危险区 |
| `roborock_plus.set_safe_zone` | 写入危险区 |
| `roborock_plus.clear_safe_zone` | 清除危险区 |
| `roborock_plus.preview_door_sweep` | 根据停靠位置和已核对的方向预览防撞范围，不保存确认、不移动设备 |
| `roborock_plus.confirm_door_sweep` | 校验并保存几何确认，不移动门或机器人 |
| `roborock_plus.request_garage_open` | 请求开门 |
| `roborock_plus.request_garage_close` | 请求关门 |
| `roborock_plus.reset_garage_control` | 仅在无任务且稳定充电、双门磁确认门静止全开或全闭、通过标定或净空核验后解除保持，不发动作 |
| `roborock_plus.start_garage_cleaning_stage` | 按序应用本段设置，等待真实开扫、稳定回座及必要的关门完成后返回结果 |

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

导入时使用上面的原始 YAML 地址。两份蓝图类型不同，HA 会分别存放。若 HA 无法访问外网，请手动将文件放入对应目录的子目录，再重载蓝图。

| 蓝图文件 | HA 存放目录 | 使用入口 |
| --- | --- | --- |
| [扫地机分区定时清扫.yaml](blueprints/扫地机分区定时清扫.yaml) | `blueprints/automation/` | 创建自动化 |
| [多阶段清扫.yaml](blueprints/多阶段清扫.yaml) | `blueprints/script/` | 创建脚本 |

手写 YAML 时，`use_blueprint.path` 从对应目录下的子目录名开始。例如将多阶段清扫放在 `blueprints/script/kaattz/`，脚本里填写 `kaattz/多阶段清扫.yaml`。

### 扫地机分区定时清扫

若本轮清扫期间同一台扫地机的柜门控制故障传感器曾告警或不可用，即使回站时已恢复，蓝图也会提示「清扫结果待确认」。请查看清扫记录，确认是否有漏扫区域。

按房间清扫，支持有人跳过、门磁检查、失败重试和全程通知。蓝图通过同一设备的状态和任务传感器确认清扫开始。遥控离座和准备拖布期间不会发送开始通知。设备已离座却未确认开扫时，本轮不再重复发起任务。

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
| 信息发送 | `notify_script` | `""` | 留空跳过通知。配置的脚本需接收 `title` / `message` / `level` |
| 开始时通知 | `notify_on_start` | `true` | |
| 跳过时通知 | `notify_on_skip` | `true` | 建议开着，否则点了没反应看不出原因 |

#### 通知

| 时机 | level | 标题 |
| --- | --- | --- |
| 配置错误 | warning | 找不到设备实体 |
| 开始 | info | 已开始清扫 |
| 跳过 | info | 本轮跳过（附原因） |
| 完成 | info | 已完成（附用时） |
| 待确认 | warning | 清扫结果待确认 |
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

每段必须提供风机、水量和拖地路线设置，全屋清扫还需明确重复次数。服务按列表顺序发送设置，启动前再核验柜门全开。服务会等到机器人确实开始清扫、无任务稳定回座并完成必要的关门。门已全闭或未启用自动关门时无需再关一次。若家庭权限拒绝了本应执行的关门，本段失败。等待超时不会撤销仍在运行的安全监控。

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
| `controlled_exit_failed` | 离座过程未通过检查 | 核对门磁、原地图是否恢复和设备是否退出遥控。使用出库点的设备还需检查目标位置 |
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

- 柜门控制、Zones 地图标定和多阶段车库清扫仅支持 V1 扫地机。Q7、Q10 和 A01 设备提供的功能见[其他协议](#其他协议)。
- 一扇门只能绑一台机器人；多台共用一扇门不支持，但可以分别绑不同的门
- 基站相对位置判断只用于指定的清扫关门流程，无法修复地图旋转或机身自身的定位错误。
- 首次使用遥控离座时请在现场核对通道和转向空间。设备报告空闲无法直接证明车轮已经停稳。
- 分区清扫蓝图只在仍满足重试条件时继续尝试。

---

## 致谢

基于 Home Assistant 官方 `roborock` 集成演化。地图解析使用 `vacuum-map-parser-roborock`，设备通信使用 `python-roborock`。
