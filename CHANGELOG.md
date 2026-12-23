# 读写测试上位机 (`thor-disk-bench`) 变更记录

> 本文件随 `05_读写测试_deb` 独立仓库保存，方便切换独立开发会话或后续拆分独立 Git 仓库时完整保留版本演进记录。

## v1.8.4 (2026-12-23)
- **Web 界面与板端服务端细节优化及版本对齐**：同步优化 `thor-disk-bench/server.py`、`app.py` 及 `web/`（`index.html` / `styles.css` / `app.js`）交互细节，升级版本至 `1.8.4`（含 `1.8.3` 增量调整记录补齐）。
- 产物：`thor-disk-bench/dist/thor-disk-bench_1.8.4_all.deb`。

## v1.8.2 (2026-12-23)
- **太阳（浅色有光圈）↔ 月亮（暗灰无光圈）小图标主题切换钮**：顶栏右侧改为 `32×32` 圆形矢量动效图标钮（浅色带光圈太阳，点击光圈消失切为弯月与暗灰模式）；暗色系同步调优为柔和暗灰色阶（`#131720`/`#1d2330`）。
- 产物：`thor-disk-bench/dist/thor-disk-bench_1.8.2_all.deb`。

## v1.8.1 (2026-12-23)

> 注：本版本属于 MSCAPE 全套上位机统一浅/暗双主题同步升级，后续存储压测迭代请在 `05_读写测试_deb` 独立会话/仓库中推进。

### 变更明细
- **默认浅色主题 + 一键浅/暗切换**：
  - `thor-disk-bench/web/index.html`：`<head>` 内置防闪烁主题初始化脚本（默认 `light`，记忆 `localStorage["mscape_theme"]`）；顶部主控栏新增「暗色 / 浅色」切换按钮。
  - `thor-disk-bench/web/styles.css`：重构为完整浅色默认 Token（`#f1f5f9` 画布、`#ffffff` 卡片与表格、清晰按钮边框、浅色 Logo 自动着色）与 `:root[data-theme="dark"]` 暗色 Token。
  - `thor-disk-bench/web/app.js`：新增 `toggleTheme()` / `applyTheme()`，并将动态容量条、完整性校验结论与指南标题颜色改为 CSS 变量。
- 版本升级：`app.py`、`server.py`、`build_deb.py` 同步升至 `1.8.1`，33 项单元测试全部通过，产物：`thor-disk-bench/dist/thor-disk-bench_1.8.1_all.deb`（旧版 `1.8.0` 已清理）。

## v1.8.0 (2026-12-23)

> 注：本版本由架构统一改造阶段完成（涉及统一总控台插件接入），后续读写测试功能迭代请在 `05_读写测试_deb` 专属会话/仓库中独立进行。

### 新增与变更
1. **板端零依赖 Web 压测服务（`:8692`）**
   - 新增 `thor-disk-bench/server.py`：基于 Python 标准库 `ThreadingHTTPServer`，100% 复用原有 `app.py`、`storage_engine.py`、`bench_profiles.py`、`bench_guide.py`、`reporting.py` 核心引擎与安全保护逻辑。
   - 支持 REST 接口：`/api/health`、`/api/meta`、`/api/devices`、`/api/device/{mount,unmount,format}`、`/api/bench/{start,stop,status}`、`/api/reports`、`/api/export/{html,json}`。
   - 新增 `thor-disk-bench/desktop_app.py`：板端桌面双击默认调用 GTK3 WebKit2 / 独立应用浏览器连接 `http://127.0.0.1:8692`（保留 `--cli` 命令行和 `--tk` 原 Tkinter 兼容入口）。
2. **深色工业仪表 Web 前端 (`thor-disk-bench/web/`)**
   - 新增 `web/index.html`、`web/styles.css`、`web/app.js`、`web/mscape_logo.png`。
   - 左侧设备与参数栏支持拖拽调宽，默认隐藏未挂载系统引导分区（可勾选切换），系统盘物理禁用卸载与格式化，数据盘安全格式化需二次手输设备路径确认。
   - 右侧提供 4 大实时 KPI 仪表卡、实时 SVG 吞吐波形曲线、支持鼠标拖动列宽的结果明细表、五项验收诊断、实时日志、历史报告与内置权威测试指南。
3. **systemd 常驻服务与 MSCAPE 标准插件清单**
   - 更新 `thor-disk-bench/build_deb.py`、`thor-disk-bench/app.py`（版本 `1.8.0`）及 `deploy_config.json`（`display_name` 去除序号前缀，`service_name: thor-disk-bench.service`，`web_port: 8692`）。
   - 安装包自动部署 `/etc/systemd/system/thor-disk-bench.service`、`/etc/mscape-tools.d/thor-disk-bench.json`、`postinst`、`prerm`，安装后自动自启 `:8692`，并由统一 Windows 总控台免重编译自动识别为可弹出独立副窗口的插件。
   - 打包产物：`thor-disk-bench/dist/thor-disk-bench_1.8.0_all.deb`（旧版 `1.7.2` 已自动清理）。
4. **测试验证**
   - `thor-disk-bench/test_app.py` 33/33 单元测试全部通过（新增 systemd/插件清单/Web 文件打包断言）。
   - 已在 NVIDIA Jetson AGX Thor (`192.168.5.40`, Ubuntu 24.04.4 LTS) 实机安装验证，`:8692` 服务、真实设备发现及真浏览器 1440×900 验收全部通过。
