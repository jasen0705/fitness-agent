"""多周训练周期：日期是预测，完成来自实际记录，模型只能提议或准备草稿。"""
import json
from copy import deepcopy
from datetime import date, timedelta
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, model_validator

from .chat_threads import context_key
from .context_management import fingerprint
from .db import now
from .memory import active_memories, list_memories
from .models import StrictModel
from .personal_records import active_body_constraints
from .training_analytics import shanghai_today
from .training_calendar import TargetDate, resolve_target_date
from .training_sheets import clean_setup, decorate, readiness

VERSION = "training-program-v2"
PROGRAM_TOOLS = frozenset({"get_training_program", "propose_training_program", "prepare_program_training"})
NOTICE = "日历是预计安排，漏练顺延；日期经过不代表训练完成。每次只准备当前训练草稿，重量须按届时实际记录和既有规则重新核对。饮食目标、实际记录、就绪和开始均不自动改变。"
MISSING_SCOPE = "missing仅检查训练单的组数、目标次数/时长、重量及休息等执行字段，不核实实际记录的重量口径、余力、进阶规则或身体适用性；空列表不表示这些已核对。"


class ProgramTemplate(StrictModel):
    """标题必须唯一匹配原训练单，不猜最新一份或使用周期生成的实例作模板。"""
    id: str | None = Field(default=None, min_length=1, max_length=128)
    query: str = Field(default="", max_length=150)
    mode: Literal["auto", "repeat", "lighter"] = Field(default="auto", description="届时按已存规则进阶/维持/减轻，不填写未来重量")

    @model_validator(mode="after")
    def selector(self):
        """规范化后只能选择编号或标题之一。"""
        self.id = self.id.strip() if self.id else None
        self.query = self.query.strip().lower()
        if bool(self.id) == bool(self.query):
            raise ValueError("模板id/query必须且只能提供一个")
        return self


class ProgramPreparation(StrictModel):
    """周期从起始日顺序重复，null为明确休息；不接受未来加重量或完成状态。"""
    title: str = Field(min_length=1, max_length=100)
    start_date: TargetDate
    weeks: int = Field(ge=1, le=52, strict=True)
    cycle: list[ProgramTemplate | None] = Field(min_length=1, max_length=28,
        description="从start_date起逐日循环，每项为训练单id/query或null休息；weeks决定原计划总日数，不跳过休息日")
    source_quote: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=600)
    replace_pending: bool = Field(default=False, strict=True)
    replaces_program_id: str | None = Field(default=None, min_length=1, max_length=128,
        description="明确替换已采用周期时传；旧记录保留，新周期重新从start_date开始，不能暗中拼接")

    @model_validator(mode="after")
    def training_required(self):
        """至少有一个训练日；纯休息不创建伪训练周期。"""
        if not any(self.cycle):
            raise ValueError("周期至少需要一个训练日")
        return self


class ProgramQuery(StrictModel):
    """不带编号列目录；带编号读取当前周期或同主题候选，默认从当前日分页。"""
    id: str | None = Field(default=None, min_length=1, max_length=128)
    offset: int | None = Field(default=None, ge=0, le=364, strict=True)
    limit: int = Field(default=7, ge=1, le=28, strict=True)


class ProgramLoadCheck(StrictModel):
    """显式选择准备草稿时是否一并评估负荷，不改变默认仅准备行为。"""
    assess_load: bool = Field(default=False, strict=True, description="准备并按历史安排负荷时true；仅准备草稿false")


class ProgramIdentity(ProgramLoadCheck):
    """只能准备本周期当前需要完成的训练，不能指定未来序号绕过实际记录。"""
    id: str = Field(min_length=1, max_length=128)


class ProgramDecision(StrictModel):
    """采用或拒绝只使用所见候选，不夹带修改。"""


class ProgramControl(StrictModel):
    """暂停、恢复或取消由本人执行，版本冲突不覆盖，保留原训练与审计。"""
    revision: int = Field(ge=1, strict=True)
    action: Literal["pause", "resume", "cancel"]


class ProgramCompletion(StrictModel):
    """本人把已导入分组对应到当前轮，显式声明完整；模型无此写权限。"""
    revision: int = Field(ge=1, strict=True)
    index: int = Field(ge=0, le=363, strict=True)
    context_version: str = Field(min_length=64, max_length=64)
    external_session_id: str = Field(min_length=1, max_length=128)
    source_version: str = Field(min_length=64, max_length=64)
    complete: bool = Field(strict=True)


def template_at(conn, db, identity):
    """检查当前来源仍可用，返回采用时需要冻结的执行配置和其完整版本。"""
    sheet = db.read(conn, "sheets", identity)
    plan = db.read(conn, "plans", sheet["plan_id"]) if sheet else None
    if not sheet or sheet.get("deleted_at") or not plan or plan.get("deleted_at") or sheet.get("program_occurrence"):
        raise HTTPException(409, "周期模板来源不存在、已删除或是周期实例")
    if sheet["status"] not in {"draft", "ready"}:
        raise HTTPException(409, "请用尚未开始的训练单准备周期模板")
    return sheet, plan


def program_basis_at(conn, db, config, body):
    """同快照绑定模板、周期、参与安排的记忆与身体限制；参考原话不挤占核对覆盖。"""
    if date.fromisoformat(config["start_date"]) < shanghai_today():
        raise HTTPException(409, "周期开始日期已过去，请重新准备")
    templates, sources = {}, []
    for identity in dict.fromkeys(i for i in config["cycle"] if i):
        sheet, plan = template_at(conn, db, identity)
        templates[identity] = {k:deepcopy(sheet.get(k)) for k in ("plan_id", "title", "plan", "choices", "order")}
        templates[identity].update(setup=[clean_setup(r) for r in sheet["setup"]], excluded=sheet.get("excluded", []),
            dissolved_group_ids=sheet.get("dissolved_group_ids", []))
        sources.append([sheet,plan])
    active = [p for p in db.list("training_programs", connection=conn) if p["status"] == "active"]
    replacing = db.read(conn, "training_programs", config["replaces_program_id"]) if config.get("replaces_program_id") else None
    if replacing and replacing["status"] not in {"active", "paused"} or config.get("replaces_program_id") and not replacing:
        raise HTTPException(409, "指定旧周期不可替换")
    if any(p["id"] != config.get("replaces_program_id") for p in active):
        raise HTTPException(409, "已有活动周期，明确替换它或先暂停后再准备")
    constraints = active_body_constraints(db, connection=conn)
    memories = active_memories(db, body, {"limit":100}, connection=conn, planning_only=True)
    scope = dict(zip(("kind","id"),context_key(body.session_id,body.thread_id),strict=True))
    memory_sources = [r for r in list_memories(db,"active",connection=conn)
        if r["use_for_planning"] and (r["scope"]!="session" or r["context"]==scope)]
    version = fingerprint([VERSION,shanghai_today().isoformat(),config,sources,active,replacing,constraints,memory_sources,memories])
    return templates, version, {"constraints":constraints,"memories":memories,
        "memory_coverage":{"included":len(memories),"total":len(memory_sources),"truncated":len(memory_sources)>len(memories)}}


def proposal_at(conn, db, identity, body=None):
    """重读候选头及全部来源；历史采用回执不冒充当前活动周期。"""
    row = db.read(conn, "training_program_proposals", identity)
    if not row or body is not None and row["source_context"] != list(context_key(body.session_id, body.thread_id)):
        raise HTTPException(404, "当前主题没有该周期候选")
    valid = False
    if row["status"] == "pending":
        from types import SimpleNamespace

        source_body = body or SimpleNamespace(session_id=row["source_context"][1] if row["source_context"][0]=="training" else None,
            thread_id=row["source_context"][1] if row["source_context"][0]=="chat" else None)
        try:
            _, version, _ = program_basis_at(conn,db,row["config"],source_body)
            valid = version == row["context_version"] and (db.read(conn,"training_program_heads",row["head_id"]) or {}).get("id")==identity
        except (HTTPException,ValueError):
            valid = False
    return {**row,"status":"expired" if row["status"]=="pending" and not valid else row["status"],"adoption_ready":valid}


def proposal_view(row):
    """模型和核对卡保留日序、模板缺项及来源定位，省去完整视频和执行配置副本。"""
    return {k:row[k] for k in ("id","type","status","adoption_ready","config","preview","reason","based_on","replaced_by","saved_program_id","context_version") if k in row}


def propose_program(db, body, args, *, reference_date=None):
    """一次定位模板并保存待确认周期；显式续改才能替换同主题有效前继。"""
    args = ProgramPreparation.model_validate(args)
    if body.session_id:
        raise HTTPException(422, "请在普通主题准备周期，不能在进行中会话创建多周安排")
    if not args.source_quote.strip() or args.source_quote.strip() not in body.text:
        raise HTTPException(422, "source_quote必须逐字摘自当前本人消息，包括原引号；可只摘短片段，不要改写或替换标点")
    payload = args.model_dump(mode="json")
    identity = "program-proposal:"+fingerprint([body.request_id,list(context_key(None,body.thread_id)),payload])[:32]
    head = fingerprint(list(context_key(None,body.thread_id)))
    with db.transaction() as conn:
        if db.read(conn,"training_program_proposals",identity):
            return proposal_view(proposal_at(conn,db,identity,body))
        cycle = []
        for entry in args.cycle:
            if entry is None:
                cycle.append(None)
            elif entry.id:
                cycle.append(entry.id)
            else:
                rows = conn.execute("SELECT id FROM entities WHERE kind='sheets' AND json_extract(data,'$.program_occurrence') IS NULL "
                    "AND json_extract(data,'$.deleted_at') IS NULL AND json_extract(data,'$.status') IN ('draft','ready') "
                    "AND instr(lower(json_extract(data,'$.title')),?)>0 LIMIT 2",(entry.query,)).fetchall()
                if len(rows)!=1:
                    raise HTTPException(409,"训练单标题没有唯一匹配，请明确模板")
                cycle.append(rows[0]["id"])
        start = resolve_target_date(args.start_date,reference_date)
        config = {"title":args.title,"start_date":start.isoformat(),"weeks":args.weeks,"cycle":cycle,
            "modes":[e.mode if e else None for e in args.cycle],"replaces_program_id":args.replaces_program_id}
        templates,version,context = program_basis_at(conn,db,config,body)
        pointer = db.read(conn,"training_program_heads",head)
        previous = proposal_at(conn,db,pointer["id"],body) if pointer else None
        pending = previous if previous and previous["status"]=="pending" else None
        if bool(pending)!=args.replace_pending:
            raise HTTPException(409,"已有候选，明确续改需replace_pending=true" if pending else "没有可续改的当前候选")
        preview = {"templates":[{"id":i,"title":s["title"],"missing":readiness(s)["missing"][:10],"missing_count":len(readiness(s)["missing"])} for i,s in templates.items()],
            "calendar":[{"index":n,"date":(start+timedelta(days=n)).isoformat(),"template_id":cycle[n%len(cycle)],
                "mode":config["modes"][n%len(cycle)]} for n in range(min(14,args.weeks*7))],
            "total_days":args.weeks*7,"training_days":sum(cycle[n%len(cycle)] is not None for n in range(args.weeks*7)),"notice":NOTICE,"missing_scope":MISSING_SCOPE}
        row = {"id":identity,"type":"proposal","status":"pending","head_id":head,"source_context":list(context_key(None,body.thread_id)),
            "config":config,"templates":templates,"context_version":version,"preview":preview,"source_quote":args.source_quote,"reason":args.reason,
            "based_on":pending["id"] if pending else None,"created_at":now()}
        db.write(conn,"training_program_proposals",identity,row)
        db.write(conn,"training_program_heads",head,{"id":identity})
        if pending:
            db.write(conn,"training_program_proposals",pending["id"],{**pending,"status":"superseded","replaced_by":identity})
        return {**proposal_view(proposal_at(conn,db,identity,body)),"preparation_context":context}


def available_date(day, pauses):
    """暂停区间不消耗休息日；开放暂停没有可承诺的未来日期。"""
    for pause in pauses:
        if day >= date.fromisoformat(pause["start"]):
            if pause.get("end") is None:
                return None
            day = max(day, date.fromisoformat(pause["end"]))
    return day


def external_source_at(conn, db, identity):
    """外部完成绑定覆盖整组原始实际行；更正或删组后旧声明需重核。"""
    session = db.read(conn,"external_sessions",identity)
    rows = [json.loads(r["data"]) for r in conn.execute("SELECT data FROM entities WHERE kind='external_sets' AND json_extract(data,'$.session_id')=? ORDER BY id",(identity,))]
    if not session or session.get("deleted_at") or not rows or any(r["date"] != session["date"] for r in rows):
        raise HTTPException(409,"外部实际记录分组不可用或日期冲突")
    return {"id":identity,"date":session["date"],"title":session["title"],"recorded_sets":len(rows),"source_version":fingerprint([session,rows])}


def completion_at(conn, db, instance):
    """仅已完成且有实际组的本地会话，或本人确认且版本未变的外部组可推动周期。"""
    if instance.get("external"):
        try:
            current = external_source_at(conn,db,instance["external"]["id"])
            return current if current["source_version"]==instance["external"]["source_version"] else None
        except HTTPException:
            return None
    sheet = db.read(conn,"sheets",instance.get("sheet_id",""))
    session = db.read(conn,"sessions",sheet.get("session_id","")) if sheet else None
    if not sheet or sheet.get("deleted_at") or not session or session.get("deleted_at") or session.get("status")!="completed":
        return None
    records = [json.loads(r["data"]) for r in conn.execute("SELECT data FROM entities WHERE kind='sets' AND json_extract(data,'$.session_id')=? ORDER BY id",(session["id"],))]
    if not records:
        return None
    day = conn.execute("SELECT date(?,'+8 hours')",(session["created_at"],)).fetchone()[0]
    return {"id":session["id"],"date":day,"recorded_sets":len(records),"source_version":fingerprint([session,records])}


def program_state_at(conn, db, program, offset=None, limit=7):
    """从实际记录重建队列；未完成训练停留到今天，未来日期只做有界乐观预测。"""
    instances = {r["index"]:r for r in (json.loads(row["data"]) for row in conn.execute(
        "SELECT data FROM entities WHERE kind='training_program_instances' AND json_extract(data,'$.program_id')=?",(program["id"],)))}
    today,config = shanghai_today(),program["config"]
    cursor_day = date.fromisoformat(config["start_date"])
    cycle,total,rows,evidence = config["cycle"],config["weeks"]*7,[],[]
    stopped,current,eligible_since = False,total,None
    available = {}
    for identity in program["templates"]:
        try:
            template_at(conn,db,identity)
            available[identity] = True
        except HTTPException:
            available[identity] = False
    for index in range(total):
        identity = cycle[index%len(cycle)]
        cursor_day = available_date(cursor_day,program["pauses"]) if cursor_day else None
        instance = instances.get(index,{})
        actual = completion_at(conn,db,instance) if identity and instance else None
        valid = bool(actual and cursor_day and cursor_day <= date.fromisoformat(actual["date"]) <= today)
        if not stopped and (valid or identity is None and cursor_day and cursor_day < today):
            status = "completed" if valid else "elapsed_rest"
            day = actual["date"] if valid else cursor_day.isoformat()
            if actual:
                evidence.append(actual)
            cursor_day = date.fromisoformat(day)+timedelta(days=1)
        else:
            if not stopped:
                current,stopped = index,True
                eligible_since = cursor_day.isoformat() if cursor_day else None
                cursor_day = available_date(max(cursor_day,today),program["pauses"]) if cursor_day else None
                if program["status"] in {"cancelled","replaced"}:
                    cursor_day = None
            status = "rest" if identity is None else "next" if index==current else "projected"
            day = cursor_day.isoformat() if cursor_day else None
            if cursor_day:
                cursor_day += timedelta(days=1)
        rows.append({"index":index,"date":day,"eligible_since":eligible_since if index==current else None,
            "template_id":identity,"progression_mode":config["modes"][index%len(cycle)],"template_available":available.get(identity,True),
            "title":program["templates"][identity]["title"] if identity and available[identity] else "模板不可用" if identity else "休息",
            "status":status,"sheet_id":instance.get("sheet_id"),"completion":actual if valid and status=="completed" else None})
    start = current if offset is None else offset
    context = fingerprint([VERSION,today.isoformat(),program,instances,evidence,rows])
    return {"type":"program","id":program["id"],"title":config["title"],"status":program["status"],"revision":program["revision"],
        "context_version":context,"config":config,"current":rows[current] if current<total else None,
        "completed_training_days":sum(r["status"]=="completed" for r in rows),"finished":current==total,
        "forecast_end_date":rows[-1]["date"],"calendar":rows[start:start+limit],"page":{"offset":start,"limit":limit,"total":total,"has_more":start+limit<total},"notice":NOTICE}


def program_view(db, args, body=None):
    """读取目录或当前状态；候选须属于当前主题，用户接口已有本地鉴权。"""
    args = ProgramQuery.model_validate(args)
    with db.connect() as conn:
        conn.execute("BEGIN")
        if not args.id:
            rows = conn.execute("SELECT data FROM entities WHERE kind='training_programs' ORDER BY rowid DESC LIMIT 20").fetchall()
            return {"programs":[{k:json.loads(r["data"])[k] for k in ("id","title","status","revision")} for r in rows],"notice":NOTICE}
        program = db.read(conn,"training_programs",args.id)
        if program:
            return program_state_at(conn,db,program,args.offset,args.limit)
        row = proposal_view(proposal_at(conn,db,args.id,body))
        if row.get("saved_program_id"):
            row["program"] = program_state_at(conn,db,db.read(conn,"training_programs",row["saved_program_id"]),args.offset,args.limit)
        return row


def ensure_no_active_instance(conn, db, program_id):
    """取消或替换不能截断正在执行的训练；已完成原始记录始终保留。"""
    for instance in db.list("training_program_instances",connection=conn):
        if instance["program_id"]==program_id and instance.get("sheet_id"):
            sheet = db.read(conn,"sheets",instance["sheet_id"])
            if sheet and sheet["status"]=="active":
                raise HTTPException(409,"该周期还有进行中的训练，请先处理实际会话")


def confirm_program(db, identity):
    """同一事务关闭明确替换的旧周期并采用新周期，不生成未来实际组或固定加重表。"""
    with db.transaction() as conn:
        row = proposal_at(conn,db,identity)
        if row["status"]=="confirmed":
            return program_state_at(conn,db,db.read(conn,"training_programs",row["saved_program_id"]))
        if not row["adoption_ready"]:
            raise HTTPException(409,"周期候选已关闭或依据变化")
        previous_id = row["config"].get("replaces_program_id")
        if previous_id:
            ensure_no_active_instance(conn,db,previous_id)
            previous = db.read(conn,"training_programs",previous_id)
            db.write(conn,"training_programs",previous_id,{**previous,"status":"replaced","revision":previous["revision"]+1})
        program_id = "program:"+fingerprint(identity)[:32]
        program = {"id":program_id,"title":row["config"]["title"],"config":row["config"],"templates":row["templates"],
            "status":"active","revision":1,"pauses":[],"source_proposal_id":identity,"created_at":now()}
        db.write(conn,"training_programs",program_id,program)
        db.write(conn,"training_program_proposals",identity,{**row,"status":"confirmed","saved_program_id":program_id})
        return program_state_at(conn,db,program)


def prepare_program_training(db, args, body=None):
    """物化当前草稿，可显式在同快照复用既有负荷评估；不采用、就绪或开始。"""
    args = ProgramIdentity.model_validate(args)
    with db.transaction() as conn:
        program = db.read(conn,"training_programs",args.id)
        if not program or program["status"]!="active":
            raise HTTPException(409,"请先采用或恢复训练周期")
        state = program_state_at(conn,db,program)
        current = state["current"]
        if not current or not current["template_id"] or current["date"] != shanghai_today().isoformat():
            raise HTTPException(409,"当前是休息日、未来日期或周期已结束，没有今日训练可准备")
        identity = program["id"]+":"+str(current["index"])
        instance = db.read(conn,"training_program_instances",identity)
        if instance and instance.get("sheet_id"):
            sheet = db.read(conn,"sheets",instance["sheet_id"])
            if not sheet or sheet.get("deleted_at"):
                raise HTTPException(409,"本轮训练单已删除，请先恢复")
            if sheet["status"] not in {"draft","ready"}:
                raise HTTPException(409,"本轮已开始或结束，请核对原会话实际记录，不能冒充新草稿")
        else:
            template_at(conn,db,current["template_id"])
            template = program["templates"][current["template_id"]]
            sheet_id = "program-sheet:"+fingerprint(identity)[:32]
            sheet = {**deepcopy(template),"id":sheet_id,"status":"draft","revision":1,"session_id":None,"created_at":now(),
                "program_occurrence":{"program_id":program["id"],"index":current["index"],"template_id":current["template_id"]}}
            db.write(conn,"sheets",sheet_id,sheet)
            db.write(conn,"training_program_instances",identity,{"id":identity,"program_id":program["id"],"index":current["index"],"sheet_id":sheet_id})
        after = program_state_at(conn,db,program)
        result = {"program_id":program["id"],"index":current["index"],"before_context_version":state["context_version"],
            "context_version":after["context_version"],"progression_mode":current["progression_mode"],"sheet":decorate(sheet),"notice":NOTICE}
        if args.assess_load:
            from .training_progression import assess_next_training

            result["load_assessment"] = assess_next_training(db,
                {"id":sheet["id"],"mode":current["progression_mode"]},body,conn)
        return result


def control_program(db, identity, args):
    """用户控制暂停区间与取消；恢复不得让两个活动周期同时推进。"""
    args = ProgramControl.model_validate(args)
    with db.transaction() as conn:
        row = db.read(conn,"training_programs",identity)
        if not row or row["revision"]!=args.revision or row["status"] not in {"active","paused"}:
            raise HTTPException(409,"周期已变化或关闭")
        today = shanghai_today().isoformat()
        if args.action=="pause":
            if row["status"]!="active":
                raise HTTPException(409,"周期已暂停")
            ensure_no_active_instance(conn,db,identity)
            row["pauses"].append({"start":today,"end":None})
            row["status"]="paused"
        elif args.action=="resume":
            if row["status"]!="paused" or any(p["id"]!=identity and p["status"]=="active" for p in db.list("training_programs",connection=conn)):
                raise HTTPException(409,"周期未暂停或已有其他活动周期")
            row["pauses"][-1]["end"]=today
            row["status"]="active"
        else:
            ensure_no_active_instance(conn,db,identity)
            row["status"]="cancelled"
        row["revision"]+=1
        db.write(conn,"training_programs",identity,row)
        db.write(conn,"training_program_events",identity+":"+str(row["revision"]),{"program_id":identity,"action":args.action,"at":now()})
        return program_state_at(conn,db,row)


def bind_external_completion(db, identity, args):
    """本人核对导入训练与当前轮的对应关系，不补写组别、重量口径或实际完成值。"""
    args = ProgramCompletion.model_validate(args)
    if not args.complete:
        raise HTTPException(422,"需本人明确核对该次训练已完成")
    with db.transaction() as conn:
        program = db.read(conn,"training_programs",identity)
        if not program or program["status"]!="active" or program["revision"]!=args.revision:
            raise HTTPException(409,"周期版本或状态已变化")
        state = program_state_at(conn,db,program)
        current = state["current"]
        if state["context_version"]!=args.context_version or not current or current["index"]!=args.index:
            raise HTTPException(409,"所核对的周期轮次或依据已变化，请刷新后重新声明完成")
        if not current or not current["template_id"]:
            raise HTTPException(409,"当前没有待对应的训练轮")
        source = external_source_at(conn,db,args.external_session_id)
        earliest = date.fromisoformat(current["eligible_since"])
        if source["source_version"]!=args.source_version or not earliest <= date.fromisoformat(source["date"]) <= shanghai_today():
            raise HTTPException(409,"来源已变化或实际日期不属于本轮，请重新核对")
        instances = db.list("training_program_instances",connection=conn)
        key = identity+":"+str(current["index"])
        if any(i["id"]!=key and i["program_id"]==identity and (i.get("external") or {}).get("id")==source["id"] for i in instances):
            raise HTTPException(409,"同一外部实际训练不能重复推动周期")
        instance = db.read(conn,"training_program_instances",key) or {"id":key,"program_id":identity,"index":current["index"]}
        if instance.get("sheet_id") and (db.read(conn,"sheets",instance["sheet_id"]) or {}).get("status")=="active":
            raise HTTPException(409,"请先处理本轮正在执行的本地训练")
        instance["external"]=source
        db.write(conn,"training_program_instances",key,instance)
        return program_state_at(conn,db,program)


def validate_program_sheet(db, conn, sheet):
    """暂停或替换后旧周期草稿不能偷偷启动；已有实际会话和历史不被删除。"""
    occurrence = sheet.get("program_occurrence")
    if occurrence:
        program = db.read(conn,"training_programs",occurrence["program_id"])
        if not program or program["status"]!="active":
            raise HTTPException(409,"所属训练周期已暂停或关闭，请重新核对")
        state = program_state_at(conn,db,program)
        if not state["current"] or state["current"]["index"]!=occurrence["index"] or state["current"]["date"]!=shanghai_today().isoformat():
            raise HTTPException(409,"这不是周期当前待完成训练，请从最新周期重新准备")


def register_training_programs(app, db):
    """只有鉴权用户接口采用、暂停和对应实际记录；模型工具不提供这些入口。"""
    @app.get("/api/training-programs")
    def catalogue():
        """返回有界目录供重新定位采用后的周期。"""
        return program_view(db,{})

    @app.get("/api/training-programs/{identity}")
    def detail(identity: str, offset: int | None=None, limit: int=7):
        """读取当前队列与预测分页。"""
        try:
            args = ProgramQuery(id=identity,offset=offset,limit=limit)
        except ValueError as error:
            raise HTTPException(422,"周期分页参数无效") from error
        return program_view(db,args)

    @app.post("/api/training-programs/{identity}/prepare")
    def prepare(identity: str, body: ProgramLoadCheck):
        """准备当前草稿，可同时只读评估负荷，不更改实际记录。"""
        return prepare_program_training(db,{"id":identity,**body.model_dump()})

    @app.post("/api/training-programs/{identity}/control")
    def control(identity: str, body: ProgramControl):
        """保存用户显式暂停、恢复或取消。"""
        return control_program(db,identity,body)

    @app.post("/api/training-programs/{identity}/completion")
    def completion(identity: str, body: ProgramCompletion):
        """用户将已经核对导入的实际训练对应到当前轮。"""
        return bind_external_completion(db,identity,body)

    @app.get("/api/training-program-records/{identity}")
    def record(identity: str):
        """读取外部训练当前版本，不把存在一组当成整份完成。"""
        with db.connect() as conn:
            conn.execute("BEGIN")
            return external_source_at(conn,db,identity)

    @app.get("/api/training-program-records")
    def records():
        """仅列最近二十次已导入训练的定位，不上传全部实际组。"""
        with db.connect() as conn:
            rows = conn.execute("SELECT data FROM entities WHERE kind='external_sessions' AND json_extract(data,'$.deleted_at') IS NULL ORDER BY json_extract(data,'$.date') DESC, rowid DESC LIMIT 20")
            return {"sessions":[{k:json.loads(row["data"])[k] for k in ("id","date","title")} for row in rows]}

    @app.post("/api/training-program-proposals/{identity}/confirm")
    def confirm(identity: str, body: ProgramDecision):
        """采用原样候选，任一步失败整体回滚。"""
        return confirm_program(db,identity)

    @app.post("/api/training-program-proposals/{identity}/reject")
    def reject(identity: str, body: ProgramDecision):
        """拒绝候选保留历史，不取消已经采用的周期。"""
        with db.transaction() as conn:
            row = proposal_at(conn,db,identity)
            if row["status"]=="confirmed":
                raise HTTPException(409,"已采用周期请使用取消入口")
            if row["status"] not in {"superseded","rejected"}:
                row = db.write(conn,"training_program_proposals",identity,{**row,"status":"rejected","adoption_ready":False})
            return proposal_view(row)
