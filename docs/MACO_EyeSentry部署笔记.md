# MACO 上部署 EyeSentry 笔记

> 主机：MACO（192.168.31.123，Ubuntu 24.04.5，AMD 7735U 核显，无 NVIDIA 显卡）
> 日期：2026-12-05
> 仓库：`git@github.com:Kiah0219/EyeSentry.git`，检出在 `~/EyeSentry`
> 结果：已运行，页面 `http://192.168.31.123:8000`，推流约 15 帧/秒 @ 1280×720

---

## 一、结论先行

| 项 | 取值 | 原因 |
|---|---|---|
| Python | 3.12.3（系统自带） | 够用，不另装 |
| 虚拟环境 | `~/EyeSentry/.venv` | 仓库 `.gitignore` 已忽略 `.venv/` |
| torch | **CPU 版** 2.15.0+cpu | 核显用不了 CUDA，省掉约 3GB 的 nvidia 依赖 |
| 相机 | `/dev/video2`，FourCC `UYVY` | RealSense D405 的彩色流在本机是 video2 |
| 播报通道 | `web` | 本机无喇叭，也没有 ffplay / pactl |
| 配置文件 | `config/config.maco.yaml`（已入库） | 仿照仓库里 `config/config.mac.yaml` / `config/config.orin.yaml` 的做法 |

与 README 的「快速开始」相比只有两处不同：torch 指定 CPU 源；相机编号不能照抄 Orin 的。

---

## 二、步骤

### 1. 装系统依赖

```bash
sudo apt install -y python3-venv python3-pip
```

### 2. 建虚拟环境

```bash
cd ~/EyeSentry
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
```

### 3. 装 CPU 版 torch（先装，约 10 分钟，1.1GB）

```bash
.venv/bin/python -m pip install torch torchvision \
    --index-url https://download.pytorch.org/whl/cpu
```

装完核对：

```bash
.venv/bin/python -c "import torch; print(torch.__version__)"
# 2.15.0+cpu
```

### 4. 装项目依赖（走阿里云镜像，国内快）

```bash
.venv/bin/python -m pip install -r requirements.txt \
    -i https://mirrors.aliyun.com/pypi/simple/
```

装完核对：

```bash
.venv/bin/python -m pip list | grep -iE "^(ultralytics|opencv-python|fastapi|uvicorn|edge-tts|lap) "
.venv/bin/python -c "import torch, cv2, yaml, fastapi, uvicorn, PIL, edge_tts, lap; from ultralytics import YOLO; print('ok')"
```

整个 `.venv` 约 1.7GB。

### 5. 确认模型

模型 `models/yolov8n.pt` 已随仓库提供（约 6.5MB），无需下载；如需换成自训模型，用同名文件覆盖即可。验证能加载：

```bash
.venv/bin/python -c "from ultralytics import YOLO; m = YOLO('models/yolov8n.pt'); print(len(m.names))"
# 80
```

### 6. 确认相机

```bash
.venv/bin/python tools/check_camera.py
```

本机输出（2026-12-05）：

```
/dev/video2     UYVY    1280x720    15.0    是
/dev/video4     YUYV    1280x720    15.0    是
```

两个都能出图，要抓一帧看哪个是彩色（见第四节）。

### 7. 新建本机配置

仓库已备好 `config/config.maco.yaml`，与默认配置相比只改 3 处：

```yaml
camera:
  source: /dev/video2      # 原值 http://127.0.0.1:8092/stream
  fourcc: UYVY             # 原值 ""
tts:
  channel: web             # 原值 device
```

其余（分辨率、检测类别、停留阈值等）保持默认。

### 8. 启动

```bash
cd ~/EyeSentry
mkdir -p data
setsid nohup .venv/bin/python main.py -c config/config.maco.yaml \
    > data/eyesentry.log 2>&1 < /dev/null &
```

`setsid nohup` 让进程在 SSH 断开后继续运行。

### 9. 验证

```bash
ss -ltnp | grep :8000                                   # 端口在监听
tail -20 data/eyesentry.log                             # 相机已打开 / 检测器就绪 / 无报错
curl -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/     # 200
curl -m 15 http://127.0.0.1:8000/stream -o /tmp/s.mjpg  # 15 秒约 220 帧
```

浏览器打开 `http://192.168.31.123:8000`。

---

## 三、日常操作

| 操作 | 命令 |
|---|---|
| 启动 | 见上面第 8 步 |
| 停止 | `pkill -f "main.py -c config/config.maco.yaml"` |
| 看日志 | `tail -f ~/EyeSentry/data/eyesentry.log` |
| 看进程 | `pgrep -af "[m]ain.py -c config/config.maco"`（加方括号，避免匹配到检查命令自己） |
| 换相机 | 改 `config/config.maco.yaml` 的 `camera.source`，重启 |
| 开机自启 | 未配置，需要的话可加 systemd 用户服务 |

---

## 四、踩坑

**1. 相机编号和 Orin 相反。** README 里 Orin + RealSense 的彩色流是 `/dev/video4`（YUYV）；在 MACO 上 `/dev/video4` 是红外流（整帧单色偏绿），彩色是 `/dev/video2`（UYVY）。`check_camera.py` 的「建议」只按分辨率挑，分不出彩色和红外。换机器后要抓一帧看：

```python
import cv2
cap = cv2.VideoCapture("/dev/video2", cv2.CAP_V4L2)
cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"UYVY"))
for _ in range(5): cap.read()
ok, frame = cap.read()
cv2.imwrite("/tmp/frame.jpg", frame)
```

**2. 大包下载会超过远程会话的等待时间。** 装 torch 时 SSH 断开过，但主机上的 pip 没停，自己装完了。遇到这种情况先 `pip list` 看结果，不要直接重装。

**3. 国内网络。** Docker Hub、GitHub 直连不通；PyPI、`download.pytorch.org`、`hf-mirror.com` 能连。PyPI 用阿里云镜像更快。

**4. CPU 推理的代价。** 有人看画面时进程占 6～7 个核、约 600MB 内存；没人看时降下来。

**5. 本体播报不可用。** 本机只有 HDMI 音频输出、没有喇叭，也没装 `ffplay` 和 `pactl`。所以播报通道用 `web`，由浏览器播放。

---

## 五、对系统的改动

| 改动 | 位置 |
|---|---|
| 新装 2 个系统包 | `python3-venv`、`python3-pip` |
| 虚拟环境（1.7GB） | `~/EyeSentry/.venv/` |
| 模型 | `~/EyeSentry/models/yolov8n.pt` |
| 配置和日志 | `~/EyeSentry/config/config.maco.yaml`、`~/EyeSentry/data/` |
| 后台进程 | `python main.py -c config/config.maco.yaml` |

代码与 git 历史未改动；部署时新建的 `config/config.maco.yaml` 与 `models/yolov8n.pt` 后来已纳入版本库。

---

## 六、撤销

```bash
pkill -f "main.py -c config/config.maco.yaml"                        # 停进程
cd ~/EyeSentry && rm -rf .venv data config/config.maco.yaml             # 删环境和产物
sudo apt remove python3-venv python3-pip                             # 卸系统包
```

仓库回到检出时的状态。
