# 扣子（Coze）工作流集成指南

<div align="center">

**将 CapCut Mate 的剪映能力接入扣子，用可视化工作流完成从素材到成片的自动化创作。**

[返回 README](README.zh.md) · [官方插件](https://www.coze.cn/store/plugin/7576197869707722771) · [在线案例](https://www.jcaigc.cn/cases)

</div>

---

## 简介

CapCut Mate 将剪映草稿的完整编辑能力封装为标准 RESTful API：创建草稿、添加视频 / 音频 / 图片 / 字幕、设置特效与关键帧，直至云端渲染成片。

接入扣子后，这些接口会以插件工具的形式出现在智能体和工作流中。无需编写代码，只需拖拽节点、映射参数，即可搭建一条从文案、素材到成片的自动化视频创作链路。

## 准备工作

| 事项 | 说明 |
|------|------|
| 扣子账号 | 在 [扣子平台](https://www.coze.cn/home) 注册并登录 |
| CapCut Mate 服务 | 完成[部署](README.zh.md#快速开始)，并确保服务可被扣子访问；本地部署需要配置公网访问 |
| `openapi.yaml` | 位于项目根目录，包含全部接口定义，导入插件时使用 |

> **提示**：`openapi.yaml` 中的默认服务地址为官方在线服务 `https://capcut-mate.jcaigc.cn/openapi/capcut-mate/v1`。如果你使用自建服务，请在导入前修改 `servers` 中的地址，或在导入后编辑插件的「插件 URL」。

## 导入插件

> 如果直接使用官方在线服务，可在[扣子插件商店](https://www.coze.cn/store/plugin/7576197869707722771)添加「剪映小助手」，跳过本节；如需接入自建服务或保持接口最新，请按以下步骤导入 `openapi.yaml`。

### 1. 进入插件资源库

登录扣子后，在左侧导航栏进入 **资源库**，切换到 **插件** 页签。

<p align="center">
  <img src="./assets/coze1.png" alt="进入资源库并切换到插件页签" width="960">
</p>

### 2. 新建插件

点击右上角的 **+ 资源**，选择 **插件**；也可以直接点击页面右上角的 **导入**。

<p align="center">
  <img src="./assets/coze2.png" alt="通过 + 资源菜单新建插件" width="700">
</p>

### 3. 选择导入方式

在「新建插件」面板右上角点击 **导入**。

<p align="center">
  <img src="./assets/coze3.png" alt="在新建插件面板中点击导入" width="500">
</p>

### 4. 上传接口文件

切换到 **本地文件**，上传项目根目录下的 `openapi.yaml`。

<p align="center">
  <img src="./assets/coze4.png" alt="上传 openapi.yaml 文件" width="570">
</p>

### 5. 确认上传

文件显示「上传成功」后，点击 **下一步**。

<p align="center">
  <img src="./assets/coze5.png" alt="上传成功后点击下一步" width="570">
</p>

### 6. 确认插件信息

核对插件名称、描述、插件 URL 与 Header 列表。建议将图标替换为自己的品牌 Logo，确认无误后点击 **确认**。

<p align="center">
  <img src="./assets/coze6.png" alt="确认插件信息" width="570">
</p>

### 7. 启用子插件

导入完成后进入插件详情页，逐个打开工具右侧的 **启用** 开关，并点击试运行确认接口可以正常调用。

<p align="center">
  <img src="./assets/coze7.png" alt="启用全部子插件" width="900">
</p>

## 在扣子中使用

插件启用后，可在智能体和工作流中直接调用：

- **智能体**：在编排页的「插件」区域添加「剪映小助手」，模型会按对话内容自动选择工具。
- **工作流**：在画布中添加「插件」节点，选择「剪映小助手」及具体工具，再将上游节点的输出映射到接口参数。

一条典型的视频生成链路如下：

| 阶段 | 推荐接口 | 说明 |
|------|----------|------|
| 创建草稿 | `create_draft` | 设置画布尺寸，获得 `draft_url` |
| 添加素材 | `add_videos` / `add_audios` / `add_images` / `add_captions` | 视频、音频、图片与字幕 |
| 添加效果 | `add_effects` / `add_keyframes` / `add_masks` | 特效、关键帧、遮罩等 |
| 保存草稿 | `save_draft` | 持久化编辑内容 |
| 提交渲染 | `gen_video` | 云端异步渲染成片 |
| 查询进度 | `gen_video_status` | 轮询任务状态直至完成 |

> 各接口的请求参数与返回结构见 [API 接口文档](README.zh.md#api-接口文档)，或访问已部署服务的 `/docs` 交互式文档。

## 常见问题

**导入后工具显示「下线」或试运行失败？**

确认 CapCut Mate 服务已启动、插件 URL 指向正确的服务地址，并且扣子可以访问该地址。

**如何切换到自建服务？**

修改 `openapi.yaml` 中 `servers` 的地址后重新导入，或在插件详情中直接编辑「插件 URL」。

**为什么工作流中找不到某个工具？**

新导入的子插件默认未启用。请在插件详情页打开对应工具的「启用」开关。

## 相关资源

- [⭐ 剪映小助手 Skill](https://github.com/Hommy-master/capcut-mate-skill)
- [🔌 剪映小助手 - 扣子插件](https://www.coze.cn/store/plugin/7576197869707722771)
- [🔗 在线案例](https://www.jcaigc.cn/cases)

---

[← 返回 README](README.zh.md)
