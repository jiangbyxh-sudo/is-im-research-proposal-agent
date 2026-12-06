# IS/IM 论文开题助手 · Render 预览

这个分支包含本地最新版的页面、检索代码和运行所需知识库。公开预览使用 T08 检索策略与匿名文献来源额度。模型综合、开题生成和密钥设置可在本地版使用。

在 Render 创建 Blueprint，选择本仓库的 `codex/render-preview` 分支。Blueprint 使用仓库根目录，启动 Python Web Service，并以 `/api/health` 检查服务是否就绪。免费实例空闲后可能休眠，首次访问可能需要等候唤醒。

本地启动（Python 3.12）：

```powershell
python '03-交付物/01-Demo/01-current/server.py' --port 8765
```
