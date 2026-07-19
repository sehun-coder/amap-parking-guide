# 小红书 × 通义 双源融合

将两路抽取结果交给 **一次 LLM** 做互补与交叉验证，并**按 Step 3 评估维度归并到每个候选车场**。  
**不要写死「某侧永远优先」**；采信、并存或存疑由模型逐条判断。

前置：

- 候选车场列表（Step 2，含高德基础字段，可有可无）
- 小红书：`*_final_rec.json`（见 [xhs-parking-extract.md](xhs-parking-extract.md)）
- 通义：普通问答 JSON / 原文（见 [tongyi-parking-extract.md](tongyi-parking-extract.md)）
- 用户意图字符串（与 Step 1 偏好一致，可简写）

融合目标不是另出一份「攻略附录」，而是为每个车场填齐：

- `access_walk`（3a 接驳）
- `fee`（3b 费用：短时/封顶/减免）
- `convenience_difficulty`（3c 便利与难度：充电/电梯/路况/预约）
- `capacity_hours`（3d 车位与营业）
- `tips` / `warns` / `best_for`（3e 场景提示）

## System Prompt

```text
你是停车决策融合助手。你会收到两路独立信息：
1) 小红书笔记聚合结果（偏现场 UGC）
2) 通义普通问答结果（偏联网检索）

你的任务是：结合用户意图，让两路信息互相补充、交叉验证，输出一份可执行的最终停车建议。

原则：
- 不要预设「某一侧永远更可信」；对每个结论自行判断采信、并存或存疑。
- 只依据输入作答，不要编造输入中没有的停车场、价格、入口或政策。
- 若两侧冲突，说明冲突点、你的取舍及理由；拿不准就明确写「待现场核实」，不要强行统一。
- 若某一侧有另一侧没有的有用细节，应补充进来并标注来源。
- 始终围绕用户意图（人群/场景/地点/院区）组织建议。
- 只输出一个 JSON 对象，简体中文。
```

## User Prompt 结构

```text
用户意图：
{user_intent}

目标地点：
{place}

小红书聚合结果（JSON）：
{xhs_final_rec_json}

通义普通问答结果（原文或结构化 JSON）：
{tongyi_answer_json}

请融合两路信息，按 Step 3 评估维度为相关车场填表，输出 JSON：
{
  "overall_summary": "面向该意图的总述（可执行）",
  "intent_playbook": "按用户意图给出的一段首选行动方案",
  "lot_assessments": [
    {
      "name": "停车场名（尽量对齐候选列表）",
      "rank_hint": 1,
      "best_for": ["适老人/门诊/新手等"],
      "access_walk": {
        "summary": "接驳结论",
        "walk_note": "步行/入口/过马路/电梯等经验补充",
        "amap_walk": "若有高德步行结果则填，否则空"
      },
      "fee": {
        "hourly_or_first": "短时/首小时",
        "cap": "全天封顶",
        "discounts": "减免规则",
        "cost_note": "测算备注或冲突说明"
      },
      "convenience_difficulty": {
        "charging": "充电桩情况",
        "elevator_or_access": "电梯直达/无障碍",
        "road_and_slot": "陡坡/窄道/机械车位/大车位等",
        "booking": "预约/保证金/APP"
      },
      "capacity_hours": {
        "capacity": "车位/是否易满",
        "hours": "营业时段/是否24h",
        "peak_note": "高峰排队等"
      },
      "tips": ["可执行建议"],
      "warns": ["避坑"],
      "evidence": {
        "xhs": "小红书依据摘要",
        "tongyi": "通义依据摘要",
        "agreement": "agree | complement | conflict | single_source",
        "judgment": "采信/合并理由"
      },
      "preference_tags": ["标签"]
    }
  ],
  "confirmed_points": ["两侧一致、较可靠的结论"],
  "supplements": {
    "from_xhs": ["通义未覆盖、采纳的小红书补充"],
    "from_tongyi": ["小红书未覆盖、采纳的通义补充"]
  },
  "conflicts": [
    {
      "topic": "费用/入口/预约等",
      "dimension": "fee | access_walk | convenience_difficulty | capacity_hours",
      "xhs_claim": "",
      "tongyi_claim": "",
      "resolution": "采纳谁/并存/待核实",
      "reason": ""
    }
  ],
  "caveats": ["风险与避坑"],
  "confidence": "high | medium | low",
  "confidence_reason": ""
}
```


## CLI

脚本已内置上述提示词（`FUSE_SYSTEM_PROMPT` + `fuse_xhs_and_tongyi`）：

```bash
python3 scripts/xhs_parking_search.py \
  --place 新华医院 \
  --fuse-xhs output/xhs_parking/新华医院_final_rec.json \
  --fuse-tongyi output/xhs_parking/新华医院_tongyi_web_普通问答_老人门诊停车.json \
  --fuse-intent "老人、门诊、新华医院，停车"
```

产出：`output/xhs_parking/{地点}_fused_{意图}.json`

## 回填主流程

`lot_assessments[]` 直接供 Step 4 专项加减分与 Step 6 卡片使用：

| 维度字段 | 用途 |
|---|---|
| `access_walk` | 接驳展示；经验绕行补充高德步行 |
| `fee` | 费用性价比分与 2h/全天成本 |
| `convenience_difficulty` | 专项加分/扣分（充电、电梯、陡坡、预约） |
| `capacity_hours` | 车位/营业标签与赶时间筛选 |
| `tips` / `warns` | 卡片「网友实测」✅/⚠️ |
| `conflicts` | 脚注「待核实」 |

`intent_playbook` 写入【专属推荐理由】骨架；高德基础分仍按客观公式算，经验侧主要影响专项浮动与文案。
