# Open-XiaoAI fork 桥接镜像构建（音频格式兼容的唯一路）

> **为什么必须 fork 源码构建**：fork（layerboyzl）客户端音频用**二进制帧 + 心跳 + 断线重连**，
> 必须配 fork 源码构建的桥接。预构建镜像 `idootop/open-xiaoai-xiaozhi` 是上游原版，
> **解不开 fork 客户端的音频格式**——症状：文本通道通（「召唤小智」唤醒成功），
> 但 KWS/ASR 拿不到有效音频（rx_bytes 持续流但 KWS 低 CPU、唤醒词不触发、唤醒后立刻退出）。

## 1. 取 fork 源码

本网络 `git clone` 可能失败（ghfast.top DNS 解析失败）→ 用 codeload tarball 直连：

```sh
curl -sL https://codeload.github.com/layerboyzl/open-xiaoai/tar.gz/refs/heads/main -o /tmp/open-xiaoai.tgz
tar -xzf /tmp/open-xiaoai.tgz --strip-components=1 -C /opt/open-xiaoai-src
```

## 2. 模型不在 fork 源码里（Git LFS）

`xiaozhi/models/` 只有 keywords.txt。从预构建容器 `docker cp`（比重新下载可靠）：

```sh
docker cp open-xiaoai-bridge:/app/xiaozhi/models/. <build>/examples/xiaozhi/xiaozhi/models/
```

- `tokens.txt` 用预构建镜像的 **56KB 完整版**（fork 仓库 `examples/kws/tokens.txt` 的 1.6KB 是另一个用途，别混）。

## 3. 国内源（构建期）

| 依赖 | 镜像源 |
|---|---|
| PyPI | 清华 `PIP_INDEX_URL` / `UV_DEFAULT_INDEX` |
| cargo | `rsproxy.cn`（`.cargo/config.toml`） |
| rustup | `RUSTUP_DIST_SERVER=https://rsproxy.cn`（static.rust-lang.org 慢/卡） |
| onnxruntime（运行期，GitHub Releases） | `gh-proxy.com` |

## 4. 构建

```sh
cd /opt/open-xiaoai-src/examples/xiaozhi
docker build -t open-xiaoai-bridge:local .
```

## 5. 运行

```sh
docker run -d --name open-xiaoai-bridge --restart unless-stopped \
  -e PYTHONUNBUFFERED=1 \
  -p 192.168.31.233:14399:4399 \
  -v /opt/open-xiaoai/config.py:/app/config.py:ro \
  open-xiaoai-bridge:local
```

> `config.py` **必须挂载**（镜像里没有，不挂会 `ModuleNotFoundError: No module named 'config'` 崩溃循环）；
> `-e PYTHONUNBUFFERED=1`（否则 docker logs 零输出，误判成「没起来」）。

## 6. config.py 要点

```python
xiaozhi.WEBSOCKET_URL = "ws://172.18.0.6:8000/"   # 指向本 server
wakeup.keywords = ["天猫精灵"]
barge_in.echo_reference = False                    # LX06 必须 False
vad.no_reply_timeout = 3600                        # 禁用「我没听清」抢先播报
```
