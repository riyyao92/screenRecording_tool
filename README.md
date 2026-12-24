<<<<<<< HEAD
# 截图 & 录屏工具

一个 Windows 桌面小工具，支持：

- 全屏 / 指定窗口 / 框选区域截图
- 录制屏幕、指定窗口或框选区域
- 录制系统声音和/或麦克风
- 导出 720p 或 1080p 的 MP4 视频

## 安装与运行

```bash
pip install -r requirements.txt
python screenRecording_tool.py
```

## 打包为 exe

```bash
pyinstaller -F -w --name ScreenTool --collect-all soundcard --collect-all imageio_ffmpeg screenRecording_tool.py
```

## 运行环境

Windows 10/11，Python 3.9+。
=======
# screenRecording_tool
Screenshots and Screen Recording
>>>>>>> 82c7c7c9b0b8f5c29a3fbc56b0416d103b0b2a23
