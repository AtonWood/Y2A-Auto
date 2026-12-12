# 自托管改动说明（相对上游镜像）

这些改动原本以只读补丁形式挂在 `app/modules/` 上运行，现在已并入源码。
列在这里是为了回答两个问题：**为什么改**、**上游修好后怎么退**。

## 1. 多频道监控只处理第一个频道（`modules/youtube_monitor.py`）

四个叠加的根因，任意一个都会让第 2、3 个频道永远读不到：

| # | 根因 | 现在的行为 |
|---|------|-----------|
| 1 | `max_requests = rate_limit_requests` 且每频道 `request_count += 3`，遍历被 `break` 截断 | 本轮频道数 = `max(1, rate_limit_requests // 3)`，并用 `channel_rotation` 游标轮转，保证多频道轮流抓 |
| 2 | `videos.list` 一次塞入全部 id，>50 直接 400 `invalid filter parameter` | 按 50 个 id 分批 |
| 3 | `channel_ids` 只按英文逗号切分，UI 里一行一个频道的输入被当成一个 ID | 新增 `parse_channel_ids()`：逗号/换行/空格/分号/顿号/竖线混排都认，支持粘贴 `youtube.com/channel/UC...`，只保留 24 位 UC ID |
| 4 | `historical_offset` 是「合并列表的位置」，频道 1 的条目就把 offset 顶满 | 历史进度交给 `monitor_history` 去重推进，`historical_offset` 只作为已记录条数 |

`monitor_configs` 表新增 `channel_rotation` 列（`_init_database()` 里自动迁移，无需手工改库）。

## 2. 手工导入任务限流（`modules/task_manager.py`、`modules/config_manager.py`）

Telegram / 首页合集 / 单链接导入的任务会挤占监控任务的下载与上传带宽。
现在手工任务（`source != 'monitor'`）走滚动 1 小时窗口配额：

```json
"MANUAL_MAX_TASKS_PER_HOUR": 2,     // 每小时最多启动（下载）
"MANUAL_MAX_UPLOADS_PER_HOUR": 2    // 每小时最多上传
```

`0` 表示关闭。配额不够时任务延迟重排，不占执行位，也不影响监控任务。
`tasks` 表新增 `source` / `started_at` / `uploaded_at`，同样在 `_init_database()` 里迁移。
`config_manager.DEFAULT_CONFIG` 注册了这几个键，否则 `load_config()` 会把未知键清掉。

## 3. 超长视频分段投稿（`modules/video_splitter.py` 新模块 + `task_manager.py`）

B 站单稿硬限：时长 ≤ 10 小时、单文件 ≤ 8GB。超过时整条投递必然被拒，且重试无解。

现在上传前按等时长用 ffmpeg `-c copy`（流拷贝，不重编码）切段，每段一条独立稿件：

```json
"UPLOAD_SPLIT_LONG_VIDEO": true,
"UPLOAD_SPLIT_MAX_HOURS": 9.95
```

- 均分而非「9.95h + 余数」：12 小时 → 2 段各 6 小时。
- 9.95 而不是 10：切点吸附到关键帧，单段会比设定值长几秒到几十秒。
- 标题追加 `（i/n）`，简介首行注明分段；分段状态写 `.upload_split_state.json`，重试跳过已成功的段。
- 切段失败或只切出 1 个文件 → 回退整段上传，不会把半截当分段投出去。
- 磁盘占用约为源文件 2 倍。

## 4. yt-dlp 启动前升级（部署侧，不在源码里）

`Requested format is not available` 这类下载失败通常是镜像内置 yt-dlp 过旧。
见 `docker-compose.override.example.yml`：每次启动 `pip install -U "yt-dlp[default]"`，
失败不阻塞启动。上游若已在镜像里内置升级，删掉这段即可。

## 退出方式

- 单条功能：把对应配置键关掉（`MANUAL_MAX_*` 设 0、`UPLOAD_SPLIT_LONG_VIDEO: false`）。
- 整个分支：`git revert` 对应提交，或直接从上游 tag 起新分支。
- 上游修好之后：优先用上游实现，避免两套逻辑并存——这些改动都是可以独立拿掉的。