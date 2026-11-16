import io
import re
import zipfile

from .domain import EVIDENCE_FIELDS, demonstrations

LABELS = {"explicit": "原视频明确表达", "observed": "画面观察", "inferred": "AI 推断", "user": "用户填写"}
FIELDS = {"sets": "组数", "reps": "次数", "duration_seconds": "持续秒数", "rest_seconds": "休息秒数",
          "rationale": "编排理由", "intensity": "强度（RM / %1RM / RPE / RIR）", "relationship": "平替依据"}


def filename(name, entity_id):
    """生成安全且带编号后缀的文件名。"""
    clean = re.sub(r'[<>:"/\\|?*\[\]#\r\n]', "_", name).strip(" .")[:65] or "未命名"
    return f"{clean} · {entity_id[:8]}"


def evidence_line(ev, sources):
    """将一条证据格式化为 Markdown 行。"""
    result = f"{str(ev['value']).replace(chr(10), ' ')}（{LABELS[ev['kind']]}"
    if ev.get("needs_review"):
        result += "，待确认"
    result += "）"
    scopes = {"creator_actual": "博主实际完成", "example": "举例", "opinion": "博主观点",
              "teaching": "博主讲解", "prescription": "原视频安排", "unknown": "用途待核对"}
    if ev.get("scope") in scopes:
        result += " · " + scopes[ev["scope"]]
    source = sources.get(ev.get("source_id"))
    if source:
        result += f" · 来源：{source.get('title') or source['id']}"
        if source.get("url"):
            # Original public platform URL only; never export local access tokens.
            result += f" <{source['url']}>"
    if ev.get("start_seconds") is not None:
        seconds = ev["start_seconds"]
        result += f" · {int(seconds // 60):02d}:{seconds % 60:05.2f}"
    if ev.get("quote"):
        result += " · 依据：" + ev["quote"].replace("\n", " ")
    return result


def demonstration_line(clip, sources):
    """将一条视频示范片段格式化为 Markdown 行。"""
    source = sources.get(clip["source_id"], {})
    result = f"示范来源：{source.get('title') or clip['source_id']}"
    if source.get("url"):
        result += f" <{source['url']}>"
    else:
        result += "（本地视频，请在练记中回看）"
    start = clip["start_seconds"]
    result += f" · {int(start // 60):02d}:{start % 60:05.2f}"
    if clip.get("end_seconds") is not None:
        end = clip["end_seconds"]
        result += f"–{int(end // 60):02d}:{end % 60:05.2f}"
    return result


def export_wiki(db) -> bytes:
    """导出全部动作与训练为压缩包字节。"""
    exercises = db.list("exercises")
    plans = [plan for plan in db.list("plans") if not plan.get("deleted_at")]
    sources = {s["id"]: s for s in db.list("sources")}
    names = {ex["id"]: filename(ex["name"] + (f" · {ex['variant']}" if ex.get("variant") else ""), ex["id"])
             for ex in exercises}
    plan_names = {p["id"]: filename(p["title"], p["id"]) for p in plans}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("开始.md", "# 训练 Wiki\n\n网页数据为主版本；本导出不反向同步。\n\n" +
                         "\n".join(f"- [[训练/{plan_names[p['id']]}]]" for p in plans))
        for exercise in exercises:
            lines = [f"# {exercise['name']}", "", f"- 变式：{exercise.get('variant') or '未注明'}",
                     f"- 器械：{exercise.get('equipment') or '未注明'}",
                     f"- 别名：{'、'.join(exercise.get('aliases', [])) or '无'}",
                     f"- 核对状态：{'已核对' if exercise.get('verified') else '待核对'}", "", "## 来源要点", ""]
            lines.extend("- " + evidence_line(ev, sources) for ev in exercise.get("evidence", []))
            lines += ["", "## 视频示范", ""]
            lines.extend("- " + demonstration_line(clip, sources) for clip in demonstrations(exercise))
            lines += ["", "## 我的笔记", "", exercise.get("notes", ""), "", "## 所在训练", ""]
            lines.extend(f"- [[训练/{plan_names[p['id']]}]]" for p in plans
                         if any(item.get("exercise_id") == exercise["id"] for item in p["items"]))
            archive.writestr(f"动作/{names[exercise['id']]}.md", "\n".join(lines))
        for plan in plans:
            lines = [f"# {plan['title']}", "", f"类型：{'博主原计划' if plan['kind'] == 'original' else '个人方案'}", ""]
            if plan.get("parent_plan_id") in plan_names:
                lines += [f"基于：[[训练/{plan_names[plan['parent_plan_id']]}]]", ""]
            source = sources.get(plan.get("source_id"))
            if source and source.get("url"):
                lines += [f"原视频：<{source['url']}>", ""]
            if plan.get("summary"):
                lines += [plan["summary"], ""]
            for group in plan.get("combinations", []):
                titles = {item["id"]: item["name"] for item in plan["items"]}
                lines += [f"## 组合：{group['title']}", "", " → ".join(titles[i] for i in group["item_ids"]),
                          "- 整体组数：" + (evidence_line(group["sets"], sources) if group.get("sets") else "未说明"),
                          "- 关系依据：" + evidence_line(group["evidence"], sources), ""]
            for field, title in (("overview", "视频总览"), ("intensity", "总体强度依据"), ("issues", "待核对的问题")):
                if plan.get(field):
                    lines += [f"## {title}", ""]
                    lines += ["- " + evidence_line(ev, sources) for ev in plan[field]] + [""]
            item_names = {item["id"]: item["name"] for item in plan["items"]}
            main_index = 0
            for item in plan["items"]:
                name = names.get(item.get("exercise_id"))
                if item.get("role", "main") == "alternative":
                    heading = f"可选平替（替代 {item_names.get(item.get('alternative_to'), '待确认动作')}）："
                elif item.get("role") == "reference":
                    heading = "个人准备 / 参考："
                else:
                    main_index += 1
                    heading = f"{main_index}. "
                lines += [f"## {heading}" + (f"[[动作/{name}|{item['name']}]]" if name else item["name"]), ""]
                if item.get("group"):
                    lines.append(f"- 组合：{item['group']}")
                lines.extend("- " + demonstration_line(clip, sources) for clip in demonstrations(item))
                if item.get("source_notes"):
                    lines += ["### 博主实际表现、举例与个人说明（不作为默认处方）", ""]
                    lines += ["- " + evidence_line(ev, sources) for ev in item["source_notes"]]
                for field in EVIDENCE_FIELDS:
                    ev = item.get(field)
                    if ev or field in ("sets", "reps"):
                        lines.append(f"- {FIELDS[field]}：" + (evidence_line(ev, sources) if ev else "未说明"))
                lines += ["- " + evidence_line(ev, sources) for ev in item["cues"]] + [""]
            lines += ["## 备注", ""] + ["- " + note for note in plan.get("notes", [])]
            archive.writestr(f"训练/{plan_names[plan['id']]}.md", "\n".join(lines))
    return output.getvalue()
