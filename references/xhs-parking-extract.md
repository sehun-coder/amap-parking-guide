# 小红书停车经验抽取

小红书是**检索 + 抓取**链路，不是自然对话。不要把通义的自然语言提示词套用到小红书搜索框。

脚本：`scripts/xhs_parking_search.py`

## 何时使用

Step 3 评估候选车场时，需要补充：入口怎么进、楼层分流、现场避坑、私人场/商场备选、近期价格口碑等 UGC 细节。

## 检索词规则（非 NL）

```text
{地点}停车攻略
```

例：`新华医院停车攻略`

- 地点用用户意图中的目的地简称/常用名即可
- 不要拼「老人、门诊、…」逗号关键词串进搜索框
- 人群/场景偏好留给后续 LLM 结构化与聚合阶段使用

## 抓取与选帖规则

1. 复用本机 Chrome（固定调试端口 + 用户数据目录），保持登录态；未登录先等用户扫码
2. **首屏锁定平台排序前 5 篇**（必读，不因标题过滤跳过）
3. 滚动扩大候选池后，再按标题停车意图筛选 **额外 5 篇**（需含停车语义；地点相关；屏蔽明显其它医院串场）
4. 按 href 打开笔记，抓取正文 DOM（如 `#detail-desc`）
5. 默认抓完不 `quit` 浏览器，便于复用登录

## 单帖理解（LLM）

对每篇笔记正文做结构化抽取（正则仅作兜底），关注：

- `summary` / `parking_options` / `prices` / `places` / `times` / `tips`
- `preference_tags`、`audience`（儿科/成人门诊/急诊/久停等）
- `relevance_to_place`、`is_target_campus`（主院/分院）

## 多帖聚合（LLM）

将多篇结构化结果整合为 `*_final_rec.json`，字段包括：

- `overall_summary`、`campus_note`
- `ranked_recommendations[]`（name / best_for / price / access / pros / cons / preference_tags / source_notes）
- `scenario_playbooks`（儿科、成人门诊或急诊、久停、赶时间等）
- `price_conclusion`、`time_tips`、`preference_filter_ready_tags`

聚合只依据笔记输入，不编造。

## CLI 示例

```bash
# 抓取 + LLM 理解 + 聚合
python3 scripts/xhs_parking_search.py --place 新华医院

# 对已有 JSON 只做最终聚合
python3 scripts/xhs_parking_search.py \
  --enrich-json output/xhs_parking/新华医院_top10.json \
  --aggregate-only \
  --place 新华医院
```

## 产出路径

```text
output/xhs_parking/{地点}_topN.json      # 笔记明细（含 structured）
output/xhs_parking/{地点}_final_rec.json # 聚合推荐（供融合输入）
```

## 与通义的边界

| | 小红书 | 通义 |
|---|---|---|
| 输入形态 | 检索关键词 | 自然语言提问 |
| 强项 | 楼层、入口、分流、私人场、现场避坑 | 预约流程、政策口径、老人策略摘要 |
| 下游 | `*_final_rec.json` | 普通问答 JSON | 再进入 [parking-fuse.md](parking-fuse.md) |
