<div align="center">

# ComfyUI zyd232 Nodes — Wiki

[![English](https://img.shields.io/badge/English-Wiki-blue)](Home)

</div>

欢迎来到 **ComfyUI zyd232 Nodes** 的 Wiki！这里以**节点为单位**介绍每个节点的具体功能、输入输出、参数说明与使用技巧。

> 本 Wiki 由项目内 [`wiki/`](https://github.com/zyd232/comfyui-zyd232-nodes/tree/main/wiki) 目录自动同步生成，可通过 GitHub Actions 保持与代码同步更新。

---

## 📚 节点索引

| 节点名称 | 类别 | 功能简介 | 文档 |
|---------|------|---------|------|
| **LLM Text Generator** | `zyd232 Nodes/LLM` | 连接任意 OpenAI 兼容 LLM 服务进行文本生成，支持多图/视频/音频、流式显示、配置预设、结果锁定与手动卸载按钮 | [📄 查看文档](LLM-Text-Generator-简中) |
| **LLM Unload** | `zyd232 Nodes/LLM` | 向 LLM Server 发送 unload 信号，从显存卸载模型。所有参数均来自 LLM Text Generator 所保存的 config preset。支持选择要卸载的特定模型 | [📄 查看文档](LLM-Unload-简中) |
| **Images Pixels Compare** | `zyd232 Nodes` | 像素级比较两张图片是否完全相同，输出布尔值 | [📄 查看文档](Images-Pixels-Compare-简中) |
| **Save Preview Images** | `zyd232 Nodes` | 保存图片（PNG/JPG），支持质量、元数据、自定义路径、工作流 JSON 与预览 | [📄 查看文档](Save-Preview-Images-简中) |
| **Mask Batch Blend** | `zyd232 Nodes` | 将多个 Mask 通过 add / max / average 操作合并为一个 | [📄 查看文档](Mask-Batch-Blend-简中) |
| **Merge LoRA Stacks** | `zyd232 Nodes` | 将多个 lora_stack 输入合并为一个 lora_stack 输出，左侧输入为动态输入（Autogrow），可自由增加 | [📄 查看文档](Merge-LoRA-Stacks-简中) |
| **Join Videos** | `zyd232 Nodes` | 按输入顺序把多段视频拼接为一段。文件路径与 VIDEO 两类输入均为动态输入（Autogrow），输出 VHS_FILENAMES 与 VIDEO，分段格式一致时无损拼接 | [📄 查看文档](Join-Videos-简中) |

---

## 🚀 快速开始

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/zyd232/ComfyUI-zyd232-Nodes.git
```

重启 ComfyUI，节点会出现在 **zyd232 Nodes** 分类中。

然后在节点搜索框中输入节点名称即可找到对应节点。

---

## 🧩 节点通用信息

所有节点均注册在 `zyd232 Nodes` 分类下，其中 LLM 节点位于子分类 `zyd232 Nodes/LLM`。

| 节点 | 类名（`NODE_CLASS_MAPPINGS` 键） |
|------|--------------------------------|
| LLM Text Generator | `zyd232 LLMGenerator` |
| LLM Unload | `zyd232 LLMUnload` |
| Images Pixels Compare | `zyd232 ImagesPixelsCompare` |
| Save Preview Images | `zyd232_SavePreviewImages` |
| Mask Batch Blend | `zyd232_MaskBatchBlend` |
| Merge LoRA Stacks | `zyd232 MergeLoraStacks` |
| Join Videos | `zyd232_JoinVideos` |

---

## 📖 各节点文档

- [LLM Text Generator](LLM-Text-Generator-简中)
- [LLM Unload](LLM-Unload-简中)
- [Images Pixels Compare](Images-Pixels-Compare-简中)
- [Save Preview Images](Save-Preview-Images-简中)
- [Mask Batch Blend](Mask-Batch-Blend-简中)
- [Merge LoRA Stacks](Merge-LoRA-Stacks-简中)
- [Join Videos](Join-Videos-简中)

---

## 🌐 语言

- [English](Home)
- [简体中文](Home-简中)
