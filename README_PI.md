# 账本伙伴 · Orange Pi Zero 3 单文件版

一个文件：`ledger_pi.py`。把之前的 `app.py`、`store.py`、`parser.py`、`priority.py`、`lighting.py`、`audio.py`、`ui/` 和 `main.py` 合并成一套可直接跑在香橙派上的程序。

- 320×240 ST7789（SPI1，18-bit RGB666）
- APA102 8 灯环（软件 SPI，数据/时钟接 GPIO，避开屏的 SPI1）
- 两个轻触按键：左键按住说，右键结清；长按右键 2 秒“这次不该问”
- SQLite 本地账本，WAL 模式，每次状态变更立即提交
- 可选 USB 麦克风 `arecord` 录音 + OpenAI 兼容云端 ASR；没配置 ASR 时自动用演示语句
- 12 条预录播报 `aplay`；没有录音文件就静音
- 不用 numpy / pandas / opencv；Pillow 只负责 320×240 文本渲染
- 单进程、单帧缓冲、6–7 fps 刷新，日志轮转，不在内存里累积数据

## 1. 先装最小依赖

```bash
sudo apt update
sudo apt install -y \
  python3 python3-pil python3-spidev python3-lgpio \
  fonts-wqy-zenhei alsa-utils
```

`python3-pil` 负责中文点阵/字体渲染；`fonts-wqy-zenhei` 提供中文字体；
`python3-spidev` 驱动 ST7789；`python3-lgpio` 是现代 Linux GPIO 后端；
`alsa-utils` 提供 `arecord` / `aplay`。

如果系统没有 `python3-lgpio`：

```bash
sudo apt install -y python3-pip swig liblgpio-dev
sudo python3 -m pip install --break-system-packages lgpio
```

> 不需要 numpy、pandas、opencv；也不需要 Tkinter。

## 2. 选一个 GPIO 后端

程序按 `wiringpi -> lgpio -> OPi.GPIO` 的顺序自动探测；也可以用 `--gpio` 指定。

### A. wiringOP-Python（香橙派官方，推荐，最快）

```bash
sudo apt install -y git swig python3-dev python3-setuptools build-essential

git clone --depth=1 https://github.com/orangepi-xunlong/wiringOP.git
cd wiringOP
sudo ./build clean
sudo ./build

cd ..
git clone --depth=1 https://github.com/orangepi-xunlong/wiringOP-Python.git
cd wiringOP-Python
sudo python3 setup.py install
```

跑：

```bash
sudo python3 ledger_pi.py --gpio wiringpi --spi /dev/spidev1.0
```

### B. lgpio（现代、轻、支持内部上拉，推荐简单路线）

```bash
sudo apt install -y python3-lgpio
sudo python3 ledger_pi.py --gpio lgpio --spi /dev/spidev1.0
```

### C. OPi.GPIO（可作为兼容后端）

注意：PyPI 上的 `OPi.GPIO 0.5.2` 没有 Zero 3 的板级映射；GitHub main 已合入
Zero 3 映射，但程序里也内置了 `ZERO3_BOARD` 表，所以直接用 GitHub 版本最稳：

```bash
sudo apt install -y python3-dev python3-setuptools git
sudo python3 -m pip install --break-system-packages \
  git+https://github.com/rm-hull/OPi.GPIO.git
sudo python3 ledger_pi.py --gpio opi --spi /dev/spidev1.0
```

OPi.GPIO 有两个限制，务必知道：

- 它走 `/sys/class/gpio`；新内核如果没开 sysfs，会失败，程序会回退到 `lgpio`。
- 它不真正实现内部上拉。按键请各加一个 **10 kΩ 上拉到 3.3 V**，否则输入会浮空。

> `gpiozero` 也可以，但它会额外拉入一套设备/引脚工厂依赖；在 1 GB 板子上没必要。
> 本程序直接用 `lgpio` 或 `wiringOP-Python`，更轻、更可控。

## 3. 接线（26 pin，物理脚号）

| 设备 | 引脚 |
|---|---|
| ST7789 VCC / GND | 3.3 V：1 或 17；GND：6/9/14/20 |
| ST7789 SCL | 23（SPI1_CLK） |
| ST7789 SDA / MOSI | 19（SPI1_MOSI） |
| ST7789 CS | 24（SPI1_CS0） |
| ST7789 DC | 15（PC8） |
| ST7789 RST | 16（PC15） |
| ST7789 BL | 18（PC14） |
| 左键（说） | 11（PC6）— 按键 — GND 9 |
| 右键（结清） | 13（PC5）— 按键 — GND 14 |
| APA102 DI | 7（PC9） |
| APA102 CI | 12（PC11） |
| APA102 5V / GND | 5V：2 或 4；GND：6 |

- 按键默认低电平有效；`lgpio`/`wiringpi` 会开内部上拉；`OPi.GPIO` 必须外接 10 kΩ 上拉。
- APA102 若用 5 V 供电，DI/CI 建议加 3.3 V→5 V 电平转换；共地必须接。
- 屏走 SPI1；灯走 GPIO 软件 SPI，避免报告里说的“屏和灯共用 SPI，APA102 把屏数据当自己的帧”。

先把 SPI1 打开：

```bash
sudo orangepi-config
# System -> Hardware -> SPI1 -> enable
ls -l /dev/spidev1.0
```

Armbian 用：

```bash
sudo armbian-config
```

权限（二选一）：

```bash
sudo usermod -aG gpio,spi "$USER"   # 重新登录
# 或者直接 sudo 跑
```

## 4. 运行

```bash
# 完整硬件
sudo python3 ledger_pi.py --gpio auto --spi /dev/spidev1.0

# 没有屏/灯，先看终端
python3 ledger_pi.py --gpio none --no-display --no-led

# 不录音、不出声
python3 ledger_pi.py --no-audio --gpio lgpio --spi /dev/spidev1.0

# 自检：解析 4 句、建库、渲染一张 320×240 PNG
python3 ledger_pi.py --self-test
# 生成 data/selftest.png
```

常用参数：

```text
--gpio auto|wiringpi|lgpio|opi|none
--spi /dev/spidev1.0
--spi-speed 24000000
--madctl 0x60        # 320x240 横屏；方向不对改 0x00 / 0xA0
--no-invert          # IPS 颜色反了时加
--font /path/font.ttc # 手动指定中文字体
--no-display
--no-led
--no-audio
--reset-demo
```

## 5. 语音输入：录音 + 可选云端 ASR

按住左键时，程序调用 `arecord` 录到 `data/asr.wav`；松手后：

- 配置了 `ASR_URL`：用 Python 内置 `urllib` 发一次 multipart 请求（OpenAI 兼容的
  `/audio/transcriptions`），只在上传音频时走一次网络；
- 没配置或失败：使用演示语句，保证设备仍可演示。

```bash
export ASR_URL="https://your-asr-host/v1/audio/transcriptions"
export ASR_API_KEY="..."
export ASR_MODEL="whisper-1"
sudo -E python3 ledger_pi.py --gpio lgpio
```

`ASR_URL` 指向任何接受 `file` + `model` 的 OpenAI 兼容接口即可；不绑定某一家厂商。
录音失败、断网、接口失败都不会让主循环崩溃。

## 6. 声音

把 12 条录音放在 `assets/voice/`，文件名：

```text
record.wav        clarify.wav       ask_first.wav     ask_again.wav
ask_quiet.wav     settle_done.wav   settle_drop.wav   not_now.wav
empty.wav         query.wav         error.wav         wake.wav
```

没有文件就静音；`aplay` 只起一个子进程，不把音频读进内存。

## 7. 1 GB 内存相关

- 没有 numpy / pandas / opencv；Pillow 只维护一张 320×240 RGB 图。
- 按钮轮询 20 ms；画面 0.15 s 一次（约 6–7 fps）；灯 0.12 s 一次。
- 账本只有 SQLite 小表，查询只返回当前打开的条目；不累积遥感/日志数据。
- 日志 `data/ledger.log` 单文件 200 KB，自动轮转 1 份。
- 录音每次覆盖 `data/asr.wav`；播报最多一个 `aplay` 子进程。
- 没有后台线程；只有一个主循环和一个可选的子进程。

## 8. 路径约定

所有项目路径都从脚本所在目录出发：

```python
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
VOICE_DIR = os.path.join(BASE_DIR, "assets", "voice")
```

因此从任何目录运行都可以；不写死 `/home/orangepi/...`。系统字体与 `/dev/spidev*`
属于系统设备路径，用 `os.path.join` 拼接系统字体候选；SPI 设备名通过参数传入。

## 9. 已知边界

- ST7789 使用 **18-bit RGB666**，避免逐像素转 RGB565；如果你的屏初始化只支持 16-bit，
  画面可能偏色/错位，需要改 `St7789._init()` 的 `0x3A` 和发送格式。
- 屏方向/颜色不对：先试 `--madctl 0x00` 或 `0xA0`，再试 `--no-invert`。
- OPi.GPIO 的软件 SPI 太慢，所以 `--gpio opi` 时默认关闭灯环；需要灯就用
  `wiringpi`/`lgpio`，或自行把 APA102 接到独立硬件 SPI。
- 没有做触摸；输入只有两个键 + 可选麦克风。
- 云端 ASR 端点不预置；没有配置时是演示模式，不会假装识别。
