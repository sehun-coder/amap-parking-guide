# amap-parking-guide · 短途自驾停车助手

输入目的地与停车偏好，结合高德客观数据 + 小红书 / 通义经验，输出 Top3 停车场卡片。

## 文档

- **使用教程**：[使用教程.md](使用教程.md)（配置、怎么问、经验脚本三步走）
- 主流程：[SKILL.md](SKILL.md)
- 小红书抽取（关键词检索，非对话）：[references/xhs-parking-extract.md](references/xhs-parking-extract.md)
- 通义抽取（自然语言普通问答）：[references/tongyi-parking-extract.md](references/tongyi-parking-extract.md)
- 双源融合（LLM 自行裁决）：[references/parking-fuse.md](references/parking-fuse.md)

## 经验抽取脚本

```bash
# 小红书抓取 + 聚合
python3 scripts/xhs_parking_search.py --place 新华医院

# 双源融合（需已有 final_rec + 通义普通问答 JSON）
python3 scripts/xhs_parking_search.py \
  --place 新华医院 \
  --fuse-xhs output/xhs_parking/新华医院_final_rec.json \
  --fuse-tongyi output/xhs_parking/新华医院_tongyi_web_普通问答_老人门诊停车.json \
  --fuse-intent "老人、门诊、新华医院，停车"
```

依赖：Chrome + `DrissionPage`；融合需 DashScope / 百炼 API Key。

## Repository

https://github.com/sehun-coder/amap-parking-guide
