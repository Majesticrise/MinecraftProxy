# MinecraftProxy

Minecraft Java 版协议代理：在客户端与服务器之间做**字节透明转发**，同时旁路解析区块数据包，
把世界导出为**可直接被 Minecraft 加载**的 `.mca` 区域文件。

这是一个**独立程序**，直接 `python main.py` 运行即可，不需要安装、也不作为库被其它项目引用。

## 特性

| 能力 | 说明 |
|---|---|
| **字节透明** | 只解析数据副本，转发永远是原始字节切片；不会破坏压缩帧 |
| **版本自适应** | 从握手包读 `protocol_version`，精确 ID 表 → **运行时生成的精确表**（Prismarine protocol.json）→ 结构探测，**不硬编码包 ID** |
| **可加载的世界** | 方块状态 ID → 真实方块名（`Name` + `Properties`），并生成 `level.dat`（出生点 = 退出位置） |
| **真实生物群系** | 1.8 数字表 / 1.16 Registry Codec / 1.18+ `Registry Data` 动态注册表，逐版本识别 |
| **容器内容** | **打开过的**箱子/木桶/潜影盒/熔炉等，内容直接写进导出世界的方块实体；含 `Set Slot` 增量更新（拿取/放入也同步）与**双箱 27+27 拆分**（1.13+ 按方块属性精确判定左右半格；协议限制：服务器只在你打开时才下发内容）；内容**跨会话累积**（`containers.json`），下次会话重发同一区块不会把箱子变空 |
| **物品组件（1.20.5+）** | 按该版本 protocol.json 的类型树精确解析（含全部 50+ 种组件）；白名单组件（耐久/名称/lore/附魔/自定义数据等）转成磁盘 `components` 落盘，物品按 `DataVersion` 写 `count`+`components` 或 `Count`+`tag` |
| **地图画** | `Map Data` 包累积 128×128 色板，导出为 `data/map_<id>.dat`（用 `/give @s filled_map[minecraft:map_id=<id>]` 取出查看） |
| **实体快照** | 怪物/动物/矿车/掉落物/展示框（1.8+）：类型 + 坐标 + 朝向 + UUID + **装备（1.21.5+ 写 `equipment` 复合，更早是 `HandItems`/`ArmorItems`）+ 生物血量 + 展示框内容与朝向 + 速度（`Motion`）**，写入 1.17+ 的 `entities/` 区域文件；**掉落物带 `Item`、命名生物带 `CustomName`、`Invisible`/`Glowing`/`Silent`/`NoGravity` 按元数据还原、生物带 `PersistenceRequired`（导出后不会自然消失）、血量缺元数据时用属性包的 `max_health` 兜底**，同一世界多次会话按 UUID 合并累积；**村民带 `VillagerData`（职业/类型/等级）与交易 `Offers`（右键过的村民才拿得到）**；1.8–1.12.2 走旧版 `Spawn Mob` / `Spawn Object` / `Spawn Player` / `Entity Metadata` 布局；1.21.11（774）的 `LpVec3` 速度字段按 Wiki 定义精确解码（静止实体只占 1 字节 `0x00`） |
| **玩家背包 / 末影箱** | 捕获 `Set Player Inventory`（1.21.2+）与 window 0 的 `Set Slot`/`Window Items`，末影箱按 `Open Window` 标题识别；会话结束写 `playerdata/<uuid>.dat`（26.1+ 是 `players/data/<uuid>.dat`），含 `Inventory`/`EnderItems`/`Pos`/`Rotation`/`Dimension`，单机再写 `level.dat` 的 `Data.Player`（26.1+ 写 `singleplayer_uuid`） |
| **旧版内容还原** | 1.8–1.12.2 的数字物品 id（箱子/熔炉/展示框物品、潜影盒内嵌物品）与方块 metadata（朝向 / 开关 / 轴 / 等级 / 半格 / 双台阶 / 铁轨形状 / 按钮拉杆朝向 / 告示牌旋转等）在导出时还原为现代资源名与 `Properties`，门的上半朝向按相邻半块补齐；否则旧版世界里的楼梯、门、床、作物会全部退化为默认状态 |
| **一键自检** | `python main.py --doctor`：Python / 数据表 / 端口 / JDK / agent 逐项检查，问题截图即可求助 |
| **动态世界高度** | 主世界 24 节 / 下界末地 16 节 / 模组可更多，自动适配 |
| **多维度** | 主世界、下界、末地、以及模组自定义维度各自独立目录 |
| **多玩家安全** | 进程级共享锁，并发写同一区域文件不会损坏 |
| **光照保真** | `SkyLight` / `BlockLight` 写入对应 section；1.18+ 独立下发的 `Update Light` 包同样按节合并（区块已落盘则原子读改写补上） |
| **方块改动追平** | `Block Change` / `Multi Block Change` 逐格记录，区块未落盘并进内存、已落盘原子读改写，会话结束再兜底补写——导出的就是**退出那一刻**的方块状态 |
| **世界时间/难度** | `Update Time` / `Game State Change` / `Server Difficulty` 写进 `level.dat` 的 `DayTime` / `GameType` / `Difficulty`（26.1+ 按新布局拆到 `data/minecraft/*.dat`） |
| **双世界目录布局** | 26.1 把 `region/` 搬进 `dimensions/minecraft/overworld/`、`playerdata/` 搬进 `players/data/`、`data/map_N.dat` 搬进 `data/minecraft/maps/N.dat`，`level.dat` 里的世界生成设置/游戏规则/天气/时钟拆成 `data/minecraft/*.dat`。导出时**默认跟随服务端 DataVersion** 自动选择旧布局（≤26.0）或新布局（26.1+），也可用 `--world-layout old|new` 强制指定（换客户端版本加载时用） |
| **启动先选运行模式** | 交互启动时先问「代理 / 镜像」，再问本地地址与目标（镜像则问镜像端口）；`--mode proxy|mirror` 可直接指定，`--no-prompt` 时按默认值（proxy）走 |
| **方块实体更新** | 区块发出后改动的告示牌文字、置物架（Shelf，1.21.9，可放 3 格物品）等方块实体，由 `Block Entity Data` 包按坐标合并回区块（去重 / 缺 `id` 自动继承 / 按维度隔离），会话收尾兜底写盘 |
| **结构识别** | 服务器从不下发结构数据（`Map Chunk` 从 1.13 到 1.21 都没有结构字段），因此按「方块签名 + 聚类」在客户端侧推断村庄 / 要塞 / 林地府邸 / 试炼密室等 14 类结构（另识别地牢、紫水晶洞两个地物，只进 JSON），再按真实 1.21.10 的格式写回存档：`structures.starts`（键是**变体 ID**，带 `Children` jigsaw 片段）与 `structures.References`（**Compound**，`结构ID → LongArray`，x 低 32 位 / z 高 32 位）；同时输出 `structures.json` 便于外部工具读取。判定不成立就什么都不写（不伪造），置信度分 `high` / `medium` / `low`；坐标按变体分 `center` / `estimate` 两档（`type_trust` / `variant_trust`），每个实例带生效值 `origin_trust` 与三种候选坐标；写 NBT 前用旁路文件探路，保证 **JSON 必定随 NBT 一起产出**，且**报告跨会话累积**不覆盖；`--no-structures` 关闭，`--structures-nbt {off,starts,full}` 控制回填粒度 |
| **分阶段重发** | 服务器常把同一区块分批下发（先空壳、后补光照/方块实体）；只保留**完成度更高**的版本，覆盖写入时会把已捕获的容器内容重新合并进去，不会因「更完整版本到达」而丢箱子内容 |
| **免安装 exe / 自动构建** | GitHub Actions 自动构建 Windows onedir 免安装包（`MinecraftProxy.exe` + `_internal/`，**非单文件**）与 `mc-mirror-agent.jar`；打 `v*` tag 自动发布到 Release，用户无需装 Python |

## 支持的版本与服务端

### 客户端 / 服务端协议版本

从握手包读取 `protocol_version` 后自动适配，**无需任何配置**。
包 ID 采用三级策略：**内置精确表**（逐项核对）→ **运行时生成的精确表**
（自动下载该版本的 Prismarine protocol.json，覆盖 36 个正式版本）→ **结构探测**
（不依赖版本号，按负载二进制结构判断包身份）。

区块线格式分四个家族：`legacy`（1.8）、`mid`（1.9–1.12.2）、`flattened`（1.16–1.17）、`modern`（1.18+）。

| 游戏版本 | 协议号 | 区块抓取 | 包 ID 解析 | 状态 |
|---|---|---|---|---|
| 1.8 – 1.8.9 | 47 | ✅ legacy（含 Map Chunk Bulk） | 精确表 | 已专项测试 |
| 1.9 – 1.12.2 | 107 – 340 | ✅ mid（跨 long 位打包 + 包内方块实体 + 旧版实体包 + metadata 属性） | 结构探测 | 已专项测试 |
| **1.13 – 1.15.2** | **393 – 578** | **❌ 不支持** | 结构探测 | 区块格式未实现 |
| 1.16 – 1.16.5 | 735 – 754 | ✅ flattened（带 `groundUp`） | 754 精确表，其余探测 | 754 已专项测试 |
| 1.17 – 1.17.1 | 755 – 756 | ✅ flattened（`i64[]` 位图，无 `groundUp`） | 结构探测 | 已专项测试 |
| 1.18 – 1.18.2 | 757 – 758 | ✅ modern（含 `trustEdges`） | 758 精确表 | 已专项测试 |
| 1.19 – 1.21.4 | 759 – 769 | ✅ modern | 结构探测 | 已逐个回归 |
| 1.21.5 – 1.21.10 | 770 – 773 | ✅ modern | **773 精确表**，其余探测 | 773 已实战验证 |
| 1.21.11 | 774 | ✅ modern | 运行时精确表（1.21.11） | 已专项测试 |
| 26.1 – 26.1.2 | 775 | ✅ modern | 运行时精确表（26.1） | 已专项测试 |
| 26.2 | 776 | ✅ modern | 运行时精确表（26.1） | 已专项测试 |
| 26.3 | 777 | ✅ modern | 精确表 | 已专项测试 |

> **26.x 的数据来源说明**：PrismarineJS 目前只有 `26.1` 目录
> （`26.1.1` / `26.1.2` / `26.2` / `26.3` 均无独立目录），
> 因此 775 / 776 / 777 的方块表与 `protocol.json` 统一取 `26.1`。
> 若目标服是更新版本且服务端增删了方块，用 `--block-map` 指定该版本的
> `blocks.json` 最稳妥。

> **关于 1.18 – 1.21.4 的版本差异**（2026-11-29 逐版本核实并修复）：
> 这段版本有 4 处编码细节随版本变化，任一处理错都会让**整块区块解析失败**：
>
> | 版本 | 协议 | 光照前 `trustEdges` | 高度图 NBT | 方块实体 NBT |
> |---|---|---|---|---|
> | 1.18 – 1.19.4 | 757 – 762 | **有** | 具名 | 具名 |
> | 1.20 | 763 | 无 | 具名 | 具名 |
> | 1.20.2 – 1.21.4 | 764 – 769 | 无 | **匿名** | **匿名** |
>
> 「具名」= `type + name + value`，「匿名」= `type + value`（无名字）。
> 详见 `core/chunk_format.py` 顶部的 `TRUST_EDGES_MAX_PROTOCOL` /
> `HEIGHTMAP_ANON_MIN_PROTOCOL` / `BLOCK_ENTITY_ANON_MIN_PROTOCOL`，
> 以及回归测试 `tests/version_encoding_test.py`。

> **关于 1.16 / 1.17**：这两个版本的区块包内 `blockEntities` 是
> **纯具名 NBT 数组**（每个 NBT 自带 `id`/`x`/`y`/`z`），
> 与 1.18+ 的 `chunkBlockEntity`（packed_xz + y + type + NBT）结构不同。

> **关于 1.9 – 1.12.2**：这段的区块包是「1.8 的数字方块 ID + 现代的调色板位打包」
> 混合格式——位打包**跨 long 边界**（与现代格式不同）、光照内嵌在每节之后、
> 方块实体直接跟在区块包里。数字 ID 经内置对照表归一化为现代方块名后写入
> 世界（与 1.8 同一策略），含 1.9/1.10 未命名空间化方块实体 id 的规整；
> metadata 里的朝向/开关/轴等语义会还原成现代 `Properties`，方块实体与
> 实体里的数字物品 id 会转成资源名（`Items`/`HandItems` 等），旧版实体包
> （`Spawn Mob`/`Spawn Object`/`Spawn Player`/`Entity Metadata`）同样捕获。
> 门的上半在 1.12 不记录朝向，导出时按下方半块补齐（跨 section 也可）。
> 属性还原是**近似**的：楼梯的 `shape`（内外角）、栅栏/玻璃板/藤蔓的邻居
> 连接位在 1.12 不存 metadata，保持注册表默认值（`waterlogged=false`、连接位
> `false`）；1.8 的门 metadata 语义与 1.9+ 不同，按 1.9+ 解释。缺省与非法
> 属性一律回退到注册表声明的默认状态（`defaultState`），不会带出
> `waterlogged=true` / `lit=true` / `powered=true`。
>
> **关于 1.13 – 1.15.2**：这段的区块包结构与上述又不同（「直接数组 + 平铺数据」
> 过渡格式），目前没有对应的解析器，区块会**解析失败但不影响转发**
> （客户端仍能正常游戏）。

#### 跨版本插件（ViaVersion / ViaBackwards / ViaFabric）

这类插件**只翻译包 ID 与连接状态机，不翻译区块负载**。实测一个「协议 773」的连接里，
包 ID 是标准 1.21.9 的（`map_chunk=0x2C`），但区块负载仍是旧核心格式：
**16 节（世界高度 256）**、section 内无 `fluid_count`、数据数组无长度前缀。

因此本程序**不按协议号硬套布局**，而是用「必须精确消费全部字节」反推真实 section 布局
（`chunk_format._parse_sections_adaptive`），并据此校正世界高度
（实际 16 节时把最低节 Y 归零，否则整列方块会上下错位 64 格）。

结构探测能识别的包（仅这些，其余包照常转发）：
压缩阈值、区块数据、光照更新、方块实体、状态切换（Login / Configuration / Play）、Join Game 维度。

### 服务端

| 服务端 | 支持 | 说明 |
|---|---|---|
| Vanilla（`online-mode=false`） | ✅ | 主要目标场景 |
| Paper / Spigot / Purpur 等 Bukkit 系 | ✅ | 协议与 Vanilla 一致 |
| Fabric / Forge / NeoForge 模组服 | ✅ | 自定义维度会各自建目录 |
| BungeeCord / Velocity（传统转发） | ✅ | 握手 host 里的 `\0IP\0UUID\0属性` 后缀被完整保留 |
| **Vanilla `online-mode=true`** | **⚠️** | 字节代理无法解密 AES 流量；**检测到 `Encryption Request` 后会明确提示安装 mc-mirror-agent**（见下节），转发不受影响 |

> 离线模式（`online-mode=false`）服务器**无需任何额外组件**，直接使用本代理即可。

### 正版验证服务器（online-mode=true）

字节代理架构上无法解密 AES 流量，因此程序的行为约定是：**离线服零依赖直接用；
正版服检测到加密请求时明确提示，而不是默默无区块**。用代理模式连正版服时，
程序在登录阶段识别到 `Encryption Request`（精确 ID 表 + 结构探测，任意版本可用）后打印：

```text
检测到正版验证服务器（online-mode=true）：服务器发送了 Encryption Request
后续流量为 AES 加密，字节代理无法解析区块；转发不受影响，游戏仍可正常进行
抓取正版服需要安装 mc-mirror-agent（镜像模式），详见 README 的「正版验证服务器」章节
```

此时游戏本身可正常玩，只是代理无法再解析区块。抓取正版服走 **mc-mirror-agent**
（客户端 javaagent）：它在客户端进程内、netty 管道**解密之后**的位置把明文帧
镜像给本程序——加密与正版认证完全由客户端原有逻辑完成，agent 不接触密钥、
不修改任何字节，只旁路复制。

#### 第一步：构建 agent（需要 JDK 8+，一次即可）

```bash
cd agent
build.bat        # Windows；Linux/macOS 用 bash build.sh
# 产物：agent/mc-mirror-agent.jar（约 9MB，内含 byte-buddy）
```

不想开游戏也可以先验证整条链路（netty 测试桩模拟客户端管道）：

```bash
python agent/test/run_smoke.py    # 预期：agent 冒烟: 3 通过, 0 失败
```

#### 第二步：配置启动器（每个游戏实例一次）

在启动器（官方 / PCL / HMCL 均可）的 **JVM 参数** 里追加（注意是完整路径）：

```text
-javaagent:D:\path\to\mc-mirror-agent.jar=127.0.0.1:25566
```

> 也可以不改这一段，用 `-javaagent:D:\path\to\mc-mirror-agent.jar` 加系统属性
> `-Dmcproxy.mirror=127.0.0.1:25566`；地址默认就是 `127.0.0.1:25566`。

#### 第三步：抓取

```bash
python main.py --mirror-port 25566 --world-dir ./downloaded_world
```

然后正常启动游戏，加入任意服务器（**正版 / 离线验证均可**），四处走动收集区块，
`Ctrl+C` 退出生成世界——与代理模式的用法一致。多人菜单的服务器列表 ping
也会被镜像，程序会自动静默处理。

#### 兼容性与说明

- agent 只插桩包名稳定的 `io.netty`（客户端捆绑库），**不引用任何混淆的
  Minecraft 类**，原版 / Fabric / Forge 客户端通用；依赖 vanilla 管道的
  字符串常量名（`splitter` / `prepender` / `decrypt` / `decompressor`，1.8 起未变）
- 加密/压缩 handler 是登录期动态插入的，agent 会在插入时自动重定位抽头锚点
- 镜像队列满时丢帧不阻塞游戏；agent 连不上本程序时静默，游戏完全不受影响
- 开游戏前也可预判目标服是否要求加密：`python tools/precheck.py <目标> --probe-login`

### 客户端

代理只做字节转发，**客户端版本与目标服务端保持一致即可**，本身不限制版本。

### 方块数据表覆盖的版本

首次运行会从 PrismarineJS 下载方块表并缓存到 `core/data/`，已收录 19 个版本：

| 协议 | 目录 | 协议 | 目录 |
|---|---|---|---|
| 47 | 1.18 | 768 | 1.21.3 |
| 754 | 1.16.2 | 769 | 1.21.4 |
| 758 | 1.18 | 770 | 1.21.5 |
| 763 | 1.20 | 771 | 1.21.6 |
| 764 | 1.20.2 | 772 | 1.21.8 |
| 765 | 1.20.4 | 773 | 1.21.9 |
| 766 | 1.20.5 | 774 | 1.21.11 |
| 767 | 1.21.1 | 775 | 26.1 |
| | | 776 | 26.1 |
| | | 777 | 26.1 |

> 1.9 ~ 1.12.2（107/108/109/110/210/315/316/335/338/340）的**方块**名称表统一用 `1.18`
> （方块已归一化为现代名称）；**物品 / 实体**数字表改用 PrismarineJS 的 `1.12` 目录
> （`LEGACY_DATA_DIRS`，1.8 用 `1.8` 目录），否则数字 id 会被映射成 1.18 的编号。

未收录的版本会按**协议号就近**回退（不是字典序！例如 774 会用 `blocks_773`）；
全部失败时用 `--block-map` 手动指定。

> ⚠️ PrismarineJS 只有 `26.1` 目录，`26.1.1` / `26.1.2` / `26.2` / `26.3`
> 均无独立目录，故 775 / 776 / 777 共用 `26.1` 的方块表。

## 环境要求

- **Python >= 3.10**（使用了 `X | None` 注解语法）
- **零第三方依赖**（仅标准库）

```bash
python --version    # 需 >= 3.10
```

> 终端编码：`core.console.safe_console()` 分两级兜底，任何控制台都不会因编码崩溃——
> 连中文都编不出的控制台（如英文 Windows、GitHub Actions 的 Windows runner，
> cp1252）自动切到 UTF-8；能编中文但编不出 ✅/❌/⚠️ 的（中文 Windows 的 cp936）
> 只把无法编码的字符降级为 `?`，中文保持可读。入口（`main.py` / `tools/precheck.py` / `tools/doctor.py` /
> `tools/build_exe.py` / `tools/fetch_seed_data.py` / `run_tests.py`）都会先调用它，
> 再据此把子进程的 `PYTHONIOENCODING` 对齐到当前控制台。

## 目录结构

```
MinecraftProxy/
├── main.py                 # 程序入口（直接运行这个文件）
├── run_tests.py            # 测试入口
├── pyproject.toml          # 仅用于配置 mypy / ruff（无打包配置）
├── core/                   # 程序内部模块（非对外库）
│   ├── __init__.py
│   ├── proxy.py            # TCP 转发 + 会话管理（代理模式）
│   ├── mirror.py           # 镜像模式服务端（接收 agent 的明文帧，正版服用）
│   ├── protocol.py         # 状态机 + 区块/注册表处理
│   ├── packet_ids.py       # 版本自适应包 ID 解析
│   ├── chunk_format.py     # 区块包 → Anvil NBT
│   ├── chunk_extractor.py  # .mca 区域文件写入
│   ├── block_registry.py   # 方块状态 ID → 方块名
│   ├── biome_registry.py   # 生物群系 ID → 名称（数字表 / 网络注册表）
│   ├── legacy_blocks.py    # 1.8 ~ 1.12.2 数字 (id, meta) → 现代方块名
│   ├── structures.py       # 结构识别（方块签名聚类）与 structures.starts 回填
│   ├── level_dat.py        # level.dat 生成
│   ├── nbt.py              # NBT 读写
│   ├── datatypes.py        # 二进制读取器
│   ├── varint.py           # VarInt / 帧切分
│   ├── logger.py           # 日志
│   ├── console.py          # 终端编码兜底（GBK 下 emoji 降级为 ?）
│   ├── paths.py            # 路径解析（源码 / PyInstaller 冻结两套根目录）
│   └── data/               # 方块数据表缓存（首次运行自动下载）
├── agent/                  # mc-mirror-agent（正版服镜像模式的 javaagent）
│   ├── src/mcproxy/        # agent 源码（premain + netty 插桩 + 镜像客户端）
│   ├── lib/                # byte-buddy（打进 fat jar）/ netty（仅编译期）
│   ├── build.bat / .sh     # 一键构建 mc-mirror-agent.jar
│   └── test/               # 无需游戏的链路冒烟测试（netty 测试桩）
├── tests/                  # 测试套件
│   ├── fixtures/           # 真实服务器抓包固件（ViaVersion 未翻译负载）
│   └── realdata_test.py    # 真实数据回归
├── tools/
│   ├── __init__.py         # 使 tools 成为常规包（mypy 模块名一致）
│   ├── precheck.py         # 目标服务器预检（协议号 / 可抓取性 / online-mode）
│   ├── doctor.py           # 一键自检
│   ├── build_exe.py        # 构建 Windows 免安装目录（PyInstaller onedir）
│   └── fetch_seed_data.py  # 预下载数据表（打包时内嵌离线数据）
├── MinecraftProxy.spec     # PyInstaller 打包配置（onedir）
├── requirements-build.txt  # 构建期依赖（仅 PyInstaller，运行时零依赖）
├── .github/workflows/      # CI/CD：lint / 测试矩阵 / 构建 exe 与 agent / 发布
└── docs/handoff/           # 对接文档
```

## 使用

```bash
# 交互式（先选运行模式 代理/镜像，再问监听地址、端口、目标服务器、目录布局）
python main.py

# 直接指定目标
python main.py --target mc.example.com:25565

# 离线环境（禁止自动下载方块数据）
python main.py --target 127.0.0.1:25565 --no-download

# 手动指定方块数据（原版数据生成器的 reports/blocks.json 也可用）
python main.py --target mc.example.com --block-map ./blocks.json

# 镜像模式（正版验证服务器，需 mc-mirror-agent，见下文）
python main.py --mirror-port 25566 --world-dir ./downloaded_world
# 同上，用显式模式（不给 --mirror-port 时默认 25566）
python main.py --mode mirror --world-dir ./downloaded_world

# 强制旧版目录布局（连 26.1+ 服，用 ≤26.0 客户端加载）
python main.py --target mc.example.com --world-layout old

# 一键自检（环境 / 数据表 / 端口 / JDK / agent）
python main.py --doctor

# 调试日志
python main.py --target mc.example.com --debug
```

然后在 Minecraft 客户端中连接代理监听地址（默认 `127.0.0.1:25565`）。
退出后世界文件位于 `--world-dir`（默认 `./downloaded_world`），可直接用「选择世界」加载。

### 参数一览

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--local-host` | `127.0.0.1` | 本地监听地址 |
| `--local-port` | `25565` | 本地监听端口 |
| `--mode` | 交互询问 | `proxy`=代理 / `mirror`=镜像；不写且没有 `--mirror-port` 时启动会问 |
| `--world-layout` | `auto` | 世界目录布局：`auto`=跟随服务端 DataVersion，`old`=旧版（≤26.0），`new`=新版（26.1+） |
| `--target` | 交互询问 | 目标服务器 `host[:port]`（只写域名时自动查 `_minecraft._tcp` SRV；镜像模式下不需要） |
| `--mirror-port` | 无 | 镜像模式：监听该端口接收 mc-mirror-agent 的明文帧（`--mode mirror` 下不给则用 `25566`） |
| `--world-dir` | `./downloaded_world` | 世界输出目录 |
| `--block-map` | 无 | 指定 `blocks.json` |
| `--no-download` | 关 | 禁止联网下载方块表 |
| `--no-structures` | 关 | 关闭结构识别（不写 `structures.json`，也不回填 `structures.starts`） |
| `--structures-nbt` | `full` | 结构回填粒度：`off` 只写 JSON / `starts` 只写起点 / `full` 连 `Children` 一起写 |
| `--debug` | 关 | 输出 DEBUG 日志 |
| `--max-connections` | `8` | 同时允许的客户端连接数上限 |
| `--no-prompt` | 关 | 不交互提问（适合脚本） |
| `--doctor` | 关 | 一键自检（环境 / 数据表 / 端口 / JDK / agent），检查完退出 |
| `--version` | — | 显示版本号并退出 |

> **只写域名也能连**：不带端口时，代理会先查 `_minecraft._tcp.<域名>` 的 SRV 记录，
> 再连 SRV 指向的 `host:port`，与原版客户端一致。很多服务器（例如
> `play.bubbo.top`）只有 SRV、没有 A 记录，直接写 `--target play.bubbo.top` 即可；
> 启动日志会打印 `SRV 记录: play.bubbo.top → b3.bubbo.top:47357`。
> 显式写了端口（`host:25565`）时不会查 SRV。
> 如果仍看到 `[Errno 11001] getaddrinfo failed`：说明域名既没有 A/AAAA 也没有
> `_minecraft._tcp` SRV 记录（域名拼错、服务器停服，或本机 UDP 53 被拦截）。
> 先用 `python tools/doctor.py --target <域名>` 看解析结果，或改用
> `--target <ip>:<port>` 直连。

按 `Ctrl+C`（或发送 `SIGTERM`）即可优雅退出：程序会先停止接受新连接、
等待所有正在写入的区块落盘（含 `fsync`），再生成 `level.dat`。

### 世界目录布局：旧版（≤26.0）与新版（26.1+）

26.1（DataVersion 4786）改了整个存档目录结构。本程序导出的是**服务端下发的
区块**，所以必须用与客户端一致的布局，否则游戏会按新路径找不到区块，表现为「空世界」。

| 内容 | 旧布局（≤26.0） | 新布局（26.1+） |
|---|---|---|
| 主世界区块 | `region/` | `dimensions/minecraft/overworld/region/` |
| 下界 / 末地 | `DIM-1/`、`DIM1/` | `dimensions/minecraft/the_nether/`、`.../the_end/` |
| 实体快照 | `entities/` | `dimensions/minecraft/overworld/entities/` |
| 玩家数据 | `playerdata/<uuid>.dat` | `players/data/<uuid>.dat` |
| 地图画 | `data/map_<id>.dat` | `data/minecraft/maps/<id>.dat` |
| 世界生成设置 | `level.dat` 的 `WorldGenSettings` | `data/minecraft/world_gen_settings.dat` |
| 游戏规则 | `level.dat` 的 `GameRules` / `game_rules` | `data/minecraft/game_rules.dat` |
| 天气 / 世界时钟 | `level.dat` 的 `raining` / `DayTime` | `data/minecraft/weather.dat`、`world_clocks.dat` |
| 单机玩家 | `level.dat` 的 `Data.Player` | `level.dat` 的 `singleplayer_uuid` |

- **默认 `auto`**：登录时拿到服务端 DataVersion 后自动判定（≥4786 用新布局，
  否则旧布局），日志会打印「世界目录布局: 新版 26.1+ / 旧版 ≤26.0」。
- **`--world-layout old`**：连 26.1+ 服也按旧路径写，供旧版客户端加载；
  `--world-layout new` 反之。显式指定与 DataVersion 冲突时日志会警告。
- **同一目录里已有另一种布局**时也会警告（两种布局混写客户端可能读不到区块），
  建议换 `--world-dir`。
- 启动交互会问一次布局（默认 `auto`，直接回车即可）。

### 实战测试流程

**第一步：预检目标服务器**（不需要开游戏）

```bash
python tools/precheck.py mc.example.com:25565
# 可一次检查多个
python tools/precheck.py a.example.com:25565 b.example.com:25566
```

它会用「服务器列表 ping」返回 MOTD / 版本名 / 协议号 / 在线人数，
并判断该协议号是否**有区块解析器**：

```
  目标: mc.example.com:25565
  MOTD      : 'A Minecraft Server'
  版本名    : 1.21.5
  协议号    : 770
  在线人数  : 12 / 100
  抓取支持  : ✅ 可抓取  1.21.5 · modern 家族

  → 可以用于抓取。注意仍需确认服务器为 offline-mode（离线验证）。
```

预检默认**不登录**，所以无法判断 `online-mode`。加上 `--probe-login`
可以真正登录一次，直接判定服务器是否要求加密：

```bash
python tools/precheck.py mc.example.com:25565 --probe-login --protocol 773
```

```
  登录探测  : 协议 773 -> ✅ 接受该协议号（Set Compression）
  登录探测  : 协议 773 -> 🔐 要求加密（online-mode=true）→ 本代理无法处理
  登录探测  : 协议 773 -> ⚠️ 版本不匹配（服务器拒绝协议 773）
```

> ⚠️ 在线模式服在 `Set Compression` 之后是 AES 加密流，本代理无法处理（架构性限制）。

**第二步：启动代理**

```bash
python main.py --target mc.example.com:25565 --world-dir ./downloaded_world --debug
```

**第三步：客户端连接 `127.0.0.1:25565`**（不是直接连目标服），
进入世界后走动一会儿，让服务器下发足够多的区块。

> **有登录插件（进服输密码 / 看书）时**：密码交互是 serverbound 的聊天/插件消息，
> 本代理不解析、不受影响。但**未验证前玩家通常被卡在 lobby/limbo**，那里几乎不下发区块。
> 请**先把密码输完、进到正式世界**，再四处走动 30 秒以上，最后 `Ctrl+C`。

**第四步：`Ctrl+C` 退出**，等待日志出现 `代理已关闭`，然后加载
`downloaded_world`。

> 客户端退出游戏后，会话会**立即结束**（不再继续处理服务端推送），
> 你会立刻看到 `会话结束` 与 `区块统计` 两行日志。

**日志对照表**（按顺序出现才说明一切正常）：

| 日志 | 含义 |
|---|---|
| `服务器设置压缩阈值: 256` | 服务器启用了压缩；**若之后没有下一步，通常是在线模式服** |
| `登录成功: <玩家名> (UUID: ...)` | 登录通过 |
| `进入 PLAY 状态 (维度: minecraft:overworld)` | 握手全部完成 |
| `区块统计: 成功=N, 失败=0, 维度=1` | 退出时的汇总；`失败` 应为 0 |

出现 `方块注册表不可用` 表示方块数据没下载成功，此时世界能加载但方块会退化为空气占位。

### 生成方块数据（可选，最准确）

在服务端目录执行，得到 `generated/reports/blocks.json`：

```bash
java -DbundlerMainClass=net.minecraft.data.Main -jar server.jar --reports
```

## 构建与发布（CI/CD）

### 本地构建

```bash
# 1) Windows 免安装目录（onedir，不是单文件）
pip install -r requirements-build.txt
python tools/build_exe.py             # 产物: dist/MinecraftProxy/ 与 dist/MinecraftProxy-<版本>-win64.zip
python tools/build_exe.py --dry-run   # 只打印步骤，不执行

# 2) mc-mirror-agent.jar（需要 JDK 8+；仓库已自带 agent/lib/*.jar）
cd agent && build.bat       # Windows
bash agent/build.sh         # Linux / macOS / Git Bash
```

`tools/build_exe.py` 依次执行：清理 → PyInstaller（`MinecraftProxy.spec`，onedir）→
复制 `agent/mc-mirror-agent.jar` 到 `dist/MinecraftProxy/agent/` → 写 `VERSION.txt` →
打 zip → 冒烟（`--version` 与 `--doctor` 必须退出码 0）。

产物结构：

```
dist/MinecraftProxy/
├── MinecraftProxy.exe          # 双击或命令行运行，无需 Python
├── VERSION.txt                 # 版本 / git sha / 构建时间
├── agent/mc-mirror-agent.jar   # 正版服镜像模式用
├── core/data/                  # 数据表缓存（首次运行联网下载；不可写时退到 %LOCALAPPDATA%）
└── _internal/                  # Python 运行时与代码（onedir，勿删）
```

> 分发时**不要**把目录放进 `Program Files`：数据表默认缓存在 exe 同级的 `core/data`，
> 不可写时会自动退到 `%LOCALAPPDATA%\MinecraftProxy\data`（`--doctor` 会显示实际位置）。
> PyInstaller 产物偶尔被杀软误报，可把目录加入信任，或直接用源码运行。

### GitHub Actions

| 工作流 | 触发 | 内容 |
|---|---|---|
| `ci.yml` | push 到 `main` / PR / 手动 | `lint`（ruff + mypy）、`test`（Windows + Linux × Python 3.10/3.11/3.12 跑 `run_tests.py`）、`build`（调用 `_build.yml`） |
| `_build.yml` | 被上面两个工作流调用（`workflow_call`） | `exe`（windows-latest：先 `fetch_seed_data.py` 预取数据表再打包，上传 `MinecraftProxy-win64`）与 `agent`（ubuntu + temurin 17，`jar tf` 校验后上传 `mc-mirror-agent`） |
| `release.yml` | push `v*` tag | 先校验 tag 与 `__version__` 一致，再复用 `_build.yml`，用 `gh release create --generate-notes` 把 zip 与 jar 挂到 Release |

发布流程：

```bash
# 1) 改 core/__init__.py 的 __version__，同步 README 与 handoff
# 2) 提交后打 tag（tag 必须与 __version__ 相同，否则 release job 直接失败）
git tag v2.7.7 && git push origin v2.7.7
```

`fetch_seed_data.py` 在 CI 里失败不阻塞构建：数据表本来就会在用户首次运行时自动下载，
预取只是让 exe 在离线环境也能直接抓取。

## 测试

```bash
python run_tests.py                # 全部套件
python run_tests.py selftest       # 单个套件（子串匹配）
python tests/audit.py              # 能力边界审计
```

当前 26 个套件共 1900 条断言，全部通过：

| 套件 | 断言数 | 覆盖 |
|---|---|---|
| `selftest.py` | 63 | NBT / 区块解析 / 区域写入 / ID 解析 |
| `misdetect_test.py` | 15 | 常见包不被误判为区块包 |
| `e2e_test.py` | 18 | 真实 TCP 端到端 |
| `version_test.py` | 10 | 无 ID 表时的结构探测 |
| `edge_test.py` | 34 | 直接调色板 / 光照（含前缀容错）/ 方块实体 NBT / 探测重试 / 分片边界 |
| `usability_test.py` | 91 | 导出世界可用性（含区块顶层键 / 生物群系调色板类型 / level.dat 结构） |
| `multiversion_test.py` | 144 | 1.8 / **1.9–1.12.2（跨 long 位打包 / 直接模式 / 包内方块实体 / 探测 / 完整会话含切维度）** / 1.16.5 / 1.17 / 1.18.2（含 Map Chunk Bulk） |
| `version_dispatch_test.py` | 37 | 版本分派（家族 / 几何 / 维度 / 预检工具的支持区间判定） |
| `robustness_test.py` | 85 | 负数 VarInt / 落盘 / 内存上限 / 网络 / 信号 / 客户端断开即结束 / 控制台编码兜底（GBK 降级、cp1252 切 UTF-8、run_tests 不崩） |
| `realdata_test.py` | 56 | 真实抓包（ViaVersion 未翻译负载）/ 1.21.9 精确表 |
| `biome_test.py` | 97 | **生物群系识别**（1.8 / 1.16 数字表 / 1.18+ 网络注册表 / 降采样 / 归一化） |
| `onlinemode_test.py` | 16 | **正版服检测**（Encryption Request 探测 / 精确表别名 / agent 安装提示 / 镜像模式不告警） |
| `mirror_test.py` | 16 | **镜像模式**（协议 magic / 登录链端到端 / 真实固件落盘 / STATUS 静默） |
| `extracapture_test.py` | 188 | **附加捕获**（容器三格式解析与两条合并路径 / 方块实体更新合并 / 地图色板索引 / 实体 NBT 逐项 / 出生点 / doctor / **容器跨会话 sidecar / 村民交易与等级经验 / 物品组件与磁盘格式 / 玩家背包与末影箱**） |
| `blockentity_update_test.py` | 20 | **方块实体更新**（同坐标去重 / 缺 id 继承 / 空 NBT 忽略 / 已落盘区块读改写 / 会话收尾兜底 / 展示框 Facing 与 ItemRotation） |
| `legacy112_test.py` | 251 | **1.12 兼容补齐**（数字物品 id → 资源名 / 潜影盒内嵌物品 / 区块内方块实体物品 / metadata → Properties 家族表（含双台阶、无缝双台阶拆整块、门铰链、中继器朝向延迟、比较器充能、活板门朝向、动力铁轨充能、按钮/拉杆/告示牌/唱片机/阳光探测器）/ 门上下半朝向按邻居补齐（同 section 与跨 section）/ **缺省与非法属性回退到 `defaultState`** / 旧版 Update Block Entity / Spawn Mob·Object·Player 与 Entity Metadata 两种布局 / 探测 / 状态 ID） |
| `srv_test.py` | 32 | **SRV 解析**（查询报文编码 / 压缩指针响应 / NXDOMAIN 与 target="." / 显式端口与 A 记录回退 / 优先级选择 / 系统 DNS 服务器） |
| `protocol_774_test.py` | 91 | **1.21.11 兼容性**（配置阶段包表与方向别名 / 求值器 native 类型 / **LpVec3 编解码（Wiki 四组样向量 + 静止单字节）** / 774 Spawn Entity·Teleport·Sync Entity Position / 静止与移动矿车 / 容器覆盖统计 / Synchronize Player Position / Map Data 图标 / 压缩帧有界解压 / 路径穿越与 NBT 钳制 / `.mcc` 外置区块 / **方块增量（Block Change·Multi Block Change·Update Light）与 level.dat 时间难度**） |
| `structures_test.py` | 230 | **结构识别与回填**（签名表自检 / 长整型打包对照真实值 / 扫描三种节布局 / 切比雪夫聚类 / 变体解析与负向降级 / `starts` 键集合与 jigsaw 子键**逐键对照真实 1.21.10 世界** / `References` 合并与去重 / 写盘计划 / NBT 往返 / 协议层与 CLI 接线 / **端到端落盘并读回 `.mca` 与 `structures.json`** / origin 分级与钟优先 / 变体级信任表与协议过滤 / 探路失败跳过 NBT / **跨会话累积与重复抑制**） |
| `protosession_test.py` | 57 | **运行时协议数据**（protocol.json 求值器与 ID 表生成 / Set Slot 增量与窗口会话 / 装备与元数据 / 双箱拆分） |
| `version_encoding_test.py` | 53 | **跨版本编码边界**（`trustEdges` 757–762 / 高度图 NBT 具名与匿名 / 方块实体 NBT 分族 / 高度图 0 基枚举 / tile_entity_data / **Chunk Biomes 群系增量**） |
| `registry_fallback_test.py` | 47 | **注册表回退与模组方块**（按协议号就近选版本 / 26.x 配置完整性 / 未知 ID 降级与告警 / `--block-map` 模组注册表） |
| `chunk_dedup_test.py` | 34 | **分阶段重发去重**（完成度计算 / 只允许更高完成度覆盖 / 覆盖后容器内容不丢 / 去重表与容器补丁的内存上限 / 统计口径 / **1.12 区块落盘后的属性与物品**） |
| `packaging_test.py` | 40 | **打包与冻结路径**（源码/冻结两套根目录 / 不可写回退 `%LOCALAPPDATA%` / **8.3 短名与 `..` 路径归一化** / doctor 进程内入口 / `--version` / 构建脚本 dry-run / spec 是 onedir / CI 工作流配置与 tag 版本校验） |
| `world_layout_test.py` | 71 | **世界目录双布局**（auto 跟随 DataVersion / 显式 old·new 覆盖 / 新旧维度目录与路径穿越 / AnvilWriter 与提取器落盘路径 / 地图与玩家数据路径 / 26.1 `level.dat` 与 `data/minecraft/*.dat` / 1.21.11+ 游戏规则命名空间 id / `--mode`·`--world-layout` 参数与冲突校验） |
| `spec_validator.py` | 104 | **独立**规范校验（自写 NBT 读取器，对照真实 1.21.10 世界） |

> 注：`spec_validator.py` 依赖本地金样本数据（真实 1.21.10 世界 + 官方
> `blocks.json`，位于项目根的 `标准文件/`，已列入 `.gitignore` 不入库）。
> 缺失时该套件打印「[跳过]」并整体跳过，其余套件不受影响。

静态检查（可选，需要先 `pip install mypy ruff`）：

```bash
python -m mypy core main.py tools tests/spec_validator.py
ruff check .
```

## 已知限制

- **在线模式服务器（`online-mode=true`）代理模式无法抓取**：`Set Compression` 之后服务端发送
  `Encryption Request`，后续流量为 AES 加密，字节转发无法解密（架构性限制）。
  代理会**自动检测并明确提示**安装 mc-mirror-agent（见「正版验证服务器」一节），
  转发与游戏不受影响。
- **协议 393 – 578（1.13 – 1.15.2）区块无法抓取**：这段版本的区块线格式
  （「直接数组 + 平铺数据」过渡格式）尚无对应解析器。转发不受影响，
  只是导出的世界里没有区块。
  （注：1.15+ 的「3D 生物群系」在 1.15 并未实际生效，1.16 才在**下界**真正启用）
- **ViaVersion 等跨版本插件的服务器**：包 ID 与状态机被翻译，但区块负载可能仍是旧核心格式。
  本程序会自适应反推真实 section 布局并校正世界高度，实测（1.21.10 客户端 + ViaFabric
  连 1.8.9 服务器）已能正确抓取。若遇到解析失败，`--debug` 会打印
  `区块包解析失败 (协议 …, 家族 …, 节数 …)` 便于定位；非 debug 模式也会在每个会话
  首次失败时警告一次。
- **1.16 ~ 1.20.1 的 Join Game 维度解析**：按固定结构读取（`worldNames` 数组 1.16.2 起才有，
  两种布局都会尝试），世界高度取 `worldType`（维度类型）而不是维度名，因此自定义维度名
  （如 `minecraft:world2_nether`）不会被误判成下界。若仍解析不出，保留默认主世界 24 节，
  `--debug` 会打印「无法解析 Join Game 维度」。
- **模组方块（注册表未收录的方块）会降级为空气**：本程序默认用原版注册表，
  模组方块的状态 ID 超出原版范围，查不到名称时降级为 `minecraft:air`。
  世界仍可正常加载（不会产生损坏文件），但这些方块会消失。
  会话结束时程序会汇总提示「有 N 个方块状态 ID 不在注册表内（已降级为空气）」。
  **想保留模组方块**，用 `--block-map` 指定该整合包的 `blocks.json`：
  ```bash
  # 从服务端生成（需要与该服完全一致的服务端 jar）
  java -DbundlerMainClass=net.minecraft.data.Main -jar server.jar --reports
  # 产出 generated/reports/blocks.json，然后
  python main.py --target mc.example.com --block-map ./generated/reports/blocks.json
  ```
  此时模组方块名（如 `mymod:copper_machine`）与属性（`facing=north`）会完整保留。
  > 注意：即使写出模组方块名，**客户端也必须装同样的模组**才能正确显示；
  > 原版客户端加载会把这些方块当未知方块（通常显示为紫黑格）。
- **容器内容只覆盖「打开过的」容器**：服务器只在你打开时才下发内容（协议设计），
  站在箱子旁边不会下载里面的东西。1.20.5+（协议 766+）的物品组件格式已支持
  （按该版本 protocol.json 类型树解析）；组件中仅 `custom_data` 落盘为 `tag`，
  自定义名称/附魔等组件不迁移（物品 id 与数量保真）
- **容器内容跨会话累积**：捕获到的内容写进 `<world_dir>/containers.json`，
  下次会话重发同一区块时会被合并回去（否则服务端版本没有 `Items`，箱子会变空）。
  因此该文件是**内容来源**：删掉它等于放弃之前抓到的所有箱子内容。
  会话结束才写盘，进程被强杀会丢掉本次会话的容器补丁（世界文件本身不受影响）
- **容器补丁有内存上限**：为避免长时间抓取把内存吃满，已捕获的容器补丁最多保留
  4096 个（按捕获顺序淘汰最旧的）。被淘汰的容器若所在区块之后又被更完整的版本覆盖，
  那份内容会退回该区块自带的方块实体内容（世界不会损坏，只丢该箱子的物品）
- **双箱拆分的小限制**：1.13+ 按方块状态的 `type` 属性精确拆分左右半格；
  1.9 ~ 1.12.2 的旧版导出不含该属性，按「坐标小的半格拿前 27 格」的确定规则拆分，
  两半内容有一半概率对调（内容不丢，仅顺序）
- **告示牌文字 / 置物架内容以「最后一次看到」为准**：导出前对告示牌改字、往
  Shelf 里放/取物品，只要发生在抓取期间就会合并进区块；更新包通常不带 `id`，
  按同坐标已有实体继承（无实体可继承的更新会被丢弃并记 debug 日志）
- **实体是「看到过的快照」**：类型/坐标/朝向/UUID（1.13+）+ 装备（HandItems/
  ArmorItems）+ 生物血量 + 展示框内容与朝向（Facing/ItemRotation）+ 最后一次已知
  速度（`Motion`）+ 掉落物 `Item` + `CustomName`/`CustomNameVisible` + `Invisible`/
  `Glowing`/`Silent`/`NoGravity` + 生物 `PersistenceRequired`（装备与元数据需要该版本的
  protocol.json，目前覆盖 36 个正式版本；777/26.3 无独立数据目录，用 26.1）；
  已离开视野的实体若未收到销毁包会留在快照里。同一世界多次会话的 `entities/`
  区域文件**按 UUID 合并**（与 `structures.json` 的跨会话累积一致）：
  上一轮捕获的实体会保留，因此快照反映「累计看到过什么」，不反映实体是否已死亡。
  **血量兜底**：没收到血量元数据时用属性包（`Update Attributes`）的
  `max_health` 落盘，不再一律是 1 HP；两者都没有才按原版缺省值（1 HP）。
  不写 `Attributes` 列表——属性名在 1.21.2 改过（`generic.max_health` →
  `max_health`），写错会让整个实体解析失败，而这里只需要一个数。
- **实体与物品保真度：已做的捕获与仍存在的缺口（附理由）**
  - **1.20.5+ 物品组件：白名单迁移**：`damage` / `max_damage` / `unbreakable` /
    `custom_name` / `item_name` / `lore` / `rarity` / `repair_cost` /
    `custom_data`，以及 `enchantments` / `stored_enchantments`（附魔名来自配置阶段
    的 `Registry Data`，抓不到就整条放弃）会转成磁盘 `components` 落盘；
    其余组件（药水内容、潜影盒/收纳袋内容、`equippable` 等）仍丢弃。
    1.20.5+ 的磁盘物品格式是 `{id, count, components}`，已按 `DataVersion` 分流
    写出（更早版本仍是 `Count`/`tag`）；`custom_data` 在 1.20.5+ 写进
    `components["minecraft:custom_data"]`。未知组件只丢该组件，不影响物品本体。
  - **村民交易只覆盖右键过的村民**：`Offers` 来自 `Trade List` 包，只有你打开过
    交易界面才有；职业/类型/等级来自元数据，按原版内置注册表顺序映射成资源名
    （1.14+），职业 id 越界时整条放弃（不写 `VillagerData` 也不写 `Offers`，
    因为原版职业为 `none` 时打不开交易界面）。**这两张表没有离线样本可校验**，
    若发现导出后村民职业不对，`--debug` 会打印原始 id。
    **等级/经验**：`Trade List` 里的 `villagerLevel`/`experience` 是打开交易界面时
    服务器的当前值，与元数据里的等级**取较大值**落盘；`Xp` 优先写交易界面的
    累计经验，没打开过交易界面时按等级下限重建（0/10/70/150/250，与原版
    `VillagerRebuildLevelAndXpFix` 一致）；26.1+（DataVersion 4763+）另写
    `VillagerDataFinalized: 1b`。等级是普通字段，26.2 客户端不会按 Xp 重算它，
    数据修复器也只在 1.14 之前的老世界上动等级——导出后等级不对，先看
    `--debug` 日志里的「元数据等级 / 交易等级」两个数。
    实体离开视野（`Destroy Entities`）后其 `extra`（交易、装备、村民数据）按
    UUID 暂存，重新出现时恢复，不用再开一次交易界面。
  - **玩家背包 / 末影箱**：`Set Player Inventory`（1.21.2+，`slotId` 就是 Inventory
    下标）与 `Set Slot` / `Window Items` 的 window 0（更早版本，菜单下标换算成
    Inventory 下标）都会捕获；末影箱靠 `Open Window` 的标题 `container.enderchest`
    识别，内容走同一套窗口包。会话结束写 `playerdata/<uuid>.dat`
    （26.1+ 是 `players/data/<uuid>.dat`）：`Inventory`（0-35）、`EnderItems`（0-26）、
    `Pos`/`Rotation`/`Dimension`；1.21.5+ 的盔甲/副手写 `equipment`，更早写进
    `Inventory` 的 100-103 / -106。≤26.0 同时把玩家写进 `level.dat` 的 `Data.Player`
    （单机优先用它），26.1+ 写 `singleplayer_uuid` 指向那个文件。
    服务器只在下发槽位变化时才有数据，**没动过的槽位不会被补发**；
    玩家 UUID 取自 Login Success，离线服 UUID 与单机本地玩家不同时文件名对不上，
    但 ≤26.0 的 `Data.Player` 不受影响。
  - **载具/乘客/拴绳丢失**：`Set Passengers` 与 `Attach Entity` 未接，
    导出后船上的生物、拴着的动物会分离；需要 flush 时按 eid 关系重排实体。
  - **马/羊驼物品栏丢失**：`Open Horse Window` 未接（马鞍/马铠/箱子内容）。
  - **羊颜色 / 驯服与主人 / 盔甲架姿势**：元数据索引随版本漂移
    （羊 17、狼 17–21、盔甲架 15–21），必须按版本表取，猜错比不写更糟。
- **红石机器/矿车（关机状态）的保真度**：
  - **红石结构完全保真**：中继器 `delay`/`locked`/`facing`、比较器 `mode`、活塞
    `extended`/`facing`、红石线四向连接与 `power`、侦测器/铁轨/发射器朝向等
    全部是方块状态，按服务端下发的状态 ID 原样写进调色板，导出后与服务器一致。
  - **落盘后的方块改动会追平**：`Block Change`（单格）与 `Multi Block Change`
    （整节批量）都会被记录，区块已写盘时走原子读改写补丁、未写盘时并进内存结构，
    会话结束再兜底补写一次。因此「进服 → 拉一下拉杆 → 退出」导出的就是拉杆
    **被拉下后**的状态，而不是区块首次下发那一刻的样子。
  - **独立光照更新会追平**：1.18+ 的光照不再随区块下发，`Update Light` 包同样
    按节合并进 `SkyLight`/`BlockLight`，导出后不会整片黑或整片亮。
  - **机器里的容器内容只覆盖打开过的**（见上一条）：发射器/漏斗/箱子里的物品
    若不打开就导不出去。会话结束时程序会提示「容器内容未捕获: N 个容器在本次
    会话中未打开过」并给出坐标，按提示去开一次即可。
  - **矿车车体保真，车内物品拿不到**：`minecraft:minecart` / `chest_minecart` /
    `hopper_minecart` / `tnt_minecart` 等 7 种变体是独立实体类型，类型/坐标/朝向/
    UUID/速度都会写出；但箱子/漏斗矿车的 `Items` 客户端从不接收（协议设计），
    导出后是空车。
  - **运动中的机器不追**：只记录「最后一次看到」的方块状态与实体速度，红石时钟、
    飞行器、运行中的矿车这类每 tick 变化的装置无法还原成某一时刻的快照。
    （停着的矿车是准的：`Rel Entity Move` / `Entity Move Look` / `Entity Look` /
    `Move Minecart` / `Entity Velocity` 都会更新坐标与 `Motion`。）
- **level.dat 带上服务器的时间与难度**：`Update Time` 的当天时刻写进 `DayTime`
  （并据 `tickDayTime` 决定 `doDaylightCycle`），`Game State Change` 的 gamemode
  写进 `GameType`，`Server Difficulty` 写进 `Difficulty`；服务器没发这些包时用
  默认值（6000 刻 / 创造 / 简单）
- **生物群系增量更新（`Chunk Biomes`，1.19.4+）**：常规区块下发的 `chunkData`
  里已经带群系调色板，这个包只在群系被**单独**改动时出现（`/fillbiome`、数据包重载）。
  收到后会覆盖已落盘区块的 `sections[].biomes`，或并入尚未落盘的区块。
  **未在真实服务器上验证**：`data` 的字节布局按「每节一个群系调色板容器」理解，
  解析不通即忽略（不会写出错误群系）。
- **结构是「推断」出来的，不是服务器给的**：`Map Chunk` 包从 1.13 到 1.21
  都不带结构字段，所以结构靠方块签名聚类推断。因此：
  - 原版逐 piece 的布局拿不到，`Children` 里只有一个覆盖整个包围盒的片段（用
    `minecraft:empty_pool_element`，不引用任何模板，加载时不会去找资源）。
    这个值 **vanilla 从不写**，是可靠的「本代理合成」标记
  - 地牢（`monster_room`）与紫水晶洞（`amethyst_geode`）在原版是**地物**
    （feature）而不是结构，只出现在 `structures.json`，**不会**写进 `starts`
  - 只走到部分区块时（比如没逛完的村庄）可能因命中方块不足而不判定；
    这种情况下宁可什么都不写，也不伪造一个 `starts`
  - `structures.json` 里 `wrote_nbt` / `nbt_mode` 记录该实例是否真的写进了存档

#### 结构坐标的消费契约（给种子破解器一类的外部工具）

`ChunkX/ChunkZ` 的精度分两档，**必须按档使用**：

| 档位 | 含义 | 变体 ID |
|---|---|---|
| `center` | 钟（村庄）或单片段小结构的质心所在区块 ≈ 原版 start 区块 | `village_plains` `village_desert` `village_savanna` `village_snowy` `village_taiga`、`ruined_portal` 及 `_desert/_jungle/_mountain/_ocean/_swamp`（共 11 个） |
| `estimate` | 原版 start 是入口/角点片段，客户端无法反推，只是估算 | 其余全部（要塞 / 试炼密室 / 废弃矿井 / 林地府邸 / 海底神殿 / 远古城市 / 末地城 / 下界要塞 / 堡垒遗迹 / 古迹废墟 / 沙漠神殿 / 丛林神庙 / 1.12 及更早的村庄） |

- **NBT 路径**（只读 `.mca`）：`starts` 里没有字段表达「坐标是钟给的还是质心估算的」，
  只能按变体 ID 查 `structures.json` 的 `variant_trust`（或自己维护 allowlist）。
- **JSON 路径**：读每个实例的 `origin_trust`（**生效值**）。`origin_accuracy` 是
  「这个类型原则上准不准」，`origin_source` 是「这次靠什么定的位」；村庄缺钟时
  会退化成 `origin_accuracy=center` + `origin_source=anchor_centroid` +
  `origin_trust=estimate`，据此降级即可。
- **`structures.json` 必定随 NBT 一起产出**：写 NBT 前先做一次**探路**
  （写旁路文件 `structures.json.probe` 验证目录可写，**不动主文件**），
  探路失败就整段跳过 NBT，不会出现「有 NBT 没报告」的存档。
  探路走旁路意味着**本次会话崩溃不会把上一份完整报告改成不可信状态**。
- **报告跨会话累积**：同一个 `--world-dir` 会被多次会话写入（断线重连、
  继续探索），`.mca` 是累积的，报告也累积而不是覆盖。`sessions` 是累计
  会话数，`first_generated_at` 是首轮时间，`merge_stats` 记录本次
  「新增 / 沿用 / 抑制重复 / 升级」各多少条。
- **重复识别时的取舍**：同一结构（`dimension + type + variant`，且 origin
  偏差 ≤ 4 区块）被两次会话识别时，保留 `center` 那份，`estimate` 那次的
  NBT **不重复回填**，避免在另一个区块再写一份互斥的 `starts`。
  已知例外：`estimate → center` 升级时，旧区块里的 `starts` 不会被回溯删除，
  所以只读 NBT 的路径可能看到两条；以 JSON 条目为准。
- `origin_candidates` 给出 `centroid` / `bbox_center` / `bbox_min_corner`
  （有中心标记方块时另有 `center_block`）三种候选，供离线比对该用哪条规则。
- **新增 `center` 类型时的同步清单**：① 改 `core/structures.py` 签名表一行
  （`origin_accuracy="center"` + 可选 `center_block`）；② `type_trust` /
  `variant_trust` 自动跟上，JSON 路径零改动；③ **只读 NBT 的消费方要手工在
  allowlist 里加一行**；④ 更新上面这张表。
- **地图画需要对应 mod/指令取出查看**：导出的 `data/map_<id>.dat` 可用
  `/give @s filled_map[minecraft:map_id=<id>]`（1.20.5+）取出
- **生物群系已真实识别**（不再是占位值）：
  - **1.18+**：从配置阶段的 `Registry Data`（`minecraft:worldgen/biome`）读取，
    **列表顺序即 ID**（支持模组服的上百项动态注册表）
  - **1.16 / 1.17**：从 `Join Game` 的 `Registry Codec`（NBT）读取
  - **1.8 ~ 1.15**：用内置的旧版数字 ID 表（0~167 / 0~173）
  - 拿不到注册表时回退为 `minecraft:plains` 占位（世界仍可加载，仅颜色不准）
  - 旧版群系名会归一化到 1.18+ 的等价名（如 `snowy_tundra` → `snowy_plains`）
- **首次运行需联网**下载方块数据表与 protocol.json（各缓存到 `core/data/`，
  没有内置 ID 表的版本用后者生成精确表）。离线环境请用 `--block-map`
  指定方块表，或接受退化（方块为空占位、包识别退回结构探测）。

## 兼容性说明（按官方规范实现）

导出的世界**严格遵循 Anvil / Region 文件格式**，可被游戏本体、C2ME、MCEdit 等标准工具读取：

- 区块记录字段顺序 = `[长度 4B 大端][压缩类型 1B][压缩数据]`
- **长度值 = 1（压缩类型字节）+ 压缩数据长度**（「剩余全部字节数」）
- 超过 255 扇区的区块外置为 `c.<x>.<z>.mcc`，区域文件里写「压缩类型 + 128、长度 1」
- 区块顶层键与官方一致：`Status` / `isLightOn` / `structures{starts,References}` /
  `block_ticks` / `fluid_ticks` / `PostProcessing` / `block_entities` 等
- `biomes.palette` 元素为 **String**（资源位置），不是 Compound；
  生物群系为 4×4×4 单元（64 项，索引 `y4*16 + z4*4 + x4`）
- `level.dat` 含 `WorldGenSettings`（`seed` + `dimensions`）与**顶层** `DragonFight`
  （与 `WorldGenSettings` 同级；**不存在** `DimensionData` 键）

> 这些细节曾多次实现错误：
> 1. 区块记录顺序对调 + 长度少算 1 → 世界**完全无法加载**
> 2. `DragonFight` 误放进 `DimensionData → 1` → 游戏报 `key missing: DragonFight`
> 3. `biomes.palette` 写成 Compound → 每个 section 报 `(Not a string -> using default)`
>
> 现已用「不依赖项目代码的独立校验器」对照**真实 1.21.10 世界**（Paper 数据生成器
> 产出，含 29671 个方块状态）逐项验证通过（104/104），其中包含**生物群系名称交叉校验**
> （我们导出的 `minecraft:deep_lukewarm_ocean` 等均与真实世界一致）。
> 教训：项目内部测试**无法**发现「自洽但不符合规范」的缺陷——必须用独立实现校验。

## 协议参考

- [Java Edition protocol](https://minecraft.wiki/w/Java_Edition_protocol/Packets)
- [Chunk format](https://minecraft.wiki/w/Chunk_format)
- [Region file format](https://minecraft.wiki/w/Region_file_format)
- [Java Edition level format](https://minecraft.wiki/w/Java_Edition_level_format)
