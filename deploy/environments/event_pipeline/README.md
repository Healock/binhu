# Dev 任务元数据事件链路

此目录承接旧 shadow relay 的任务元数据合同、独立投递台账和 Redis 版本校验，
不承接照片写回、场所同步、业务正文或旧运行数据。生产 Redis relay 不受此目录影响。
原模块从已留存的旧运行镜像源码提取；配置、凭据和状态卷未进入 Git。

环境固定为 `development`，运行编号为新的 `dev-*`。Kafka topic 固定为
`dev.task.read-model.v4` 和 `dev.task.read-model.dlq.v4`，MySQL 固定为独立
`Dev_EventPipeline`。数据库与 Redis 使用新卷，资源项目为
`binhu-development-pipeline`，只加入已验证的 Dev eventbus 内部网络。
该实验不接入生产或 Staging，也不修改平台业务 Backend 的网络。

在线数据汇总事实使用独立 `dev.online-summary.facts.v1` topic 和独立 Schema Registry
subject，不混入任务事件 schema。现有 `backend-outbox-relay` 只有在显式启用
`BACKEND_SUMMARY_FACT_RELAY_ENABLED=true` 且提供 `BACKEND_SUMMARY_MYSQL_DATABASE`
时，才读取同环境 `Dev_*` / `Staging_*` daily_report 库；默认关闭。发布前必须确认
该库已执行事实 outbox migration，且 `environment_app` 只能访问本环境库。summary
事实经过同一 Redis Stream 与 bridge 后写入 Kafka delivery ledger；Flink 当前仍未消费
该 topic，因此这只完成到 Kafka 的传输接入，不代表 Redis 汇总读模型完成。

## 业务派生编排

`domain_pipeline.py` 是 Development/Staging 业务派生链路的静态注册表和运行计划入口。
它集中声明 domain ID、事件类型、topic/schema、Flink source/group/sink、Redis 身份、
实际阶段及就绪检查；Dev/Staging topic 创建、Schema Registry subject、Flink SQL/JobGraph
身份校验和事件路由从同一注册表解析。业务 reducer、任务权限与 Redis key/index 仍归各业务模块。

当前 `instruction_audit` 注册了完整的 Outbox → relay → Kafka → Flink → Redis → API 链路；
`online_summary_facts` 只注册已实现的 Outbox → relay → Redis Stream → Kafka 阶段，不声明
Flink source 或 Redis 读模型。新增业务先补注册合同，再由共享控制路径校验环境身份、topic、
consumer group 与 sink；未登记、身份冲突或合同不完整时必须拒绝运行。

### Production 指令核查候选模型

`production_compose.py` 只生成静态 Compose 定义，不调用 Docker，也不代表 Production 已部署。
它复用现有 `binhu-event-relay` 写入的 `binhu:events` Stream，由稳定消费组
`binhu-production-task-read-model-v4` 转发到 Production Kafka，再由 Flink 写入现有 Backend Redis。
Production 不启动第二个 MySQL Outbox relay，不带派生 MySQL/Redis；Kafka 使用单 broker，
事件保留 7 天，全部容器内存硬限额合计不超过 5 GiB。Compose 会等待 JobManager REST 就绪后
通过一次性 Flink CLI 服务以 detached 模式提交固定 `PipelineJob`，提交完成后作业继续由 Flink 运行。
接入发布入口时必须检查提交服务退出状态，并另外核验作业处于 `RUNNING`、JobGraph 包含 Redis sink
以及 checkpoint 成功；当前 Production 发布入口尚未接入此模型。
单 broker 不具备节点级高可用，
必须在 Staging 验证和资源核算通过后再按维护流程部署。

生产候选的 Bridge 和 Flink TaskManager 使用独立的 `binhu-production-task-read-model-redis`
内部网络；现有 Redis 以 `redis` 别名接入，MySQL、应用 Backend 和其他容器不得接入。
Redis ACL 保留应用原有 `default` 规则，为 Bridge 和 Flink 各配一个不同的凭据。Bridge 只处理
`binhu:events` 和本轮传输状态；Flink 只访问本轮投影、索引及 checkpoint 键。Redis ACL 以 Stream
键授权，不能限定到特定消费组。上线前须验证 ACL 的持久化、Redis 重启后的应用访问，以及管道连接
MySQL、访问无关键空间和旧运行键时被拒绝。`production_redis.verify_access_network` 对实际 Docker
inspect 结果核对网络和成员身份，拒绝 Bridge 或 TaskManager 连入现有应用网络。启用 Redis
`aclfile` 会取代 `requirepass` 的隐式默认账号配置，因此须从现有默认账号规则生成 ACL 文件，
先在同版本的隔离 Redis 里核对文件加载及原密码，再验证重启持久性。静态候选定义不会创建网络或修改 ACL。

生产候选提供独立运行环境文件：bridge 仅有 Kafka/Redis 传输凭据，不持有任务解密密钥；
Schema Registry 初始化容器只持有 Production 环境与运行编号；只有 Flink TaskManager 需要
任务事件密钥与 Backend Redis 凭据。bridge 和 schema 初始化容器都以只读方式挂载候选
`code/` 中经过校验的事件管道模块，沿用 Staging 的 worker 镜像依赖和候选代码分离方式。Kafka topics 和 Schema Registry 合同使用显式 bootstrap
profile 初始化。单个 256 MiB 容器顺序创建三个主题；先确认主题建成，再注册 schema 并启动消费者。
Flink 提交容器以非 root 身份直接运行 CLI，将日志和 planner 解包文件放在独立的临时目录。
2026-12-11 在服务器上使用隔离网络、合成凭据和已验收的 Flink JAR 演练了起栈、Bridge 投递、
Flink 写 Redis 投影及 checkpoint、ACL 拒绝无关键，未接入业务数据库或实际 Production Redis。
真实部署仍需绑定相同不可变镜像和 JAR，确认真实服务网络、回填对账和业务回退。

## 操作顺序

### 受控退役旧 Staging 运行

项目管理人批准的旧运行只能通过固定网关执行 `retire STG-20261007-03`。
该入口在执行前核对当前运行、Compose 项目、Staging/Production 核心容器、共享
backend 网络、替代运行的 `business-bridge` 与 `backend-outbox-relay`，以及旧
Flink 作业身份。通过后只对旧运行执行 `docker compose down --remove-orphans`，
不带 `-v`，不删除卷、checkpoint、共享网络或历史证据。退役前后状态和 SHA-256
写入 root-only 证据目录；如果旧运行有活动 Flink 作业，证据会明确记录事件投影在
新运行恢复 apply 前暂停。Production 和 Staging 应用核心容器必须保持不变。

Staging 页面已启用替代任务读模型后，服务器 root 可通过已安装的同一入口执行
`/usr/local/libexec/binhu-staging-event-pipeline-gateway.py retire-superseded <旧运行号>`。
该操作要求应用配置、Redis 就绪标记和有效 checkpoint 都指向较新的当前运行，逐一核对旧项目容器和配置摘要。
它停止并删除目标容器，保留网络、命名卷、checkpoint、候选文件与证据，并在原证据目录记录前后状态。
远程发布专用账号没有此操作的 sudo 权限。完成一次切换后，在确认业务读回和保留恢复材料后及时退役被替换的运行。

### GitHub Actions 隔离环境

`Install Dev event-pipeline gateway`、`Prepare Dev event pipeline`、
`Deploy Dev event pipeline` 和 `Accept Dev event pipeline` 四个工作流都绑定
GitHub `development` Environment。
Dev 主机、部署密钥和已知主机指纹只能从该环境读取；生产发布工作流的
`production` Environment 与密钥不会被这些工作流引用。若 `development`
Environment 未配置完整，工作流必须在连接服务器前失败。

### Staging 失败证据只读诊断

`Install Staging event-pipeline gateway` 的 `diagnose-measure` action 仅接受固定运行号
`STG-20261028-01`。它先使用 Staging 专用受限 SSH key 调用固定 `status` 命令验证认证和
Staging 身份，再读取该运行已有的 `measure-<hash>.json` 失败证据；不会重跑 `measure`、
读取 stdout/stderr 正文或修改候选。输出限于错误类型/错误码、子进程退出码、输出长度与哈希、
证据文件名和 SHA-256。命令不接受任意路径、环境或 shell 参数，也不提供其他运行号的读取能力。

`diagnose-prepare` 同样使用受限 Staging deploy key 和固定 `status` 身份检查，只允许读取
`STG-20261028-02` 的 prepare 失败元数据。prepare 的网关级失败记录固定错误类别、阶段、退出码及
stdout/stderr 哈希；子进程输出仅保存哈希和字节数。诊断只输出候选路径类型（missing/directory/file/other）、
失败数量及白名单字段，
不读取或回显原始 stdout/stderr、异常正文、配置、凭据或任意路径，也不会重跑 prepare。

0. 从已经合并到 `main` 的提交触发 `Prepare Dev event pipeline` 工作流，传入新的
   `dev-YYYYMMDD-...` 运行编号和四个不可变镜像摘要。工作流只生成并上传候选包，
   包含提交 SHA、镜像摘要、源码清单和 SHA-256；它不会连接服务器、启动容器或
   修改任何环境。服务器端安装固定 Dev 网关后，才允许把这个候选包送入下面的
   `prepare → measure → apply` 流程。候选包不能从开发电脑工作树生成，也不能复用
   旧运行编号、旧卷或 checkpoint。

1. 合并与主线 CI 通过后，从已核对含 aiomysql、aiokafka、redis 的本地镜像
   构建本目录 Dockerfile，记录基底与结果镜像 ID。镜像安装依赖需另外固定版本，
   不允许运行时从互联网安装。
2. 在服务器执行 `python -m event_pipeline.prepare --run-id <新的编号>
   --mysql-image <sha256镜像ID> --redis-image <sha256镜像ID>
   --worker-image <sha256镜像ID>`。仅生成新目录；拒绝已有目录、卷与项目。
3. 执行 `python -m event_pipeline.control measure`，核对清单、网络、卷引用及内存；
   用准备好的 Compose 执行 `run --rm --no-deps relay python -m
   event_pipeline.schema_registry apply` 注册固定合同，再执行 control 的 `apply`。
   启动前会再次检查合同。失败证据保留，不能覆盖旧输出后宣称首次成功。
   新 MySQL 初始化可能超过两分钟；relay/bridge 必须等待 TCP 健康检查通过，
   不能把容器启动或只开放临时 Unix socket 当作数据库就绪。
4. 为 Dev Flink 准备 Kafka 3.3.0-1.20、JDBC 3.3.0-1.20、MySQL Connector/J 8.4.0
   依赖，下载校验与许可证记录保留在外部证据目录。Flink 为 1.20.1、Java 17。
   在候选构建阶段用 Java 17 编译 `PipelineJob.java`，并把源码 SHA 与编译出的
   `pipeline-job.jar` SHA 一起写入候选清单。网关只接受这份固定 JAR，将其复制到
   Dev JobManager 的临时上传路径；服务器原有旧 JAR 不作为本次运行制品。私密
   `pipeline.sql` 仍只读挂入 `/opt/flink/private/pipeline.sql`，设置
   `APP_ENVIRONMENT=development`。
   不使用会回显 SQL 和密码的交互 SQL Client；提交 Java 入口，并检查日志无凭据。

   JDBC sink 的 URL 固定启用受控的断线恢复参数（自动重连最多 3 次、TCP keepalive、
   5 秒连接超时和 15 秒读写超时）。这是为了处理 Dev MySQL `wait_timeout` 关闭长期空闲
   连接后首个事件写入失败的情况；Flink 的批次重试仍保留。该设置只用于独立 Dev 派生库，
   不改变业务数据模型、topic 或 Production/Staging 连接配置。
5. JobManager 与 TaskManager 使用 Dev 自己的 checkpoint 卷和内部网络。
   两个服务还必须由 `event_pipeline.flink_compose` 生成，并显式携带
   `binhu.environment=development` 标签；只设置容器环境变量不能代替 Docker
   资源身份标签。TaskManager 必须通过 `env_file` 加载当前候选生成的
   `flink-task.env`，其中包含当前 run ID、任务载荷加密密钥和 Backend Redis 地址。
   Dev `apply` 会在启动 TaskManager 前核验环境身份、密钥长度、Redis 主机与文件权限，
   并通过受控 Compose 更新写入固定 `env_file` 路径；更新前配置保存在私有证据目录。
   缺少该配置时只接受这项已知旧状态，其他 Compose 差异仍然拒绝。
   Compose 更新后必须重新创建 TaskManager，运行期身份校验失败时不得把 JobGraph
   标记为运行成功。
   提交前执行 `python -m event_pipeline.checkpoint measure`，如新卷根目录属主
   不匹配，再 `apply`；工具核对全部运行/停止容器的卷引用，只调整卷根目录，
   不递归改写旧检查点。新 Docker 卷默认属于 root，不能假定 Flink 用户可写。
   早期 Dev eventbus 的 Kafka 基础 Compose 来自服务器外部留存模板，未由当前
   `development_eventbus.py` 生成；该模块只产生不可执行的迁移提案。三个 broker
   和基础 Compose 中的 Schema Registry 定义必须先由
   `event_pipeline.kafka_compose measure` 证明除身份标签和已批准的临时挂载外
   没有任何差异，再执行 `apply`：移除旧 `binhu.shadow` 标签、写入
   `binhu.environment=development`，并把上游 Kafka 镜像声明但未由 Compose
   覆盖的空目录 `/etc/kafka/secrets`、`/mnt/shared/config` 分别挂载为每个 broker
   独立的具名 tmpfs-backed volume，避免 Docker 先按镜像 `VOLUME` 声明创建匿名卷。
   不得只使用 Compose 的 service-level `tmpfs:`：这种写法虽然会把容器内实际文件
   系统覆盖为 tmpfs，Docker 仍会保留镜像声明生成的匿名 volume。每个具名卷必须
   使用 local driver 的 `type=tmpfs`、固定 uid/gid、权限和容量。
   `/var/lib/kafka/data` 继续使用
   原有三个 Dev 命名卷。Kafka 只允许按 1、2、3 逐个使用
   `--no-deps --force-recreate` 滚动重建，每个 broker 都要等 ISR 完整后再处理
   下一个；不得执行 `down`、`down -v`，也不得重建网络或数据卷。完成后执行
   `event_pipeline.kafka_compose verify` 核对容器、项目、网络和原数据卷身份。
   三个 broker 的 Compose 还必须显式设置 Docker `json-file` 日志轮换
   `max-size=5m`、`max-file=2`；该限制由生成/修补工具和运行时 verify 同时核对，
   防止 broker 日志无限增长。Flink JobManager 与 TaskManager 必须显式设置
   `pids_limit=256`，并保留既有 CPU、内存和日志限制；这些资源门禁缺失时不得进入
   后续事件验收。
   2026-09-12 对当前 14 个 Dev 容器和 7 个唯一镜像的 `VOLUME` 声明再次完成核对：
   MySQL 的 `/var/lib/mysql` 与 Redis 的 `/data` 均由 Dev 命名卷覆盖，三个
   pipeline worker 的 `/tmp` 已使用 tmpfs，Backend、Flink 和 Schema Registry
   当前镜像没有未覆盖声明；只有 Kafka 的上述两个空目录会产生匿名卷。刷新审计
   证据保存在服务器 `dev-volume-audit-20260912-0ec4f48b43d44ce0` 目录，报告哈希为
   `c6441d5c910c9e74a220e2c16c24b54438a704f265b5f8576354f1023291317b`。以后更换
   任一基础镜像时必须重复核对镜像 `Config.Volumes`、Compose 显式挂载和实际
   容器 Mounts，发现匿名卷时不得进入验收。
   注册 schema、确认作业为 RUNNING 后执行 `event_pipeline.verify seed`，
   再执行 `event_pipeline.verify verify`。首次验收包含重复入队、乱序 revision、
   Kafka ACK 后台账完成及 MySQL/Redis 最终 revision 一致。
6. 另行记录 checkpoint/savepoint 创建、TaskManager 恢复、relay 重启和重放结果；
   `verify` 只报告最小事件流，不会替这些步骤或业务集成签署通过。

## Dev Backend 业务事件桥

Dev 的 `business-bridge` 服务只在 `development` 项目启用。它加入
`binhu-development_internal` 和 Dev eventbus 内部网络，读取 Dev Backend 的
Redis `binhu:events` 事件流，把 `online.task.*` 事件转换为固定的 Dev Kafka
合同，再写入独立 `Dev_EventPipeline` 投递台账。明文合同只包含业务类型、稳定的
不透明任务标识、revision 和变化类别；任务快照只能以 AES-GCM 密文进入 Kafka，
Flink、Redis、DLQ 和日志不得解密或输出敏感明文。`BACKEND_REDIS_URL` 必须是 Dev Redis，包含
`production` 或 `staging` 的目标会在启动时拒绝。

该桥不连接 Production 或 Staging，也不改变 Backend 的业务事务。正常保存先
提交 Backend 本地 outbox，再由桥和 relay 进行至少一次投递；事件 ID 去重和
revision 栅栏负责重放安全。桥断开时业务保存仍可成功，恢复后从配置的 Redis
游标继续读取；任何无法表示为受控 Dev 合同的事件都会被跳过并保留安全计数。

完成业务闭环验收还必须验证：Dev 合成任务保存产生 outbox 事件、桥写入 Kafka
投递台账、Schema Registry 接受合同、Flink 更新派生 revision、Redis/派生库
读回一致，以及桥/relay 重启后的重复事件不产生第二个业务结果。

Schema Registry 使用固定内部服务。指令核查为新增的「疑似漏登记」任务标识使用
`dev.task.read-model.v4-value-v2` subject，Staging 和 Production 使用同样的后缀。
新旧 subject 各自保留 `FULL_TRANSITIVE`，Kafka topic、consumer group 和事件版本沿用原合同。
已部署的实现为 Apicurio 2.x，兼容 API 固定在
`http://schema-registry:8080/apis/ccompat/v7`，不能使用 Confluent 默认的 8081。
长期实例必须使用 KafkaSQL 镜像，日志 topic 为 `dev.registry.storage.v1`，
不得使用重启丢失数据的 registry-mem 镜像。先留存旧配置与空 subject 查询证据，
再以 `event_pipeline.registry_runtime --image <已核验KafkaSQL镜像ID>` 生成
独立的 registry Compose 文件。该文件仅包含同一 Dev eventbus 项目的 registry
服务；应用时只更新此服务，不使用 `--remove-orphans`，不重建 broker。
先在 Dev Kafka 建立单分区、三副本、min ISR=2 的专属 journal，关闭自动建 topic；
journal 保留全部历史，不套用任务 topic 的 24 小时过期策略。
JVM 显式限制处理器数量、堆与 metaspace，出现 OOM 应退出并留下失败证据。
注册后必须重启 registry 并确认 subject、版本与合同哈希仍相同，才算持久化验收通过。
先以新 worker 镜像执行 `python -m event_pipeline.schema_registry apply`，再启动
新 relay/bridge；启动会检查 Registry 的 JSON Schema 与当前代码完全相同，
身份不匹配或重定向即拒绝。topic 仍使用原始 JSON，不采用 Confluent 二进制 framing；
Registry 绑定合同版本，发送前 Python 验证器执行完整字段和时间/整数检查。

## 凭据、资源及回退

派生库和 Redis 密码独立生成，仅保存服务器私密目录；不传入 CLI 参数或普通日志。
目录权限 0700；供容器服务用户读取的 SQL/Redis 单文件位于此保护目录中。
投递错误使用固定类别，不输出异常正文。Schema/查询和作业计划也应扫描凭据，
发现明文进入普通日志应立即停止运行，保留私密失败证据并修复。

MySQL 512 MiB、Redis 96 MiB、两个 worker 各 160 MiB 内存上限；CPU 分别
0.5、0.25、0.25、0.25。MySQL 用户数据系统表空间上限 4 GiB、禁用 binlog；
Redis 内存 48 MiB，禁止自动淘汰，AOF 有重写阈值。Docker 日志限制 5 MiB × 2。
宿主剩余磁盘仍需监控，不能把表空间上限当作整个文件系统配额。

回退只停止本项目 worker 和作业，保留独立卷、配置、镜像与 checkpoint。
不执行 `down -v`，不删除 shadow，不重启生产。Schema Registry、业务派生计算、
Backend 读取与 WebSocket 的完整验收需单独证据；此元数据 MAX(revision)
作业只能证明传输、聚合和版本保护基础能力，不能冒充业务架构已经全部迁移。

### Dev Backend outbox relay

`backend-outbox-relay` 是独立的 Dev 服务，读取 `environment-mysql` 中的
`Dev_OnlineData._domain_event_outbox`，只把经过白名单过滤的事件元数据写入 Dev
Redis `binhu:events`。它使用单独的 `backend-relay.env`、`backend` 内部网络、只读
根文件系统、tmpfs 临时目录、CPU/内存/pids 限制和 Docker 日志轮换；禁止连接
Production、Staging、Shadow 或任何外部平台。服务器部署时只新增该服务，不重建
Kafka、Flink、Schema Registry 或既有数据卷。

### Synthetic dual-track comparison profile

`python-metadata-worker` 与 `dual-track-monitor` 不属于常规 Dev 运行服务，
Compose 将它们放在 `comparison` profile 中。普通 `apply` 不启动它们；升级时
固定控制器会核验旧容器的项目、服务和 Development 标签后停止它们，不删除容器、
数据库、evidence 或 checkpoint 卷。只有显式执行 synthetic scale acceptance 时
才临时启动这组对照服务，验收结束后立即停止。

`dual-track-monitor` 是 Dev 项目内的只读对照服务。它连接独立的
`Dev_EventPipeline` 派生库，按当前 `DEV_RUN_ID` 比较
`dev_task_metadata_python`、`dev_task_metadata` 和 Python 事件账本，不连接
Backend、Production、Staging 或 Kafka/Flink 控制面，也不写业务表。每轮检查在
专用 `evidence` 命名卷中创建新的脱敏比较报告；任务 ID 只写 SHA-256，报告不含
人员、地址、备注或事件正文。发现投影或事件计数差异时写入不可覆盖的告警，更新
`monitor-status.json` 为 `paused` 并停止，防止容器重启后清除失败状态或继续计时。
规模验收单独写入 `scale-status.json`，不能覆盖常驻 monitor 的心跳。Compose
healthcheck 只接受当前 run ID、零未归因差异且 60 秒内更新的
`monitor-status.json`；暂停后
必须完成归因修复并使用新的双轨证据编号重新开始。服务使用只读根文件系统、
`/tmp` tmpfs、128 MiB 内存、0.2 CPU、128 pids 上限和 5 MiB × 2 的 Docker
日志轮换；证据卷不随 Compose 更新删除。常驻比较在 MySQL 内完成计数与等值判断，
健康轮次不把两侧完整投影载入 Python；出现差异时最多读取 100 条脱敏详情，同时
保留精确的差异总数和详情截断标记。

当前 Dev worker 镜像可能早于该服务发布，因此 Compose 会把候选包中的
`runtime.py`、`dual_track_monitor.py` 和 `monitor_health.py` 以只读文件挂入 monitor 容器。该挂载只
覆盖 monitor 入口模块，不改变镜像、业务代码或其他服务；候选包清单和 Compose
模型哈希会同时记录这些文件。

Dev 派生 Redis 固定使用 192 MiB `maxmemory`、256 MiB 容器内存和 384 MiB
内存加交换上限，策略保持 `noeviction`，避免静默丢弃 revision fence 或 snapshot。
容量调整保留具名 Redis 数据卷；部署后必须确认 bridge 运行、Redis OOM 计数没有
新增且 `used_memory` 低于 `maxmemory`。

### Flink JobGraph identity

### Staging backend network boundary

The existing `binhu-staging_internal` network remains the Staging application
network and is never rebuilt by the event-pipeline workflow. The administrator
workflow creates the separate internal bridge `binhu-staging-pipeline-backend`
with fixed Staging labels. Only the existing Staging `environment-mysql` and
`redis` containers and the current run's `business-bridge` and
`backend-outbox-relay` may join it. The workflow records the application
network membership and service identities before and after the change, checks
the Staging health endpoints, and disconnects only connections it created if
verification fails. Production, Dev, Shadow, volumes, and the existing
application network are outside this operation.

`PipelineJob` 使用一个 `StatementSet` 把所有 `dev_*` 元数据投影 INSERT 分支提交为
一个 JobGraph。所有分支共享一个 Kafka source 和固定的 `<run_id>-flink` consumer
group，因此每个投影都能看到当前运行编号的完整事件流。提交前会校验 SQL 中的环境、
运行编号和允许的 sink 集合，运行时则以候选的精确 `job.name` 作为唯一 run 身份；
Flink 1.20 的 operator `description` 不被当作 SQL 过滤条件的来源。
`PipelineJob` 把 `dev_revisions` 和 `dev_task_metadata` 两个 INSERT 分支，以及
`task-read-model-redis` sink 提交为一个 JobGraph。两个 JDBC 派生分支共用
`dev_events` / `<run_id>-flink` source；Redis 分支使用独立的
`dev_task_events_redis` / `<run_id>-flink-redis` source。独立 consumer group 确保
两条 Kafka source 各自读取完整 topic，不会把分区分摊给不同派生目标。提交前校验
两个 topic 声明、两个 group、v4 schema、环境和运行编号，运行时则以候选的精确 `job.name`
作为唯一 run 身份；Flink 1.20 的 operator `description` 不被当作 SQL 过滤条件的来源。
Dev apply 只有在 Flink REST 确认恰好一个 RUNNING JobGraph、该图同时包含两个确切
Kafka source、两个 JDBC sink 和 Redis sink，且两个 Kafka consumer group 都与运行编号匹配时，
才返回 `acceptance=pending`。旧双轨 JobGraph 只在保存安全摘要后停止；
提交 JAR 的响应如果在 JobGraph 已被接受后发生传输中断，只按精确 run name
只读重查并复用现有 JobGraph，绝不自动重复提交。
checkpoint/savepoint 卷保持不变，也不使用 `allowNonRestoredState`。

10 万条规模验收要求 TaskManager 使用受控的 2 GiB 容器上限和 1792 MiB Flink
process memory；JobManager 保持 768 MiB。两者都使用 `on-failure:3`，使 Dev 组件
遭遇瞬时进程故障时可以有限恢复，但不能无限重启。Python metadata worker 使用
256 MiB 上限仅用于显式 synthetic comparison profile。固定 Compose 修补器只接受从历史的 TaskManager
`768 MiB + 640 MiB process memory + 无 restart policy` 精确迁移到这组配置，其他
内存值、restart policy、网络、卷、镜像或路径变化一律拒绝。checkpoint/savepoint、
Kafka、Redis 和派生 MySQL 数据卷均不因该资源修补删除。
服务器最早的受控定义中，JobManager 与 TaskManager 的嵌入属性分别保留 1/3 个 slot，
且没有后续说明注释；迁移器只把这两个完整历史文本视为旧模型，不接受仅拼接部分旧值的
近似配置。

Compose 的 `up -d` 返回只表示容器已经启动，不表示 JobManager REST 已经监听 8081。
Dev apply 在读取首次作业列表前，会对固定的 `flink_rest_transport_failed` 或
`flink_rest_timeout` 启动错误执行最多 60 秒的有界等待；HTTP 状态、响应格式和身份合同错误立即
失败，并在私有证据中记录 endpoint、状态码和固定错误码，不记录响应正文。等待成功后仍必须
完整核验当前 JobGraph 的精确 job name、两个 consumer group、SQL 预先校验的环境/运行编号、
两个确切 source 与三个受控 sink，不能依赖 Flink 1.20 不稳定的 plan description 复原 SQL 过滤条件。
提交 JobGraph 后的 120 秒运行时收敛窗口同样只容忍这两个固定 REST 传输错误，避免作业初始化
短暂占用 REST 线程时提前退出；窗口耗尽时保留首个具体的 JobGraph/消费组校验错误，其他 REST
错误或身份门禁失败仍然停止 apply。

### Staging 投影引擎切换

`apply` 完成后，Staging 仍处于 Python/Flink 双轨状态。只有通过固定 gateway 执行
`switch <STG-run-id>` 才会切换 `task_metadata` 投影引擎：入口会再次验证当前 run 的
JobGraph、consumer group 和两个 sink，确认 Python metadata worker 正在运行后停止它，
并在候选证据目录写入 `switch.json`。切换失败写入独立的 `switch-failure.json`；如果
worker 已停止，控制器会先取消 Flink job，再尝试恢复 Python worker，避免两个投影引擎
同时写入。`rollback <STG-run-id>` 取消 Flink 并恢复 Python worker，同时更新 manifest。

该入口只改变投影计算引擎，业务读取仍以 MySQL 为权威，业务写入仍走 MySQL/outbox。
它不覆盖地址匹配、日报、研判、归档或外部平台调用，也不修改 Production。

### 固定规模双轨验收

候选完成 `prepare → measure → apply` 且 `current.json` 仍绑定当前运行编号后，
使用 `Accept Dev event pipeline` 执行受控规模验收。部署账号只接受
`accept <run_id> <scale>`，其中 `scale` 只能是 `1002`、`10000` 或 `100000`；
入口不接受脚本、SQL、文件路径、stdin 载荷或任意数量。事件使用保留的高位虚构
source ID 和 UUIDv5，只包含任务元数据，不包含姓名、证件号、手机号、地址、备注、
密码或令牌。同一运行编号的较大规模复用前序确定性事件 ID，因此重复执行和从
1002 递增至 10000 时不会生成重复业务含义。

验收 runner 只连接 `binhu-development-eventbus_internal`，使用只读根文件系统、
tmpfs、固定资源和日志上限，不加入 Backend 网络，不挂载 Docker socket，也不访问
Production、Staging 或 Shadow。runner 会把候选包中的 runtime、投递台账、事件合同与
relay 状态机模块一并只读挂载，不能混用旧 worker 镜像内的过期实现。启动、连接、
入队、比较或证据写入失败时只输出异常类型和固定阶段，完整业务值不进入日志；
controller 另写不可覆盖的私密失败证据。

为避免两条消费者尚在收敛时 monitor 把短暂先后顺序误报成最终差异，受控
controller 临时启动 comparison profile 后先停止 `dual-track-monitor`，
由 runner 投递并有界等待 Kafka 台账、Python 投影、Flink 投影和 revision sink
全部达到目标，再逐字段核对 revision、event count、changed field count 和各事件
分类计数。controller 返回前停止 Python worker 和 monitor；超时或任何差异时写入
`paused` 状态并保留证据，禁止继续下一级规模。

Dev relay 当前固定使用 2 个并发 worker、4 条派生库连接和一个共享的幂等 Kafka
producer。每个 worker 使用独立的 delivery store，并继续通过 `FOR UPDATE SKIP LOCKED`、
lease token 和完成栅栏领取与完成事件；并发度和连接数是代码常量，不能由环境变量临时
放大。该设置只属于 Dev event-pipeline，relay 仍只加入 internal 网络，不连接 Backend、
Production、Staging 或 Shadow。正常发布日志按每个 worker 每 1000 条输出一次安全计数，
不记录 event ID、载荷或业务正文。

1002、10000 或 100000 条通过只代表对应累计规模的一次双轨子验收。常规 Dev 不运行
Python worker；只有显式启动 6 小时观察时，控制器才临时启用 comparison profile，
结束或失败都会停止它。该观察仍是双轨对照，不代表纯 Flink-only 生产负载验收。
部署账号只接受
`observe-start <run_id> <observation_id>`、
`observe-status <run_id> <observation_id>`、`status`、
`pause <run_id> <pause_id>` 和 `resume <run_id> <pause_id>`。GitHub 的
`Control Dev event pipeline` workflow 只转发这些固定命令；服务器强制命令再次校验
参数。观察进程由服务器 systemd 管理，SSH 连接立即结束，不维持后台连接。
Actions 手动运行时，`gateway-status` 不需要运行编号；`pause` 需要当前运行编号和新建
的唯一 pause ID；`resume` 必须原样使用暂停成功时的同一对编号。

原 6 小时流程要求无未归因差异、容器重启计数不增加且无 OOM、Redis 驱逐和 OOM 计数不增加、MySQL
无当前锁等待或新增死锁、Kafka lag 最终连续三个采样为 0、Flink checkpoint 持续推进，
并且内存、连接数和磁盘没有持续增长趋势。日报刷新和业务清理尚未迁入当前元数据派生域，
Dev Backend 又明确关闭相应调度器，因此记录为“当前域不适用”，不能通过 event-pipeline
网关跨到生产业务库伪造执行。

证书续签、Kafka 七天保留自然过期、Redis 自然 TTL、固定周期的自然触发、跨天状态累积、
长期内存泄漏和长期磁盘趋势在 6 小时内无法覆盖，作为不阻塞本次晋级的已知盲区，留到
Staging 或生产灰度补充。checkpoint/savepoint 兼容恢复、完整第 6–11 项和 Staging
晋级仍须分别记录和签署，不能由规模或观察工作流自动标记完成。

### Development 事件管道暂停与恢复

当需要临时释放 Development 事件管道资源时，使用现有 Dev event-pipeline 固定入口的
`pause <current-run-id> <pause-id>` 与 `resume <current-run-id> <pause-id>`。pause ID
固定形如 `dev-pause-YYYYMMDD-...`，每次暂停必须唯一。入口只接受 `current.json` 中当前
Development run，并把证据写到私有 `pause-evidence/<pause-id>` 目录。

暂停控制器先校验当前运行和 Flink checkpoint 卷，并确认没有其他 Flink 作业正在运行，
再停止该 Dev run 的 relay、bridge、outbox relay、元数据 worker 与 monitor。若当前 run 有
唯一的 RUNNING JobGraph，就触发并校验位于 `binhu-development_flink-checkpoints` 对应挂载目录
中的 savepoint，再取消该作业；若当前没有活动作业，则记录 `recovery_mode=kafka_offsets`，
不伪造 savepoint。随后依次停止 Dev Flink、Dev Kafka/Schema Registry、Dev 派生 MySQL/Redis。
Development API、Staging 和 Production 不在停止清单中。过程只执行 Compose `stop`，不执行
`down`，不删除或重建命名卷、网络、candidate、Kafka 数据、checkpoint 或证据。

恢复必须提供完全相同的 run ID 与 pause ID。控制器先确认暂停证据与固定卷仍存在，然后启动
原有 Dev eventbus、pipeline 数据服务、worker 和 Flink。`recovery_mode=savepoint` 时从精确
savepoint 恢复；`recovery_mode=kafka_offsets` 时不传 savepoint，沿用同一 Kafka consumer group
已提交的偏移继续消费；若该组没有已提交偏移，SQL 中的 `earliest-offset` 会从保留的最早事件
开始读。Redis 与 Kafka 数据卷都会保留，派生 sink 以 revision/幂等规则处理重放。恢复后重新
验证 run ID、JobGraph sink/source、consumer group 和 Redis sink。恢复失败保留已启动资源与脱敏
失败阶段，不能自动创建新运行、改用空状态或清理任何卷。暂停和恢复只改变资源运行状态，不把
事件管道验收状态改成通过；恢复后仍须遵守原有验收流程。

暂停和恢复按当前候选的 `pipeline.sql` 校验完整 JobGraph。需要重新提交时，现有入口从该运行的候选包提取 JAR，核对摘要后用于恢复。
若 Flink 已取消作业但暂停命令未确认，只能用原运行号和暂停编号继续。入口须核对原作业确实已取消、没有活动作业，以及同一暂停目录下存在唯一可用的 savepoint 元数据。

### Workflow environment contract
All install, prepare, deploy, and acceptance workflows must run in the GitHub development Environment.

### Relay lock-contention contract

The Dev delivery relay starts with two workers and a four-connection derived-MySQL pool.
Relay connections use `READ COMMITTED` only for relay mode. `claim` and `finish` retry the
complete transaction for MySQL 1213/1205, with at most four attempts and bounded exponential
jitter. Exhaustion pauses the relay and emits a fixed, redacted diagnostic; it never increases
`innodb_lock_wait_timeout`, loops forever, or logs SQL parameters and business payloads. Each
worker has an independent retry context. Shutdown waits for all workers before stopping Kafka
and closing the pool. The next acceptance run is
`dev-20260917-dualtrack-monitor23` and must restart at scale 1002 without reusing monitor22
evidence.

The monitor23 10000 failure was traced to the monitor image retaining an older
`kafka_delivery_store.py` while the candidate mounted a newer `runtime.py`. The relay-only
`LockContentionExhausted` import is now lazy inside the relay worker, so the monitor entry
does not require the new relay module. Monitor23 evidence remains immutable; monitor24 must
restart at scale 1002.
